"""Tests for M2A-2 (arm_so101_minari): continuous setpoints, deadman stop, preempt, Min ARI, & 3D read tools."""
from __future__ import annotations

import gc
import importlib.util
import math
from pathlib import Path
import statistics
from types import SimpleNamespace
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import numpy as np
import pytest

from nerv.body.arm_ik import SO101Kinematics, invert_transform, pinhole_intrinsics_from_fovy
from nerv.body.families.arm import DEG, ArmBody
from nerv.body.skills import SkillRunner, StopFlag
from nerv.body.workspace_calibration import _FORBIDDEN_WORLD_KEYS, from_tabletop_workbench_config
from nerv.nerve.world import BusCommand, BusState
from nerv.runtime.builtin import BuiltinRuntime
from nerv_runtime_sdk.node import BodyNode, build_app

ROOT = Path(__file__).resolve().parents[1]
WORLD_ASSETS = ROOT / "nerv-assets"


class _SimMotorBus:
    """In-memory mock MotorBus tracking command timestamps and simple first-order joint velocity."""

    def __init__(
        self,
        joint_names: list[str],
        limits: list[tuple[float, float]],
        initial_pos: list[float] | None = None,
        *,
        runaway_vel: float | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self.joint_names = list(joint_names)
        self.limits = list(limits)
        self.pos = list(initial_pos or [0.0] * len(joint_names))
        self.vel = [0.0] * len(joint_names)
        self.runaway_vel = runaway_vel
        self.writes: list[tuple[float, list[float]]] = []
        self.t = 0.0
        self.closed = False

    def spawn(self, _spec) -> dict:
        return {"joint_names": list(self.joint_names), "joint_limits": list(self.limits)}

    def read(self) -> BusState:
        with self._lock:
            self.t += 0.005
            vel = (
                [self.runaway_vel] * len(self.joint_names)
                if self.runaway_vel is not None
                else list(self.vel)
            )
            return BusState(t=self.t, joint_pos=list(self.pos), joint_vel=vel)

    def write(self, cmd: BusCommand) -> None:
        now = time.monotonic()
        with self._lock:
            targets = list(cmd.targets)
            self.writes.append((now, targets))
            if self.runaway_vel is not None:
                self.vel = [self.runaway_vel] * len(self.joint_names)
                return
            for i, tgt in enumerate(targets):
                diff = float(tgt) - self.pos[i]
                self.pos[i] = float(tgt)
                # Velocity reflects step rate; when holding identical target, decays to 0
                self.vel[i] = 0.0 if abs(diff) < 1e-4 else diff * 50.0

    def sensor(self, _name: str) -> tuple[bytes, str]:
        return b"", "image/jpeg"

    def close(self) -> None:
        self.closed = True


def _so101_spec(world_url: str = "") -> dict:
    spec = {
        "name": "arm-lerobot-so101",
        "version": "1",
        "actuators": {
            "joints": ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
            "gripper": "gripper",
            "rate_hz": 50,
            "max_step_deg": 30,
            "min_duration_s": 0.1,
            "max_duration_s": 10.0,
            "default_duration_s": 0.3,
            "settle_tol_deg": 2.0,
        },
        "sensors": [
            {"name": "camera:top", "camera": "top"},
            {"name": "camera:wrist", "camera": "wrist"},
        ],
    }
    if world_url:
        spec["world_url"] = world_url
    return spec


def _so101_limits() -> list[tuple[float, float]]:
    kin = SO101Kinematics()
    return [(float(lo), float(hi)) for lo, hi in kin.LIMITS_RAD] + [(-0.1745, 1.745)]


def _assert_no_forbidden_keys(payload: dict) -> None:
    assert _FORBIDDEN_WORLD_KEYS.isdisjoint(payload.keys())


# ---------------------------------------------------------------------------
# 1. M2A-F3 Unit Tests: Streaming, Slew Clamp, Deadman Stop, & Soft Preempt
# ---------------------------------------------------------------------------
def test_arm_continuous_setpoints_slew_limited_joint_and_pose_streaming():
    bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, -1.0, 0.5, 1.2, 0.0, 0.5],
    )
    runner = SkillRunner(StopFlag())
    arm = ArmBody(_so101_spec(), bus, runner)
    try:
        # Stream 10 setpoints at ~15 Hz (65 ms apart) -> smooth monotonic approach, no inter-setpoint brake
        for idx in range(1, 7):
            res = arm.setpoint(
                execution_id="exec-j",
                seq=idx,
                ttl_ms=250.0,
                target={"joints": {"shoulder_pan": idx * 8.0}, "gripper_percent": 50.0},
            )
            assert res["ok"] is True
            time.sleep(0.065)

        assert len(bus.writes) >= 12
        pan_vals = [w[1][0] for w in bus.writes]
        max_step_rad = min(arm.max_step_deg, arm._stream_max_vel_deg_s * arm._control_dt()) * DEG + 1e-6
        for a, b in zip(pan_vals, pan_vals[1:]):
            assert abs(b - a) <= max_step_rad
        assert pan_vals[-1] > pan_vals[0]

        # Switch seamlessly to Cartesian pose setpoints in base frame
        kin = SO101Kinematics()
        cur_arm = bus.pos[:5]
        cur_ee = kin.fk(cur_arm, frame="base")[:3, 3]
        target_ee = cur_ee + np.array([0.0, -0.02, 0.02])
        res_pose = arm.setpoint(
            execution_id="exec-j",
            seq=7,
            ttl_ms=250.0,
            target={"pose": {"x_m": float(target_ee[0]), "y_m": float(target_ee[1]), "z_m": float(target_ee[2])}},
        )
        assert res_pose["ok"] is True, res_pose
        time.sleep(0.12)
        settled_ee = kin.fk(bus.pos[:5], frame="base")[:3, 3]
        assert np.linalg.norm(settled_ee - target_ee) < 0.02
    finally:
        arm.close()


def test_arm_setpoint_and_ik_rejections_do_not_write_to_bus():
    bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, -1.0, 0.5, 1.2, 0.0, 0.5],
    )
    arm = ArmBody(_so101_spec(), bus, SkillRunner(StopFlag()))
    try:
        bad_setpoints = [
            {"joints": {"unknown_joint": 10.0}},
            {"joints": {"shoulder_pan": True}},
            {"joints": {"shoulder_pan": float("nan")}},
            {"pose": {"x_m": 2.0, "y_m": 0.0, "z_m": 0.2}},
            {"pose": {"x_m": 0.2, "y_m": 0.0, "z_m": 0.2, "frame": "world"}},
            {"delta": {"dx_m": 0.01, "dy_m": 0.0, "dz_m": 0.0, "quat_wxyz": [0.0, 0.0, 0.0, 0.0]}},
        ]
        for idx, tgt in enumerate(bad_setpoints, start=1):
            r = arm.setpoint(execution_id="bad", seq=idx, ttl_ms=200, target=tgt)
            assert r["ok"] is False

        assert arm.invoke("move_pose", x_m=2.5, y_m=0.0, z_m=0.1)["ok"] is False
        assert arm.invoke("move_pose", x_m=0.2, y_m=0.0, z_m=0.1, frame="world")["ok"] is False
        assert arm.invoke("move_delta", dx_m=5.0, dy_m=0.0, dz_m=0.0)["ok"] is False
        assert arm.invoke("stream_pose", x_m=2.5, y_m=0.0, z_m=0.1)["ok"] is False
        assert len(bus.writes) == 0
    finally:
        arm.close()


def test_arm_deadman_ttl_stops_within_one_cycle_and_verifies_velocity():
    bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, -1.0, 0.5, 1.2, 0.0, 0.5],
    )
    arm = ArmBody(_so101_spec(), bus, SkillRunner(StopFlag()))
    runtime = BuiltinRuntime(SimpleNamespace(id="arm-lerobot-so101", family="arm", configuration={"sensors": []}), None)
    runtime._impl = arm
    runtime.stop = arm.runner.stop
    node = BodyNode(runtime, guidance="arm", stop=runtime.stop, armed=True, require_control=True)
    app = build_app(node, [])
    try:
        with TestClient(app) as client:
            claim = client.post(
                "/control/claim",
                json={
                    "token": "tok-deadman",
                    "owner": "agent",
                    "generation": 1,
                    "allowed_actions": ["stream_joints", "stream_pose"],
                    "max_runtime_s": 30.0,
                    "action_budget": 5,
                },
            )
            assert claim.status_code == 200 and claim.json()["ok"] is True

            t_send = time.monotonic()
            sp = client.post(
                "/executions/setpoint",
                json={
                    "token": "tok-deadman",
                    "generation": 1,
                    "execution_id": "exec-ttl",
                    "seq": 1,
                    "ttl_ms": 60,
                    "target": {"joints": {"shoulder_pan": 45.0}},
                },
            )
            assert sp.status_code == 200 and sp.json()["ok"] is True
            time.sleep(0.11)

            st_exec = client.post("/executions/status").json()
            assert st_exec["running"] is False
            st_body = client.get("/status").json()
            assert st_body["stop_evidence"]["stop_confirmed"] is True
            assert st_body["stop_evidence"]["stop_state"] == "stopped"
            # Hold write occurred within ~1 cycle of 60 ms TTL expiry
            last_write_t = bus.writes[-1][0]
            assert (last_write_t - t_send) <= 0.060 + arm._control_dt() + 0.030
    finally:
        node.close_timers()
        arm.close()


def test_arm_preempt_preserves_stop_flag_and_token_and_escalates_on_runaway():
    bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, -1.0, 0.5, 1.2, 0.0, 0.5],
    )
    arm = ArmBody(_so101_spec(), bus, SkillRunner(StopFlag()))
    runtime = BuiltinRuntime(SimpleNamespace(id="arm-lerobot-so101", family="arm", configuration={"sensors": []}), None)
    runtime._impl = arm
    runtime.stop = arm.runner.stop
    node = BodyNode(runtime, guidance="arm", stop=runtime.stop, armed=True, require_control=True)

    progress_msgs: list[tuple[float, str]] = []
    app = build_app(node, [])
    try:
        with TestClient(app) as client:
            assert client.post(
                "/control/claim",
                json={
                    "token": "tok-pre",
                    "owner": "agent",
                    "generation": 1,
                    "allowed_actions": ["stream_joints", "move_joints"],
                    "max_runtime_s": 30.0,
                    "action_budget": 10,
                },
            ).json()["ok"] is True

            # Start SkillRunner stream_joints in background thread
            result_box: dict = {}

            def _run_stream():
                result_box["res"] = node.invoke(
                    "stream_joints",
                    _nerv_control="tok-pre",
                    _progress=lambda p, m="": progress_msgs.append((p, m)),
                    targets={"shoulder_pan": 50.0},
                    ttl_ms=1000,
                    duration_s=5.0,
                )

            t = threading.Thread(target=_run_stream, daemon=True)
            t.start()
            deadline = time.monotonic() + 2.0
            while not arm.execution_status()["running"] and time.monotonic() < deadline:
                time.sleep(0.005)
            assert arm.execution_status()["running"] is True

            t0 = time.monotonic()
            code, pre = node.preempt(mode="early_stop", reason="target_reached", token="tok-pre", generation=1)
            elapsed = time.monotonic() - t0
            t.join(timeout=2.0)

            assert code == 200
            assert pre["ok"] is True and pre["stop_confirmed"] is True and pre["held"] is False
            assert elapsed < 0.25
            assert not runtime.stop.is_set()
            assert node.armed is True and node._control_token == "tok-pre"
            assert any(m == "decelerating" for _, m in progress_msgs)

            # Same token continues working for both setpoint() and move_joints
            code_sp, sp_res = node.setpoint(
                token="tok-pre",
                generation=1,
                execution_id="exec-after",
                seq=1,
                ttl_ms=120,
                target={"joints": {"shoulder_pan": 10.0}},
            )
            assert code_sp == 200 and sp_res["ok"] is True
            code_re, re_res = node.preempt(mode="retarget", reason="new_target", token="tok-pre", generation=1)
            assert code_re == 200 and re_res["ok"] is True and not runtime.stop.is_set()
    finally:
        node.close_timers()
        arm.close()

    # Runaway velocity -> stop_confirmed=False -> BodyNode.preempt escalates to hold()
    bad_bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        runaway_vel=1.5,
    )
    bad_arm = ArmBody(_so101_spec(), bad_bus, SkillRunner(StopFlag()))
    bad_rt = BuiltinRuntime(SimpleNamespace(id="arm-lerobot-so101", family="arm", configuration={"sensors": []}), None)
    bad_rt._impl = bad_arm
    bad_rt.stop = bad_arm.runner.stop
    bad_node = BodyNode(bad_rt, guidance="arm", stop=bad_rt.stop, armed=True, require_control=True)
    try:
        with TestClient(build_app(bad_node, [])) as bad_client:
            assert bad_client.post(
                "/control/claim",
                json={
                    "token": "tok-bad",
                    "owner": "agent",
                    "generation": 1,
                    "allowed_actions": ["stream_joints"],
                    "max_runtime_s": 30.0,
                    "action_budget": 5,
                },
            ).json()["ok"] is True
            code, esc = bad_node.preempt(mode="early_stop", token="tok-bad", generation=1, timeout_s=0.06)
            assert code == 200
            assert esc["ok"] is False and esc["escalated_to_hold"] is True and bad_arm.held is True
    finally:
        bad_node.close_timers()
        bad_arm.close()


# ---------------------------------------------------------------------------
# 2. M2A-F4 Unit Tests: deproject_pixel, fk_reachability_mask, move_pose/delta
# ---------------------------------------------------------------------------
def test_arm_3d_read_tools_and_cartesian_primitives_with_mock_depth():
    wb = from_tabletop_workbench_config()
    t_base_top = np.asarray(wb["transform_base_from_camera"], dtype=np.float64)
    w, h, fovy = 640, 480, float(wb["fovy_deg"])
    fx, fy, cx, cy = pinhole_intrinsics_from_fovy(w, h, fovy)

    # Synthetic depth map corresponding to horizontal plane z_base = 0.02 m
    p_base = np.array([0.21, 0.07, 0.02, 1.0])
    p_cam = invert_transform(t_base_top) @ p_base
    d_target = -float(p_cam[2])
    u_tgt = int(round(cx + fx * p_cam[0] / d_target))
    v_tgt = int(round(cy - fy * p_cam[1] / d_target))
    depth_img = np.full((h, w), d_target, dtype="<f4")

    depth_app = FastAPI()

    @depth_app.get("/sensors/{name}/depth")
    def _depth(name: str):
        from fastapi.responses import Response

        cam_fovy = fovy if "top" in name else 61.0
        return Response(
            content=depth_img.tobytes(),
            media_type="application/octet-stream",
            headers={
                "X-Image-Width": str(w),
                "X-Image-Height": str(h),
                "X-Camera-Fovy-Deg": str(cam_fovy),
                "X-Depth-Encoding": "32FC1",
                "X-Timestamp-S": "1.25",
            },
        )

    bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, -1.2, 0.6, 1.5, 0.0, 0.5],
    )
    arm = ArmBody(_so101_spec("http://mock-world"), bus, SkillRunner(StopFlag()))
    # Route ArmBody's httpx client to FastAPI TestClient transport
    arm._http = TestClient(depth_app)
    arm._world_url = "http://mock-world"

    runtime = BuiltinRuntime(SimpleNamespace(id="arm-lerobot-so101", family="arm", configuration={"sensors": []}), None)
    runtime._impl = arm
    runtime.stop = arm.runner.stop
    node = BodyNode(runtime, guidance="arm", stop=runtime.stop, armed=False, require_control=False)
    try:
        # Deproject via BodyNode while disarmed -> structuredContent preserves full 3D dict
        for cam in ("camera:top", "top"):
            out = arm.invoke("deproject_pixel", camera=cam, u=u_tgt, v=v_tgt)
            assert out["ok"] is True
            d = out["data"]
            assert d["valid"] is True and d["frame"] == "base"
            _assert_no_forbidden_keys(d)
            err = math.dist([d["x_base"], d["y_base"], d["z_base"]], [0.21, 0.07, 0.02])
            assert err < 0.003

        # Wrist camera uses live q_rad FK
        w_out = arm.deproject_pixel("wrist", 320, 240)
        assert w_out["ok"] is True and w_out["valid"] is True and w_out["frame"] == "base"
        _assert_no_forbidden_keys(w_out)

        # Out-of-bounds and bool/non-numeric pixels fail cleanly without raising
        oob = arm.deproject_pixel("camera:top", -5, 240)
        assert oob["ok"] is True and oob["valid"] is False
        bad = arm.deproject_pixel("camera:top", True, "bad")
        assert bad["ok"] is False and bad["valid"] is False

        # Reachability mask
        mask_res = arm.invoke("fk_reachability_mask", camera="camera:top", grid_rows=12, grid_cols=16)
        assert mask_res["ok"] is True
        mdata = mask_res["data"]
        assert mdata["frame"] == "base" and mdata["grid_rows"] == 12 and mdata["grid_cols"] == 16
        assert len(mdata["reachable_cells"]) > 5
        _assert_no_forbidden_keys(mdata)

        # move_pose & move_delta via ArmBody
        node.armed = True
        mv = node.invoke("move_pose", x_m=0.20, y_m=0.09, z_m=0.05, duration_s=0.15)
        assert mv["ok"] is True, mv
        assert mv["data"]["frame"] == "base"
        assert math.dist(mv["data"]["ee_pos_m"], [0.20, 0.09, 0.05]) < 0.005

        md = node.invoke("move_delta", dx_m=0.0, dy_m=0.0, dz_m=0.03, duration_s=0.15)
        assert md["ok"] is True, md
        assert math.dist(md["data"]["ee_pos_m"], [0.20, 0.09, 0.08]) < 0.005
    finally:
        node.close_timers()
        arm.close()


# ---------------------------------------------------------------------------
# 3. Live MuJoCo tabletop-workbench + Host/Gateway Dual-Plane Integration
# ---------------------------------------------------------------------------
@pytest.mark.skipif(
    __import__("os").environ.get("MUJOCO_GL") == "disable",
    reason="rendering disabled explicitly",
)
def test_live_so101_workbench_minari_tool_read_setpoint_preempt_and_deadman(tmp_path, monkeypatch):
    pytest.importorskip("mujoco")
    from nerv import paths
    from nerv.platform import dual_plane, project_api, server
    from nerv.platform.hub import Nerv
    from nerv.platform.session import SessionStore
    from nerv.world.rendering import configure_software_egl

    configure_software_egl()
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    monkeypatch.setattr(paths, "NERV_HOME", str(home))
    monkeypatch.setenv("NERV_HOME", str(home))
    monkeypatch.setenv("NERV_DEV_MODE", "1")
    monkeypatch.setenv("NERV_ALLOW_UNTRUSTED_LOCAL", "1")

    hub = Nerv(store=SessionStore(str(home / "sessions")))
    monkeypatch.setattr(server, "nerv", hub)
    _projects, core = project_api.services(hub)

    import sys

    # Load workbench generator to locate ground-truth snack top coordinate for <5mm assertion ONLY in test
    wb_spec = importlib.util.spec_from_file_location(
        "nerv_wb_test_assets",
        WORLD_ASSETS / "scenes/tabletop_workbench/__init__.py",
        submodule_search_locations=[str(WORLD_ASSETS / "scenes/tabletop_workbench")],
    )
    wb_mod = importlib.util.module_from_spec(wb_spec)
    assert wb_spec and wb_spec.loader
    sys.modules[wb_spec.name] = wb_mod
    wb_spec.loader.exec_module(wb_mod)
    from nerv_wb_test_assets.generate import build as wb_build

    wb_meta = wb_build("pick-place", tmp_path / "ref_scene.xml", replacements={"snack": "snack_rigid"})
    snack = wb_meta["objects"][0]
    # After launch physics steps (~30 ms), snack_rigid settles onto the tabletop (top at size_m[2]).
    snack_top_z_base = float(snack["size_m"][2])
    snack_gt_base = np.array([float(snack["xy"][0]), float(snack["xy"][1]), snack_top_z_base], dtype=np.float64)

    wb_cal = from_tabletop_workbench_config()
    t_base_top = np.asarray(wb_cal["transform_base_from_camera"], dtype=np.float64)
    fx, fy, cx, cy = pinhole_intrinsics_from_fovy(640, 480, float(wb_cal["fovy_deg"]))
    p_cam = invert_transform(t_base_top) @ np.append(snack_gt_base, 1.0)
    u_snack = float(cx + fx * p_cam[0] / (-p_cam[2]))
    v_snack = float(cy - fy * p_cam[1] / (-p_cam[2]))

    try:
        with TestClient(server.app) as client:
            proj = client.post(
                "/api/projects",
                json={
                    "name": "SO101 Live MinARI",
                    "mode": "sim",
                    "robot": "arm-lerobot-so101",
                    "world": "tabletop-workbench",
                    "world_configuration": {"preset": "pick-place", "snack": "snack_rigid"},
                },
            )
            assert proj.status_code == 200, proj.text
            pid = proj.json()["id"]

            launched = client.post(f"/api/projects/{pid}/launch")
            assert launched.status_code == 200, launched.text
            run_info = launched.json()["run"]
            sid = launched.json()["session"]["id"]
            rid = run_info["robot_instance_id"]
            wid = run_info["world_instance_id"]

            # Ensure tabletop physics has settled past the initial 4 mm spawn drop before deprojection.
            wh = hub.launcher.nodes.get(f"world:{wid}/{rid}") or hub.launcher.nodes.get(f"shared_world:{wid}")
            assert wh is not None, f"world node for {wid}/{rid} not found in {list(hub.launcher.nodes)}"
            import httpx

            settle_deadline = time.monotonic() + 5.0
            r_d = None
            while time.monotonic() < settle_deadline:
                r_d = httpx.get(f"{wh.url.rstrip('/')}/sensors/camera:top/depth", timeout=10.0)
                assert r_d.status_code == 200
                if float(r_d.headers.get("x-timestamp-s", "0")) >= 0.25:
                    break
                time.sleep(0.05)
            assert r_d is not None and r_d.status_code == 200
            assert float(r_d.headers.get("x-timestamp-s", "0")) >= 0.25

            paired = client.post(
                "/api/agent-connections/quick-pair",
                json={"name": "minari-test-agent", "mode": "attach", "project_id": pid},
            )
            assert paired.status_code == 200, paired.text
            token = paired.json()["token"]

            # 1. tool_read while DISARMED & 0 budget spent -> < 5 mm error, 0 world keys
            mask_r = core.invoke(
                token,
                "tool_read",
                {"project_id": pid, "tool": "fk_reachability_mask", "arguments": {"camera": "camera:top"}},
            )
            assert mask_r["ok"] is True, mask_r
            assert mask_r["data"]["frame"] == "base"
            assert len(mask_r["data"]["reachable_cells"]) > 10
            _assert_no_forbidden_keys(mask_r["data"])

            dep_r = core.invoke(
                token,
                "tool_read",
                {"project_id": pid, "tool": "deproject_pixel", "arguments": {"camera": "camera:top", "u": u_snack, "v": v_snack}},
            )
            assert dep_r["ok"] is True, dep_r
            d_pt = dep_r["data"]
            assert d_pt["valid"] is True and d_pt["frame"] == "base"
            _assert_no_forbidden_keys(d_pt)
            err_3d = math.dist([d_pt["x_base"], d_pt["y_base"], d_pt["z_base"]], snack_gt_base.tolist())
            assert err_3d < 0.005, f"expected <5mm deprojection error, got {err_3d*1000:.2f} mm"

            # tool_read refuses mutating primitives
            with pytest.raises(PermissionError, match="non-read tool"):
                core.invoke(
                    token,
                    "tool_read",
                    {"project_id": pid, "tool": "move_pose", "arguments": {"x_m": 0.2, "y_m": 0.0, "z_m": 0.1}},
                )

            # 2. Arm, acquire control, execute move_pose + move_delta
            assert hub.arm(sid, True)["armed"] is True
            obs1 = core.invoke(token, "observe", {"project_id": pid})
            acq = core.invoke(token, "control_acquire", {"project_id": pid, "receipt_id": obs1["receipt_id"]})
            assert acq["ok"] is True, acq

            obs2 = core.invoke(token, "observe", {"project_id": pid})
            assert core.invoke(token, "acknowledge", {"project_id": pid, "receipt_id": obs2["receipt_id"]})["ok"]
            t1 = core.invoke(
                token,
                "task_start",
                {"project_id": pid, "request_id": "live-minari-1", "goal": "Cartesian Min ARI move"},
            )
            assert t1["ok"] is True, t1

            t1_data = t1["data"]
            obs2a = core.invoke(token, "observe", {"project_id": pid})
            mv = core.invoke(
                token,
                "action",
                {
                    "project_id": pid,
                    "request_id": "live-move-pose",
                    "task_id": t1_data["task_id"],
                    "version": t1_data["version"],
                    "action": "move_pose",
                    "arguments": {"x_m": 0.20, "y_m": 0.08, "z_m": 0.10, "duration_s": 0.5},
                    "receipt_id": obs2a["receipt_id"],
                },
            )
            assert mv["ok"] is True, mv
            assert math.dist(mv["data"]["ee_pos_m"], [0.20, 0.08, 0.10]) < 0.015

            obs2b = core.invoke(token, "observe", {"project_id": pid})
            md = core.invoke(
                token,
                "action",
                {
                    "project_id": pid,
                    "request_id": "live-move-delta",
                    "task_id": t1_data["task_id"],
                    "version": t1_data["version"],
                    "action": "move_delta",
                    "arguments": {"dx_m": 0.0, "dy_m": 0.0, "dz_m": 0.03, "duration_s": 0.4},
                    "receipt_id": obs2b["receipt_id"],
                },
            )
            assert md["ok"] is True, md
            assert md["data"]["ee_pos_m"][2] > mv["data"]["ee_pos_m"][2] + 0.015

            assert core.invoke(token, "task_cancel", {"project_id": pid, "request_id": "live-minari-stop"})["ok"]
            assert core.invoke(token, "control_release", {"project_id": pid})["ok"]

            # 3. Switch to external_stream scheme, stream via WS /api/agent/setpoint, preempt, & deadman stop
            stream_scheme = hub.schemes.save(
                {
                    "name": "SO101 Live Stream",
                    "robot": "arm-lerobot-so101",
                    "mode": "sim",
                    "template": "external_stream",
                    "actions": ["stream_joints", "stream_pose"],
                    "deadman_ttl_ms": 200,
                }
            )
            hub.tasks.select_scheme(sid, stream_scheme.id)

            obs3a = core.invoke(token, "observe", {"project_id": pid})
            assert core.invoke(token, "control_acquire", {"project_id": pid, "receipt_id": obs3a["receipt_id"]})["ok"]
            obs3 = core.invoke(token, "observe", {"project_id": pid})
            assert core.invoke(token, "acknowledge", {"project_id": pid, "receipt_id": obs3["receipt_id"]})["ok"]
            t2 = core.invoke(
                token,
                "task_start",
                {"project_id": pid, "request_id": "live-stream-start", "goal": "Continuous WS setpoints"},
            )
            assert t2["ok"] is True, t2
            task_id = t2["data"]["task_id"]
            version = t2["data"]["version"]
            gen = core.control(pid)["control_generation"]

            # Subscribe via Streamable HTTP MCP resources/subscribe
            mcp_init = client.post(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            assert mcp_init.status_code == 200
            mcp_sid = mcp_init.headers["mcp-session-id"]
            sub = client.post(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
                json={"jsonrpc": "2.0", "id": 2, "method": "resources/subscribe", "params": {"uri": f"nerv://projects/{pid}/motion"}},
            )
            assert sub.status_code == 200

            body_client = hub.body_client(rid)
            assert body_client is not None
            initial_pan = body_client.perceive().state["joints_deg"]["shoulder_pan"]

            latest_fseq = int((obs3.get("state") or {}).get("frame_seq") or 1)
            with client.websocket_connect(
                f"/api/agent/setpoint/{pid}",
                headers={"Authorization": f"Bearer {token}"},
            ) as ws:
                for seq in range(1, 6):
                    ws.send_json(
                        {
                            "control_generation": gen,
                            "execution_id": "live-ws-exec",
                            "seq": seq,
                            "ttl_ms": 250,
                            "latest_frame_seq": latest_fseq,
                            "target": {"joints": {"shoulder_pan": initial_pan + seq * 3.0}},
                        }
                    )
                    ack = ws.receive_json()
                    assert ack["ok"] is True and ack["seq"] == seq
                    time.sleep(0.05)

                assert hub.tasks.motion_phase(sid) == "moving"

                # Soft preempt (early_stop) preserves token and confirms velocity stop
                pre = core.invoke(
                    token,
                    "action_preempt",
                    {
                        "project_id": pid,
                        "request_id": "live-preempt",
                        "task_id": task_id,
                        "version": version,
                        "mode": "early_stop",
                    },
                )
                assert pre["ok"] is True, pre
                assert pre["data"]["held"] is False
                assert pre["data"]["stop_confirmed"] is True
                assert hub.tasks.motion_phase(sid) == "settled"
                assert core.control(pid)["control_generation"] == gen

                # Resume streaming on same generation, then let deadman TTL expire
                ws.send_json(
                    {
                        "control_generation": gen,
                        "execution_id": "live-ws-exec",
                        "seq": 6,
                        "ttl_ms": 120,
                        "latest_frame_seq": latest_fseq,
                        "target": {"joints": {"shoulder_pan": initial_pan + 25.0}},
                    }
                )
                ack6 = ws.receive_json()
                assert ack6["ok"] is True

            time.sleep(0.30)
            body_st = body_client.status()
            assert body_st["stop_evidence"]["stop_confirmed"] is True
            assert body_st["stop_evidence"]["stop_state"] == "stopped"
            exec_st = body_client.post("/executions/status", {})
            assert exec_st["running"] is False

            client.delete(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
            )
    finally:
        dual_plane.shutdown_all()
        project_api.shutdown(hub)
        hub.shutdown()


# ---------------------------------------------------------------------------
# 4. Iteration 2 Regression Tests (Carryover, Validation, Latency, Phase Race)
# ---------------------------------------------------------------------------
def test_arm_setpoint_does_not_carry_over_stale_goal_after_preempt_deadman_or_primitives():
    bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    )
    arm = ArmBody(_so101_spec(), bus, SkillRunner(StopFlag()))
    try:
        # 1. Stream setpoint commanding shoulder_pan=40 deg and gripper=90%, then preempt(early_stop)
        assert arm.setpoint(
            execution_id="e1",
            seq=1,
            ttl_ms=500.0,
            target={"joints": {"shoulder_pan": 40.0}, "gripper_percent": 90.0},
        )["ok"] is True
        time.sleep(0.08)
        pre = arm.preempt(mode="early_stop", reason="stop_before_reset")
        assert pre["ok"] is True and pre["stop_confirmed"] is True

        # Reset arm and gripper via blocking primitives
        assert arm.invoke("set_gripper", percent=0.0, duration_s=0.1)["ok"] is True
        assert arm.invoke("move_joints", targets={"shoulder_pan": 0.0}, duration_s=0.1)["ok"] is True
        assert abs(bus.pos[0]) < 1e-3
        assert abs(arm._gripper_pct(bus.pos[5])) < 1.0

        # Subsequent partial setpoint for shoulder_lift must NOT snap shoulder_pan or gripper back to stale goals
        assert arm.setpoint(
            execution_id="e2",
            seq=1,
            ttl_ms=300.0,
            target={"joints": {"shoulder_lift": -20.0}},
        )["ok"] is True
        time.sleep(0.20)
        assert abs(bus.pos[0]) < 1e-3, f"stale shoulder_pan carryover: {bus.pos[0] / DEG:.2f} deg"
        assert abs(arm._gripper_pct(bus.pos[5])) < 1.0, f"stale gripper carryover: {arm._gripper_pct(bus.pos[5]):.1f}%"
        assert abs(bus.pos[1] / DEG - (-20.0)) < 5.0

        # 2. Deadman TTL expiry mid-move must also clear stale _sp_goal_rad
        assert arm.preempt(mode="early_stop")["ok"] is True
        assert arm.setpoint(
            execution_id="e3",
            seq=1,
            ttl_ms=50.0,
            target={"joints": {"shoulder_pan": 45.0}, "gripper_percent": 85.0},
        )["ok"] is True
        time.sleep(0.12)
        assert arm.execution_status()["running"] is False
        pan_after_ttl = bus.pos[0]
        grip_after_ttl = bus.pos[5]
        assert pan_after_ttl < 35.0 * DEG

        assert arm.setpoint(
            execution_id="e4",
            seq=1,
            ttl_ms=150.0,
            target={"joints": {"elbow_flex": 15.0}},
        )["ok"] is True
        time.sleep(0.10)
        assert abs(bus.pos[0] - pan_after_ttl) < 1e-3
        assert abs(bus.pos[5] - grip_after_ttl) < 1e-3
    finally:
        arm.close()


def test_arm_primitive_validation_and_interpolate_exception_safety():
    bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, -1.0, 0.5, 1.2, 0.0, 0.5],
    )
    arm = ArmBody(_so101_spec(), bus, SkillRunner(StopFlag()))
    try:
        for bad_dur in (float("nan"), float("inf"), float("-inf"), "bad", True, np.bool_(True)):
            assert arm.invoke("move_pose", x_m=0.20, y_m=0.05, z_m=0.10, duration_s=bad_dur)["ok"] is False
            assert arm.invoke("move_delta", dx_m=0.01, dy_m=0.0, dz_m=0.0, duration_s=bad_dur)["ok"] is False
            assert arm.invoke("move_joints", targets={"shoulder_pan": 10.0}, duration_s=bad_dur)["ok"] is False

        for bad_num in (True, False, np.bool_(True), np.bool_(False), float("nan"), float("inf"), "bad", None):
            assert arm.invoke("move_joints", targets={"shoulder_pan": bad_num})["ok"] is False
            assert arm.invoke("nudge", joint="shoulder_pan", delta_deg=bad_num)["ok"] is False
            assert arm.invoke("set_gripper", percent=bad_num)["ok"] is False

        assert len(bus.writes) == 0

        # _interpolate() must propagate bus errors directly instead of masking them with UnboundLocalError
        orig_write = bus.write

        def _failing_write(_cmd):
            raise RuntimeError("simulated bus write failure")

        bus.write = _failing_write  # type: ignore[method-assign]
        try:
            with pytest.raises(RuntimeError, match="simulated bus write failure"):
                arm.invoke("move_joints", targets={"shoulder_pan": 5.0}, duration_s=0.1)
            assert arm.execution_status()["motion_phase"] == "idle"
        finally:
            bus.write = orig_write  # type: ignore[method-assign]
    finally:
        arm.close()


def test_arm_setpoint_rejects_mixed_cartesian_and_joint_targets_and_bounds_ik_latency():
    bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, -1.0, 0.5, 1.2, 0.0, 0.5],
    )
    arm = ArmBody(_so101_spec(), bus, SkillRunner(StopFlag()))
    try:
        mixed_targets = [
            {"pose": {"x_m": 0.20, "y_m": 0.05, "z_m": 0.10}, "joints": {"shoulder_pan": 45.0}},
            {"pose": {"x_m": 0.20, "y_m": 0.05, "z_m": 0.10}, "targets": {"shoulder_pan": 45.0}},
            {"delta": {"dx_m": 0.01, "dy_m": 0.0, "dz_m": 0.0}, "joints": {"shoulder_pan": 15.0}},
            {"x_m": 0.20, "y_m": 0.05, "z_m": 0.10, "shoulder_pan": 10.0},
            {"pose": {"x_m": 0.20, "y_m": 0.05, "z_m": 0.10, "joints": {"shoulder_pan": 10.0}}},
            {"pose": "not-a-dict"},
            {"delta": 123},
        ]
        for seq, tgt in enumerate(mixed_targets, start=1):
            res = arm.setpoint(execution_id="mix", seq=seq, ttl_ms=200.0, target=tgt)
            assert res["ok"] is False
        assert len(bus.writes) == 0

        # Bounded worst-case setpoint() IK latency (< 25 ms) across unreachable & reachable poses
        unreachable_pts = [(0.49, 0.0, 0.05), (0.05, 0.0, 0.06), (0.40, 0.25, 0.0), (0.42, 0.0, 0.35)]
        kin = SO101Kinematics()
        cur_ee = kin.fk(bus.pos[:5], frame="base")[:3, 3]
        tgt_ee = cur_ee + np.array([0.0, -0.02, 0.02])

        gc.collect()
        warm_r = arm.setpoint(
            execution_id="lat-warm",
            seq=1,
            ttl_ms=200.0,
            target={"pose": {"x_m": unreachable_pts[0][0], "y_m": unreachable_pts[0][1], "z_m": unreachable_pts[0][2]}},
        )
        assert warm_r["ok"] is False

        max_cpu_ms = 0.0
        max_wall_med_ms = 0.0
        seq_unreach = 1
        for x, y, z in unreachable_pts:
            wall_samples_ms: list[float] = []
            for _ in range(5):
                c0 = time.process_time()
                w0 = time.perf_counter()
                r = arm.setpoint(
                    execution_id="lat-unreach",
                    seq=seq_unreach,
                    ttl_ms=200.0,
                    target={"pose": {"x_m": x, "y_m": y, "z_m": z}},
                )
                wall_ms = (time.perf_counter() - w0) * 1000.0
                cpu_ms = (time.process_time() - c0) * 1000.0
                seq_unreach += 1
                assert r["ok"] is False
                assert cpu_ms < 25.0, f"unreachable setpoint IK CPU {cpu_ms:.2f} ms (>= 25 ms)"
                max_cpu_ms = max(max_cpu_ms, cpu_ms)
                wall_samples_ms.append(wall_ms)
            med_ms = statistics.median(wall_samples_ms)
            max_wall_med_ms = max(max_wall_med_ms, med_ms)
        assert max_cpu_ms < 25.0, f"unreachable setpoint IK CPU {max_cpu_ms:.2f} ms (>= 25 ms)"
        assert max_wall_med_ms < 25.0, f"unreachable setpoint IK median wall {max_wall_med_ms:.2f} ms (>= 25 ms)"

        reach_wall_samples_ms: list[float] = []
        for idx in range(1, 6):
            c0 = time.process_time()
            w0 = time.perf_counter()
            ok_r = arm.setpoint(
                execution_id="lat-reach",
                seq=idx,
                ttl_ms=250.0,
                target={"pose": {"x_m": float(tgt_ee[0]), "y_m": float(tgt_ee[1]), "z_m": float(tgt_ee[2])}},
            )
            wall_ms = (time.perf_counter() - w0) * 1000.0
            cpu_ms = (time.process_time() - c0) * 1000.0
            assert ok_r["ok"] is True
            assert cpu_ms < 25.0, f"reachable setpoint IK CPU {cpu_ms:.2f} ms (>= 25 ms)"
            reach_wall_samples_ms.append(wall_ms)
        reach_med_ms = statistics.median(reach_wall_samples_ms)
        assert reach_med_ms < 25.0, f"reachable setpoint IK median wall {reach_med_ms:.2f} ms (>= 25 ms)"
    finally:
        arm.close()


def test_arm_fk_reachability_bounds_held_preempt_stop_state_and_stream_phase_race():
    bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, -1.0, 0.5, 1.2, 0.0, 0.5],
    )
    arm = ArmBody(_so101_spec(), bus, SkillRunner(StopFlag()))
    try:
        # 1. fk_reachability_mask grid bounds [1, 64]
        for bad_grid in (0, -5, 65, True, np.bool_(True), 16.5):
            r_row = arm.invoke("fk_reachability_mask", camera="camera:top", grid_rows=bad_grid, grid_cols=16)
            assert r_row["ok"] is False
            r_col = arm.invoke("fk_reachability_mask", camera="camera:top", grid_rows=16, grid_cols=bad_grid)
            assert r_col["ok"] is False

        # 2. preempt(held=True) includes stop_state consistently
        arm.hold("test_hold")
        pre_held = arm.preempt(mode="early_stop")
        assert pre_held["ok"] is False and pre_held["held"] is True
        assert "stop_state" in pre_held and pre_held["stop_state"] == pre_held["stop_evidence"]["stop_state"]
        arm.release()

        # 3. _run_stream_action slow teardown must NOT overwrite preempt()'s settled motion_phase
        orig_servo = arm._run_setpoint_servo

        def _slow_servo_teardown(*args, **kwargs):
            out = orig_servo(*args, **kwargs)
            time.sleep(0.18)
            return out

        arm._run_setpoint_servo = _slow_servo_teardown  # type: ignore[method-assign]
        res_box: dict = {}
        t = threading.Thread(
            target=lambda: res_box.update(
                arm.invoke("stream_joints", targets={"shoulder_pan": 25.0}, ttl_ms=1000, duration_s=5.0)
            ),
            daemon=True,
        )
        t.start()
        deadline = time.monotonic() + 2.0
        while not arm.execution_status()["running"] and time.monotonic() < deadline:
            time.sleep(0.005)
        assert arm.execution_status()["running"] is True

        pre = arm.preempt(mode="early_stop", reason="race_test")
        assert pre["ok"] is True and pre["stop_confirmed"] is True
        assert arm.execution_status()["motion_phase"] == "settled"
        t.join(timeout=2.0)
        assert arm.execution_status()["motion_phase"] == "settled"
        assert not arm._preempt_requested.is_set()
        assert not arm._sp_stop.is_set()
    finally:
        arm.close()


def test_arm_standalone_setpoint_deadman_preempt_retarget_and_stall_races():
    """Deterministic regression for ArmBody _standalone_setpoint_loop vs preempt/setpoint/write races."""
    bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, -1.0, 0.5, 1.2, 0.0, 0.5],
    )
    arm = ArmBody(_so101_spec(), bus, SkillRunner(StopFlag()))
    orig_halt = arm._halt_and_verify_stop
    try:
        # 1. Stale _standalone_setpoint_loop finishing _halt_and_verify_stop after preempt()
        #    must NEVER clobber motion_phase="settled" back to "idle".
        halt_entered = threading.Event()
        allow_halt_exit = threading.Event()
        first_halt = {"done": False}
        call_lock = threading.Lock()

        def _wrapped_halt(reason: str, **kwargs):
            with call_lock:
                is_first = not first_halt["done"]
                if is_first:
                    first_halt["done"] = True
            if is_first:
                halt_entered.set()
                assert allow_halt_exit.wait(timeout=3.0)
                return {
                    "stop_confirmed": False,
                    "stop_state": "stop_unconfirmed",
                    "basis": "measured_joint_velocity",
                    "reason": reason,
                }
            return orig_halt(reason, **kwargs)

        arm._halt_and_verify_stop = _wrapped_halt  # type: ignore[method-assign]
        sp1 = arm.setpoint(
            execution_id="race-1",
            seq=1,
            ttl_ms=30.0,
            target={"joints": {"shoulder_pan": 20.0}},
        )
        assert sp1["ok"] is True
        assert halt_entered.wait(timeout=1.5)
        stale_th = arm._sp_thread
        assert stale_th is not None

        # Preempt completes while stale thread is stuck inside _halt_and_verify_stop
        pre = arm.preempt(mode="retarget", reason="new_subgoal")
        assert pre["ok"] is True and pre["stop_confirmed"] is True
        assert arm.execution_status()["motion_phase"] == "settled"

        # Immediate retarget while stale thread is still alive >0.5s must fail closed (never orphan!)
        sp_fail = arm.setpoint(
            execution_id="race-retarget-fail",
            seq=1,
            ttl_ms=200.0,
            target={"joints": {"shoulder_pan": 30.0}},
        )
        assert sp_fail["ok"] is False
        assert "still stopping" in sp_fail["message"]
        assert arm.execution_status()["running"] is False

        # Release stale thread -> settled phase remains intact, and new setpoint spawns cleanly
        allow_halt_exit.set()
        stale_th.join(timeout=1.5)
        assert not stale_th.is_alive()
        assert arm.execution_status()["motion_phase"] == "settled"

        arm._halt_and_verify_stop = orig_halt  # type: ignore[method-assign]
        sp2 = arm.setpoint(
            execution_id="race-2",
            seq=1,
            ttl_ms=120.0,
            target={"joints": {"shoulder_pan": 15.0}},
        )
        assert sp2["ok"] is True
        assert arm._sp_thread is not None and arm._sp_thread.is_alive()
        assert arm.preempt(mode="early_stop", reason="cleanup")["ok"] is True

        # 2. Stalled servo thread before _lock write must emit 0 stale writes after preempt()
        orig_clamp = arm._clamp
        stall_entered = threading.Event()
        allow_stall_exit = threading.Event()
        stall_once = {"done": False}
        writes_after_preempt: list[list[float]] = []
        preempt_done_flag = threading.Event()

        def _stalling_clamp(jn: str, rad: float) -> float:
            if jn == "shoulder_pan" and threading.current_thread().name == "arm-setpoint-servo":
                with call_lock:
                    trigger = not stall_once["done"]
                    if trigger:
                        stall_once["done"] = True
                if trigger:
                    stall_entered.set()
                    assert allow_stall_exit.wait(timeout=3.0)
            return orig_clamp(jn, rad)

        orig_write = bus.write

        def _tracking_write(cmd: BusCommand) -> None:
            if preempt_done_flag.is_set():
                writes_after_preempt.append(list(cmd.targets))
            orig_write(cmd)

        arm._clamp = _stalling_clamp  # type: ignore[method-assign]
        bus.write = _tracking_write  # type: ignore[method-assign]
        try:
            sp_stall = arm.setpoint(
                execution_id="race-stall",
                seq=1,
                ttl_ms=2000.0,
                target={"joints": {"shoulder_pan": 45.0}},
            )
            assert sp_stall["ok"] is True
            assert stall_entered.wait(timeout=1.5)
            stalled_th = arm._sp_thread
            assert stalled_th is not None

            pre_stall = arm.preempt(mode="retarget", reason="stall_test")
            assert pre_stall["ok"] is True and pre_stall["stop_confirmed"] is True
            preempt_done_flag.set()

            allow_stall_exit.set()
            stalled_th.join(timeout=1.5)
            assert not stalled_th.is_alive()
            assert writes_after_preempt == []
            assert arm.execution_status()["motion_phase"] == "settled"
        finally:
            allow_stall_exit.set()
            arm._clamp = orig_clamp  # type: ignore[method-assign]
            bus.write = orig_write  # type: ignore[method-assign]
    finally:
        arm.close()


def test_arm_realistic_bus_jitter_25_trials_zero_clobbers_and_zero_orphans():
    """Unmocked 2-30 ms bus jitter across 25 setpoint->preempt->retarget trials: 0 clobbers, 0 orphans."""
    import random

    rng = random.Random(20261218)

    class _JitterBus(_SimMotorBus):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.coasting = False

        def read(self) -> BusState:
            time.sleep(rng.uniform(0.002, 0.030))
            with self._lock:
                self.t += 0.005
                vel = [0.25 if self.coasting else v for v in self.vel]
                return BusState(t=self.t, joint_pos=list(self.pos), joint_vel=vel)

    bus = _JitterBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, -1.0, 0.5, 1.2, 0.0, 0.5],
    )
    spec = _so101_spec()
    spec["actuators"]["rate_hz"] = 25
    arm = ArmBody(spec, bus, SkillRunner(StopFlag()))
    clobbered = 0
    orphaned = 0
    try:
        for trial in range(25):
            bus.coasting = False
            sp = arm.setpoint(
                execution_id=f"jit-{trial}",
                seq=1,
                ttl_ms=30.0,
                target={"joints": {"shoulder_pan": 10.0 + (trial % 5) * 3.0}},
            )
            assert sp["ok"] is True, sp
            time.sleep(rng.uniform(0.020, 0.045))
            bus.coasting = True

            def _stop_coast():
                time.sleep(0.10)
                bus.coasting = False

            th_coast = threading.Thread(target=_stop_coast, daemon=True)
            th_coast.start()
            pre = arm.preempt(mode="retarget", reason="jitter_retarget")
            th_coast.join(timeout=1.0)
            assert pre["ok"] is True and pre["stop_confirmed"] is True

            time.sleep(0.08)
            st = arm.execution_status()
            if st["motion_phase"] != "settled":
                clobbered += 1

            # Immediate retarget must either succeed with a live thread or fail closed (never orphan!)
            sp_re = arm.setpoint(
                execution_id=f"jit-re-{trial}",
                seq=1,
                ttl_ms=80.0,
                target={"joints": {"shoulder_pan": 5.0}},
            )
            if sp_re["ok"]:
                th_now = arm._sp_thread
                if arm._sp_active and (th_now is None or not th_now.is_alive()):
                    orphaned += 1
            else:
                if arm._sp_active:
                    orphaned += 1
            arm.preempt(mode="early_stop", reason="trial_end")

        assert clobbered == 0, f"clobbered settled -> idle in {clobbered}/25 trials"
        assert orphaned == 0, f"orphaned active setpoint in {orphaned}/25 trials"
    finally:
        arm.close()


def test_arm_concurrent_setpoint_preempt_stream_cancel_no_deadlock():
    """Unmocked >= 1.6s ArmBody concurrent setpoint + preempt + stream_joints + cancel + observe stress."""
    bus = _SimMotorBus(
        ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"],
        _so101_limits(),
        initial_pos=[0.0, -1.0, 0.5, 1.2, 0.0, 0.5],
    )
    arm = ArmBody(_so101_spec(), bus, SkillRunner(StopFlag()))
    runtime = BuiltinRuntime(SimpleNamespace(id="arm-lerobot-so101", family="arm", configuration={"sensors": []}), None)
    runtime._impl = arm
    runtime.stop = arm.runner.stop
    node = BodyNode(runtime, guidance="arm", stop=runtime.stop, armed=True, require_control=False)
    try:
        stop_ev = threading.Event()
        errors: list[tuple[str, BaseException]] = []
        now0 = time.monotonic()
        last_progress = {
            "setpoint": now0,
            "preempt": now0,
            "stream_cancel": now0,
            "obs_stat": now0,
        }

        def _w_sp() -> None:
            seq = 1
            while not stop_ev.is_set():
                try:
                    arm.setpoint(
                        execution_id="arm-stress",
                        seq=seq,
                        ttl_ms=150.0,
                        target={"joints": {"shoulder_pan": (seq % 5) * 5.0}},
                    )
                    seq += 1
                    last_progress["setpoint"] = time.monotonic()
                except BaseException as exc:
                    errors.append(("setpoint", exc))
                    return
                time.sleep(0.002)

        def _w_pre() -> None:
            while not stop_ev.is_set():
                try:
                    arm.preempt(mode="retarget", reason="stress")
                    last_progress["preempt"] = time.monotonic()
                except BaseException as exc:
                    errors.append(("preempt", exc))
                    return
                time.sleep(0.004)

        def _w_stream_cancel() -> None:
            cycle = 0
            while not stop_ev.is_set():
                try:
                    if cycle % 3 == 2:
                        arm.cancel_current("stress_cancel")
                    else:
                        arm.invoke("stream_joints", targets={"shoulder_pan": 15.0}, ttl_ms=200.0, duration_s=0.12)
                    cycle += 1
                    last_progress["stream_cancel"] = time.monotonic()
                except BaseException as exc:
                    errors.append(("stream_cancel", exc))
                    return
                time.sleep(0.003)

        def _w_obs_stat() -> None:
            while not stop_ev.is_set():
                try:
                    arm.observe()
                    arm.status()
                    arm.execution_status()
                    last_progress["obs_stat"] = time.monotonic()
                except BaseException as exc:
                    errors.append(("obs_stat", exc))
                    return
                time.sleep(0.004)

        workers = [
            threading.Thread(target=_w_sp, name="arm-stress-sp", daemon=True),
            threading.Thread(target=_w_pre, name="arm-stress-pre", daemon=True),
            threading.Thread(target=_w_stream_cancel, name="arm-stress-sc", daemon=True),
            threading.Thread(target=_w_obs_stat, name="arm-stress-obs", daemon=True),
        ]
        for th in workers:
            th.start()

        deadline = time.monotonic() + 1.65
        while time.monotonic() < deadline:
            if errors:
                stop_ev.set()
                pytest.fail(f"Arm stress worker raised: {errors!r}")
            now = time.monotonic()
            stalled = [k for k, ts in last_progress.items() if now - ts > 0.75]
            if stalled:
                stop_ev.set()
                pytest.fail(f"Arm stress deadlock/stall (>0.75s) in workers: {stalled}")
            time.sleep(0.05)

        stop_ev.set()
        for th in workers:
            th.join(timeout=1.5)
            assert not th.is_alive(), f"Arm stress thread {th.name} hung after 1.5s join"
        assert errors == []
        assert arm.held is False
        assert arm._stopping_or_preempting == 0
    finally:
        node.close_timers()
        arm.close()
