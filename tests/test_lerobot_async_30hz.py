"""Offline M2A-4 tests: 30 Hz async chunks, staleness drops, buffered _action_log, Min ARI, and 3D geometry."""
from __future__ import annotations

import http.server
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from nerv.platform.registry import Registry
from nerv_runtime_lerobot.manage import manage
from nerv_runtime_lerobot.policy import NativeRunner, SmolVLARunner
from nerv_runtime_lerobot.runtime import LeRobotRuntime
from nerv_runtime_lerobot.standard import CHANNELS, JOINTS
from nerv_runtime_sdk.contracts import EnvironmentBinding, RobotProfile
from nerv_runtime_sdk.control import StopFlag
from nerv_runtime_sdk.kinematics import (
    SO101Kinematics,
    invert_transform,
    make_transform,
    pinhole_intrinsics_from_fovy,
)
from nerv_runtime_sdk.node import BodyNode, build_app
from test_lerobot_adapter import runtime_fixture
from test_standard_product import checkpoint, primitive_fixture

_FORBIDDEN_WORLD_KEYS = {
    "world",
    "world_pose",
    "world_position",
    "T_world_from_camera",
    "T_world_from_base",
    "transform_world_from_camera",
    "transform_world_from_base",
    "table_height_m",
    "cam_xpos",
    "cam_xmat",
}


def _skill_runtime(tmp_path: Path, *, max_runtime_s: float = 1.0, max_action_age_s: float = 0.5, cancel_timeout_s: float = 5.0):
    spec = Registry().body("arm-lerobot-so101")
    settings = {
        **spec.buses["real"].settings,
        "policy_device": "cpu",
        "max_runtime_s": max_runtime_s,
        "max_action_age_s": max_action_age_s,
        "cancel_timeout_s": cancel_timeout_s,
        "control_rate_hz": 30,
    }
    profile = {**spec.model_dump(), "skills": {}}
    runtime = LeRobotRuntime(
        RobotProfile(id=spec.name, family=spec.family, configuration=profile),
        EnvironmentBinding(id="fixture", profile_id=spec.name, mode="real", provider="lerobot0.6.1", configuration=settings),
    )
    runtime._artifacts = {"snack_into_box": {}}
    runtime._action_log = tmp_path / "events.jsonl"
    writes: list[tuple[float, dict]] = []
    positions = dict.fromkeys(CHANNELS, 0.0)

    def send(action):
        writes.append((time.monotonic(), dict(action)))
        positions.update(action)
        return dict(action)

    runtime._robot = SimpleNamespace(
        send_action=send,
        cameras={},
        config=SimpleNamespace(disable_torque_on_disconnect=False),
        disconnect=lambda: None,
    )
    runtime._positions = lambda: dict(positions)
    runtime._capture = lambda: (dict(positions), {"top": time.perf_counter(), "wrist": time.perf_counter()})
    runtime._device.validate_targets = lambda _a: None
    runtime.dispatch.enable(True)
    return runtime, writes


# ---------------------------------------------------------------------------
# 1. Policy Runner predict_chunk & handover invariants
# ---------------------------------------------------------------------------
def test_native_and_smolvla_predict_chunk(monkeypatch):
    class FakeTensor:
        def __init__(self, arr):
            self._arr = np.asarray(arr, dtype=np.float32)

        @property
        def ndim(self):
            return self._arr.ndim

        @property
        def shape(self):
            return self._arr.shape

        def __getitem__(self, item):
            return FakeTensor(self._arr[item])

        def squeeze(self, axis=0):
            return FakeTensor(np.squeeze(self._arr, axis=axis))

        def cpu(self):
            return self

        def tolist(self):
            return self._arr.tolist()

    class FakeInferenceMode:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_torch = SimpleNamespace(inference_mode=lambda: FakeInferenceMode())
    fake_utils = SimpleNamespace(prepare_observation_for_inference=lambda frame, device: frame)
    fake_lerobot_policies = SimpleNamespace(utils=fake_utils)
    fake_lerobot = SimpleNamespace(policies=fake_lerobot_policies)
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "lerobot", fake_lerobot)
    monkeypatch.setitem(sys.modules, "lerobot.policies", fake_lerobot_policies)
    monkeypatch.setitem(sys.modules, "lerobot.policies.utils", fake_utils)

    manifest = {
        "state_names": list(CHANNELS),
        "action_names": list(CHANNELS),
        "image_names": [],
    }
    runner = NativeRunner.__new__(NativeRunner)
    runner.manifest = manifest
    runner.device = "cpu"
    runner.pre = lambda x: x
    runner.post = lambda x: x
    chunk_data = np.arange(18, dtype=np.float32).reshape(1, 3, 6)
    runner.policy = SimpleNamespace(
        config=SimpleNamespace(n_action_steps=3),
        predict_action_chunk=lambda _inp: FakeTensor(chunk_data),
        select_action=lambda _inp: FakeTensor(chunk_data[:, 0, :]),
    )

    chunk = runner.predict_chunk(dict.fromkeys(CHANNELS, 0.0))
    assert len(chunk) == 3
    assert [step["shoulder_pan.pos"] for step in chunk] == [0.0, 6.0, 12.0]

    # Single-step fallback when n_action_steps == 1
    runner.policy.config.n_action_steps = 1
    single = runner.predict_chunk(dict.fromkeys(CHANNELS, 0.0))
    assert len(single) == 1
    assert single[0]["shoulder_pan.pos"] == 0.0

    # SmolVLARunner preserves strict 1-step execution
    smol = SmolVLARunner.__new__(SmolVLARunner)
    smol.manifest = manifest
    smol.engines = {"pick": SimpleNamespace(get_action=lambda _f: np.ones(6, dtype=np.float32))}
    smol_chunk = smol.predict_chunk(dict.fromkeys(CHANNELS, 0.0), task="pick")
    assert len(smol_chunk) == 1 and smol_chunk[0] == dict.fromkeys(CHANNELS, 1.0)


# ---------------------------------------------------------------------------
# 2. Async 30 Hz Chunk Execution, Staleness Zero-Emit, & Non-Blocking Cancel
# ---------------------------------------------------------------------------
def test_async_30hz_holds_cadence_under_slow_chunk_inference(tmp_path, monkeypatch):
    monkeypatch.setattr("nerv_runtime_lerobot.policy.artifact_files", lambda _: None)
    runtime, writes = _skill_runtime(tmp_path, max_runtime_s=0.75, max_action_age_s=0.5)
    infer_calls = {"count": 0}

    class ChunkRunner:
        def reset(self):
            pass

        def predict_chunk(self, _raw):
            infer_calls["count"] += 1
            time.sleep(0.12)  # 120 ms inference (> 33 ms tick!) returning a 6-step chunk
            base = float(infer_calls["count"])
            return [{**dict.fromkeys(CHANNELS, 0.0), "shoulder_pan.pos": base + 0.1 * i} for i in range(6)]

    runtime._runner, runtime._policy_id = ChunkRunner(), "snack_into_box"
    state = runtime.invoke("snack_into_box")["data"]
    final = runtime.execution.wait(state["execution_id"], 3.0)
    assert final["state"] == "finished"
    assert final["result"]["reason"] == "time_limit"
    # Even with 120 ms inference (~5-6 inferences in 0.75s), 30 Hz foreground emits >= 15 actions (~0.63s active after 1st chunk)
    assert infer_calls["count"] <= 8
    assert len(writes) >= 15


def test_stale_chunks_and_aged_stamps_emit_zero_stale_frames(tmp_path, monkeypatch):
    monkeypatch.setattr("nerv_runtime_lerobot.policy.artifact_files", lambda _: None)

    # Case A: Slow inference exceeds max_action_age_s -> 0 writes, no crash
    runtime_a, writes_a = _skill_runtime(tmp_path / "a", max_runtime_s=0.25, max_action_age_s=0.05)

    class SlowRunner:
        def reset(self):
            pass

        def action(self, _raw):
            time.sleep(0.09)
            return {**dict.fromkeys(CHANNELS, 0.0), "shoulder_pan.pos": 9.0}

    runtime_a._runner, runtime_a._policy_id = SlowRunner(), "snack_into_box"
    st_a = runtime_a.invoke("snack_into_box")["data"]
    final_a = runtime_a.execution.wait(st_a["execution_id"], 2.0)
    assert final_a["state"] == "finished"
    records_a = [json.loads(line) for line in runtime_a._action_log.read_text(encoding="utf-8").splitlines()]
    assert [r for r in records_a if r["kind"] == "motion"] == []
    assert not any(w[1]["shoulder_pan.pos"] == 9.0 for w in writes_a)

    # Case B: Aged camera timestamps -> 0 stale writes, no crash
    runtime_b, writes_b = _skill_runtime(tmp_path / "b", max_runtime_s=0.2, max_action_age_s=0.05)
    runtime_b._capture = lambda: (dict.fromkeys(CHANNELS, 0.0), {"top": time.perf_counter() - 1.0})
    runtime_b._runner = SimpleNamespace(reset=lambda: None, action=lambda _r: {**dict.fromkeys(CHANNELS, 0.0), "shoulder_pan.pos": 7.0})
    runtime_b._policy_id = "snack_into_box"
    st_b = runtime_b.invoke("snack_into_box")["data"]
    final_b = runtime_b.execution.wait(st_b["execution_id"], 2.0)
    assert final_b["state"] == "finished"
    records_b = [json.loads(line) for line in runtime_b._action_log.read_text(encoding="utf-8").splitlines()]
    assert [r for r in records_b if r["kind"] == "motion"] == []
    assert not any(w[1]["shoulder_pan.pos"] == 7.0 for w in writes_b)


def test_cancel_with_5s_timeout_returns_immediately_when_inference_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr("nerv_runtime_lerobot.policy.artifact_files", lambda _: None)
    runtime, writes = _skill_runtime(tmp_path, max_runtime_s=5.0, cancel_timeout_s=5.0)
    entered, release = threading.Event(), threading.Event()

    class BlockedRunner:
        def reset(self):
            pass

        def action(self, _raw):
            entered.set()
            assert release.wait(2.0)
            return {**dict.fromkeys(CHANNELS, 0.0), "shoulder_pan.pos": 25.0}

    runtime._runner, runtime._policy_id = BlockedRunner(), "snack_into_box"
    st = runtime.invoke("snack_into_box")["data"]
    assert entered.wait(1.0)
    t0 = time.monotonic()
    cancel_res = runtime.cancel_current("operator-cancel")
    elapsed = time.monotonic() - t0
    assert cancel_res["ok"] is True
    assert elapsed < 0.3  # Must NOT block for cancel_timeout_s=5.0!
    assert [w[1] for w in writes] == [dict.fromkeys(CHANNELS, 0.0)]
    release.set()
    runtime.execution.wait(st["execution_id"], 1.0)
    assert [w[1] for w in writes] == [dict.fromkeys(CHANNELS, 0.0)]


# ---------------------------------------------------------------------------
# 3. Buffered _action_log
# ---------------------------------------------------------------------------
def test_buffered_action_log_batches_flight_and_flushes_synchronously(tmp_path, monkeypatch):
    monkeypatch.setattr("nerv_runtime_lerobot.policy.artifact_files", lambda _: None)
    runtime, _writes = _skill_runtime(tmp_path, max_runtime_s=2.1)
    runtime._runner = SimpleNamespace(
        reset=lambda: None,
        predict_chunk=lambda _raw: [dict.fromkeys(CHANNELS, 0.0) for _ in range(6)],
    )
    runtime._policy_id = "snack_into_box"

    open_calls = {"count": 0}
    orig_open = Path.open

    def tracked_open(self_path, *args, **kwargs):
        if self_path == runtime._action_log and args and "a" in str(args[0]):
            open_calls["count"] += 1
        return orig_open(self_path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracked_open)

    st = runtime.invoke("snack_into_box")["data"]
    final = runtime.execution.wait(st["execution_id"], 5.0)
    assert final["state"] == "finished"

    # Over ~2.1s at 30 Hz (~60 ticks = 120 JSONL lines), file opens must stay <= 6 (vs ~120 previously)
    assert 1 <= open_calls["count"] <= 6
    lines = runtime._action_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 100
    assert json.loads(lines[-1])["phase"] == "result"

    # Synchronous flush on hold and on close()
    log2 = tmp_path / "hold_events.jsonl"
    runtime._action_log = log2
    runtime._send_recorded(dict.fromkeys(CHANNELS, 0.0), kind="motion")
    assert not log2.exists()  # Buffered while normal motion < batch/interval
    runtime.close()
    assert log2.is_file()
    assert len(log2.read_text(encoding="utf-8").splitlines()) == 2

    # Synchronous flush on kind="hold"
    rt2, _ = runtime_fixture()
    rt2._action_log = tmp_path / "hold_now.jsonl"
    rt2._send_recorded = LeRobotRuntime._send_recorded.__get__(rt2)
    rt2._send_recorded({"joint.pos": 1.0}, kind="hold")
    assert rt2._action_log.is_file()
    assert len(rt2._action_log.read_text(encoding="utf-8").splitlines()) == 2


# ---------------------------------------------------------------------------
# 4. 3D Geometry Tools (deproject_pixel, fk_reachability_mask) & BodyNode tool_read
# ---------------------------------------------------------------------------
def _make_top_calibration_and_depth(tmp_path: Path):
    kin = SO101Kinematics()
    w, h, fovy = 640, 480, 58.0
    fx, fy, cx, cy = pinhole_intrinsics_from_fovy(w, h, fovy)
    # Camera mounted at [0.22, 0.0, 0.45] looking straight down (-Z_base = -Z_cam in OpenGL, Y_cam = -X_base or similar)
    t_base_top = make_transform([0.22, 0.0, 0.45], [1.0, 0.0, 0.0, 0.0])
    p_target = np.array([0.24, 0.05, 0.03, 1.0])
    p_cam = invert_transform(t_base_top) @ p_target
    depth_m = -float(p_cam[2])
    u_tgt = int(round(cx + fx * p_cam[0] / depth_m))
    v_tgt = int(round(cy - fy * p_cam[1] / depth_m))
    depth_img = np.full((h, w), depth_m, dtype="<f4")

    cal_path = tmp_path / ".robot_calibration.json"
    cal_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "frame": "base",
                "cameras": {
                    "camera:top": {
                        "mount": "fixed",
                        "convention": "opengl",
                        "width": w,
                        "height": h,
                        "fovy_deg": fovy,
                        "transform_base_from_camera": t_base_top.tolist(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return kin, cal_path, depth_img, (w, h, fovy), (u_tgt, v_tgt), p_target[:3]


def test_lerobot_deproject_pixel_and_fk_reachability_mask_and_body_node_tool_read(tmp_path):
    kin, cal_path, depth_img, (w, h, fovy), (u_tgt, v_tgt), p_gt = _make_top_calibration_and_depth(tmp_path)

    class DepthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/sensors/camera:top/depth"):
                cam_fovy = fovy
            elif self.path.startswith("/sensors/camera:wrist/depth"):
                cam_fovy = kin.WRIST_CAMERA_FOVY_DEG
            else:
                self.send_response(404)
                self.end_headers()
                return
            payload = depth_img.tobytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("X-Depth-Encoding", "32FC1")
            self.send_header("X-Image-Width", str(w))
            self.send_header("X-Image-Height", str(h))
            self.send_header("X-Camera-Fovy-Deg", str(cam_fovy))
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DepthHandler)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        world_url = f"http://127.0.0.1:{server.server_address[1]}"
        spec = Registry().body("arm-lerobot-so101")
        settings = {
            **spec.buses["real"].settings,
            "policy_device": "cpu",
            "calibration_path": str(cal_path),
            "world_url": world_url,
        }
        rt = LeRobotRuntime(
            RobotProfile(id=spec.name, family=spec.family, configuration={**spec.model_dump(), "skills": {}}),
            EnvironmentBinding(id="geo", profile_id=spec.name, mode="real", provider="lerobot0.6.1", configuration=settings),
        )
        # Disarmed robot with valid positions for wrist FK
        q_map = dict.fromkeys(CHANNELS, 0.0)
        q_map["shoulder_pan.pos"] = 12.0
        q_map["shoulder_lift.pos"] = -25.0
        rt._robot = SimpleNamespace(cameras={"top": object(), "wrist": object()})
        rt._positions = lambda: dict(q_map)

        # 1. Fixed top camera deprojection (< 5 mm, 0 GT leak)
        res = rt.deproject_pixel("camera:top", u_tgt, v_tgt)
        assert res["ok"] is True and res["valid"] is True and res["frame"] == "base"
        assert not (_FORBIDDEN_WORLD_KEYS & set(res))
        assert np.linalg.norm(np.array([res["x_base"], res["y_base"], res["z_base"]]) - p_gt) < 0.005

        # 2. Wrist camera FK deprojection (< 5 mm against analytical wrist_camera_pose, 0 GT leak)
        w_res = rt.deproject_pixel("wrist", 320, 240)
        assert w_res["ok"] is True and w_res["valid"] is True and w_res["frame"] == "base"
        assert not (_FORBIDDEN_WORLD_KEYS & set(w_res))
        q_rad = kin.q_dict_to_array({jn: q_map[f"{jn}.pos"] for jn in JOINTS}, unit="deg")
        t_wrist = kin.wrist_camera_pose(q_rad, frame="base")
        expected_wrist_pt = (t_wrist @ np.array([0.0, 0.0, -float(depth_img[240, 320]), 1.0]))[:3]
        assert np.linalg.norm(np.array([w_res["x_base"], w_res["y_base"], w_res["z_base"]]) - expected_wrist_pt) < 0.005

        # 3. Invalid inputs rejected cleanly (bool, np.bool_, str, NaN, Inf, [1, 64] grid bounds)
        for bad_u, bad_v in (
            (True, 100),
            (np.bool_(True), 100),
            ("320", 100),
            (100, "240"),
            (float("nan"), 100),
            (100, float("inf")),
        ):
            bad = rt.deproject_pixel("camera:top", bad_u, bad_v)
            assert bad["ok"] is False and bad["valid"] is False and bad["frame"] == "base"
            inv_bad = rt.invoke("deproject_pixel", camera="camera:top", u=bad_u, v=bad_v)
            assert inv_bad["ok"] is False and inv_bad["data"]["valid"] is False
        for bad_grid in (True, np.bool_(False), 0, 65):
            bad_m = rt.fk_reachability_mask("camera:top", grid_rows=bad_grid, grid_cols=16)
            assert bad_m["ok"] is False

        # 3b. Calibration (width, height) vs depth shape mismatch fails closed
        rt._depth_fetcher = lambda _cam: (
            np.full((240, 320), 0.4, dtype=np.float32),
            {"width": 320, "height": 240, "fovy_deg": fovy, "encoding": "32FC1"},
        )
        mismatch = rt.deproject_pixel("camera:top", 160, 120)
        assert mismatch["ok"] is False and mismatch["valid"] is False
        assert mismatch["frame"] == "base" and mismatch["reason"] == "depth_resolution_mismatch"
        rt._depth_fetcher = None

        # 4. Forbidden world-key calibration fails closed
        bad_cal = tmp_path / "bad_cal.json"
        bad_cal.write_text(json.dumps({**json.loads(cal_path.read_text()), "world_pose": [0, 0, 0]}), encoding="utf-8")
        rt.settings["calibration_path"] = str(bad_cal)
        leaked = rt.deproject_pixel("camera:top", u_tgt, v_tgt)
        assert leaked["ok"] is False and "forbidden" in leaked["reason"]
        rt.settings["calibration_path"] = str(cal_path)

        # 5. BodyNode disarmed tool_read surface preserves full structuredContent
        node = BodyNode(rt, guidance="arm", stop=StopFlag(), armed=False, require_control=True)
        try:
            from fastapi.testclient import TestClient

            with TestClient(build_app(node, [])) as _:
                action_kinds = {a["name"]: a["kind"] for a in node.actions()}
                assert action_kinds["deproject_pixel"] == "read"
                assert action_kinds["fk_reachability_mask"] == "read"
                assert action_kinds["move_pose"] == "primitive"
                assert action_kinds["move_delta"] == "primitive"
                out_dp = node.invoke("deproject_pixel", camera="top", u=u_tgt, v=v_tgt)
                assert out_dp["ok"] is True and out_dp["data"]["valid"] is True
                out_fk = node.invoke("fk_reachability_mask", camera="camera:top", grid_rows=8, grid_cols=12)
                assert out_fk["ok"] is True
                assert out_fk["data"]["grid_rows"] == 8 and out_fk["data"]["grid_cols"] == 12
                assert len(out_fk["data"]["reachable_cells"]) > 5
                assert not (_FORBIDDEN_WORLD_KEYS & set(out_fk["data"]))
        finally:
            node.close_timers()
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 5. Min ARI (move_pose, move_delta) & Reserved Policy IDs
# ---------------------------------------------------------------------------
def test_lerobot_move_pose_move_delta_and_fail_closed_guards(tmp_path):
    kin = SO101Kinematics()
    runtime, writes = primitive_fixture(tmp_path)
    # Start near a well-conditioned mid-workspace configuration
    start_rad = np.array([0.0, -0.6, 0.5, 0.9, 0.0], dtype=np.float64)
    start_deg = kin.array_to_q_dict(start_rad, unit="deg")
    cur_pos = {**{f"{jn}.pos": float(start_deg[jn]) for jn in JOINTS}, "gripper.pos": 20.0}

    def send(action):
        writes.append(dict(action))
        cur_pos.update(action)
        return dict(action)

    runtime._robot.send_action = send
    runtime._robot.cameras = {}
    runtime._positions = lambda: dict(cur_pos)
    runtime._capture = lambda: (dict(cur_pos), {"top": time.perf_counter()})
    runtime._observations.clear()
    runtime._observations.append((1, time.monotonic()))
    runtime._decision_positions[1] = dict(cur_pos)

    p0 = kin.fk(start_rad, frame="base")[:3, 3]
    target_pos = p0 + np.array([0.015, 0.015, -0.01])

    res = runtime.invoke(
        "move_pose",
        x_m=float(target_pos[0]),
        y_m=float(target_pos[1]),
        z_m=float(target_pos[2]),
        duration_s=0.3,
        frame_seq=1,
        instance_id=runtime._instance,
    )
    assert res["ok"] is True, res
    state = runtime.execution.wait(res["data"]["execution_id"], 2.0)
    assert state["state"] == "finished"
    assert state["result"]["frame"] == "base"
    assert np.linalg.norm(np.array(state["result"]["ee_pos_m"]) - target_pos) < 0.005

    # Refresh observation for move_delta
    obs_state, _ = runtime.observe()
    res_d = runtime.invoke(
        "move_delta",
        dx_m=-0.01,
        dy_m=0.0,
        dz_m=0.015,
        duration_s=0.3,
        frame_seq=obs_state["frame_seq"],
        instance_id=runtime._instance,
    )
    assert res_d["ok"] is True, res_d
    state_d = runtime.execution.wait(res_d["data"]["execution_id"], 2.0)
    assert state_d["state"] == "finished"
    expected_p2 = np.array(state["result"]["ee_pos_m"]) + np.array([-0.01, 0.0, 0.015])
    assert np.linalg.norm(np.array(state_d["result"]["ee_pos_m"]) - expected_p2) < 0.005

    # Fail-closed rejections: zero bus writes
    obs2, _ = runtime.observe()
    writes_before = len(writes)

    # Unreachable outside workspace envelope
    rej = runtime.invoke(
        "move_pose",
        x_m=5.0,
        y_m=0.0,
        z_m=0.5,
        duration_s=0.3,
        frame_seq=obs2["frame_seq"],
        instance_id=runtime._instance,
    )
    assert rej["ok"] is False
    assert rej["data"]["reason"] == "outside_workspace_envelope"

    # Conflicting quat_wxyz + rpy_deg
    with pytest.raises(ValueError, match="not both"):
        runtime.invoke(
            "move_pose",
            x_m=float(target_pos[0]),
            y_m=float(target_pos[1]),
            z_m=float(target_pos[2]),
            quat_wxyz=[1, 0, 0, 0],
            rpy_deg=[0, 0, 0],
            duration_s=0.3,
            frame_seq=obs2["frame_seq"],
            instance_id=runtime._instance,
        )

    # Non-finite coordinates
    with pytest.raises(ValueError, match="finite"):
        runtime.invoke(
            "move_delta",
            dx_m=float("nan"),
            dy_m=0.0,
            dz_m=0.0,
            duration_s=0.3,
            frame_seq=obs2["frame_seq"],
            instance_id=runtime._instance,
        )

    # max_step_deg guard when IK jump exceeds 30 deg
    runtime.settings["max_step_deg"] = 0.5
    with pytest.raises(ValueError, match="single-command limit"):
        runtime.invoke(
            "move_delta",
            dx_m=0.02,
            dy_m=0.02,
            dz_m=0.0,
            duration_s=0.3,
            frame_seq=obs2["frame_seq"],
            instance_id=runtime._instance,
        )
    assert len(writes) == writes_before


def test_manage_reserves_new_control_and_geometry_ids(tmp_path):
    home = tmp_path / "home"
    (home / "bodies/arm-lerobot-so101").mkdir(parents=True)
    (home / "bodies/arm-lerobot-so101/body.yaml").write_text("skills: {}\nbuses: {real: {python: ''}}\n")
    model = checkpoint(tmp_path / "model")
    for reserved in ("move_pose", "move_delta", "deproject_pixel", "fk_reachability_mask"):
        with pytest.raises(ValueError, match="reserved"):
            manage(
                "import",
                {"path": str(model), "id": reserved, "conditions": "test", "standard_declared": True},
                home,
            )


def test_io_contention_staleness_boundary_drops_chunk_without_crashing(tmp_path, monkeypatch):
    monkeypatch.setattr("nerv_runtime_lerobot.policy.artifact_files", lambda _: None)
    runtime, writes = _skill_runtime(tmp_path, max_runtime_s=0.45, max_action_age_s=0.08)
    cap_calls = {"count": 0}
    infer_calls = {"count": 0}
    positions = dict.fromkeys(CHANNELS, 0.0)

    def contended_capture():
        with runtime._io:
            cap_calls["count"] += 1
            idx = cap_calls["count"]
            stamp = time.perf_counter()
            if idx == 2:
                # Hold _io long enough while chunk 1 waits on _io to push chunk 1 past max_action_age_s=0.08.
                time.sleep(0.055)
            else:
                time.sleep(0.005)
            return dict(positions), {"top": stamp, "wrist": stamp}

    class ContendedRunner:
        def reset(self):
            pass

        def predict_chunk(self, _raw):
            infer_calls["count"] += 1
            idx = infer_calls["count"]
            if idx == 1:
                time.sleep(0.045)
                return [{**dict.fromkeys(CHANNELS, 0.0), "shoulder_pan.pos": 1.0 + 0.1 * i} for i in range(4)]
            time.sleep(0.01)
            return [{**dict.fromkeys(CHANNELS, 0.0), "shoulder_pan.pos": 2.0 + 0.1 * i} for i in range(4)]

    runtime._capture = contended_capture
    runtime._runner, runtime._policy_id = ContendedRunner(), "snack_into_box"
    st = runtime.invoke("snack_into_box")["data"]
    final = runtime.execution.wait(st["execution_id"], 3.0)
    assert final["state"] == "finished", final
    assert final["result"]["reason"] == "time_limit"
    # Zero stale writes from chunk 1 (1.x); fresh chunks (2.x) still executed.
    assert not any(1.0 <= w[1]["shoulder_pan.pos"] < 2.0 for w in writes)
    assert any(w[1]["shoulder_pan.pos"] >= 2.0 for w in writes)


def test_validate_targets_delay_staleness_boundary_drops_chunk_without_crashing(tmp_path, monkeypatch):
    monkeypatch.setattr("nerv_runtime_lerobot.policy.artifact_files", lambda _: None)
    runtime, writes = _skill_runtime(tmp_path, max_runtime_s=0.45, max_action_age_s=0.06)
    infer_calls = {"count": 0}

    class SlowValidateRunner:
        def reset(self):
            pass

        def predict_chunk(self, _raw):
            infer_calls["count"] += 1
            if infer_calls["count"] == 1:
                time.sleep(0.025)
                return [{**dict.fromkeys(CHANNELS, 0.0), "shoulder_pan.pos": 11.0} for _ in range(3)]
            time.sleep(0.005)
            return [{**dict.fromkeys(CHANNELS, 0.0), "shoulder_pan.pos": 22.0} for _ in range(3)]

    def slow_validate(action):
        if action.get("shoulder_pan.pos") == 11.0:
            time.sleep(0.05)

    runtime._device.validate_targets = slow_validate
    runtime._runner, runtime._policy_id = SlowValidateRunner(), "snack_into_box"
    st = runtime.invoke("snack_into_box")["data"]
    final = runtime.execution.wait(st["execution_id"], 3.0)
    assert final["state"] == "finished", final
    assert final["result"]["reason"] == "time_limit"
    assert not any(w[1]["shoulder_pan.pos"] == 11.0 for w in writes)
    assert any(w[1]["shoulder_pan.pos"] == 22.0 for w in writes)
    records = [json.loads(line) for line in runtime._action_log.read_text(encoding="utf-8").splitlines()]
    assert all(isinstance(r, dict) for r in records)


def test_infer_loop_runner_reset_error_handling(tmp_path, monkeypatch):
    monkeypatch.setattr("nerv_runtime_lerobot.policy.artifact_files", lambda _: None)
    unhandled: list[BaseException] = []
    orig_hook = threading.excepthook

    def capture_hook(args):
        unhandled.append(args.exc_value)

    monkeypatch.setattr(threading, "excepthook", capture_hook)
    try:
        # Case A: action fails and finally: runner.reset() also fails -> no unhandled thread error, clean failure
        rt_a, _ = _skill_runtime(tmp_path / "a", max_runtime_s=0.5)
        reset_calls = {"n": 0}

        class BrokenRunner:
            def reset(self):
                reset_calls["n"] += 1
                if reset_calls["n"] >= 2:
                    raise RuntimeError("reset_boom")

            def action(self, _raw):
                raise ValueError("infer_boom")

        rt_a._runner, rt_a._policy_id = BrokenRunner(), "snack_into_box"
        st_a = rt_a.invoke("snack_into_box")["data"]
        final_a = rt_a.execution.wait(st_a["execution_id"], 2.0)
        assert final_a["state"] == "failed"
        assert "ValueError: infer_boom" in final_a["result"]["error"]
        if rt_a._infer_thread is not None:
            rt_a._infer_thread.join(timeout=1.0)
        assert unhandled == []

        # Case B: normal time_limit stop where runner.reset() raises on teardown -> ignored safely
        rt_b, _ = _skill_runtime(tmp_path / "b", max_runtime_s=0.12)
        reset_b = {"n": 0}

        class ResetFailOnStopRunner:
            def reset(self):
                reset_b["n"] += 1
                if reset_b["n"] >= 2:
                    raise RuntimeError("reset_on_stop")

            def action(self, _raw):
                return dict.fromkeys(CHANNELS, 0.0)

        rt_b._runner, rt_b._policy_id = ResetFailOnStopRunner(), "snack_into_box"
        st_b = rt_b.invoke("snack_into_box")["data"]
        final_b = rt_b.execution.wait(st_b["execution_id"], 2.0)
        assert final_b["state"] == "finished"
        assert final_b["result"]["reason"] == "time_limit"
        if rt_b._infer_thread is not None:
            rt_b._infer_thread.join(timeout=1.0)
        assert unhandled == []
    finally:
        monkeypatch.setattr(threading, "excepthook", orig_hook)
