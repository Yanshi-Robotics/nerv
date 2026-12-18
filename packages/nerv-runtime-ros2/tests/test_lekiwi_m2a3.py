"""Offline unit, MuJoCo RGB-D/arm bridge, Protocol 3.2 setpoint/preempt, and provider tests for M2A-3."""
from __future__ import annotations

import json
import math
from pathlib import Path
import threading
from types import SimpleNamespace
import time

from fastapi.testclient import TestClient
import numpy as np
import pytest

from nerv_bridge_mujoco_ros2.world_bridge import ARM_JOINTS, MuJoCoRos2Sim
from nerv_runtime_ros2.provider import Ros2Provider
from nerv_runtime_ros2.runtime import _FORBIDDEN_WORLD_KEYS, Ros2Runtime
from nerv_runtime_ros2.stopping import QuietArmWindow, QuietBaseWindow
from nerv_runtime_ros2.transport import InMemoryRos2Transport, decode_depth_image
from nerv_runtime_sdk.contracts import EnvironmentBinding, RobotProfile
from nerv_runtime_sdk.control import StopFlag
from nerv_runtime_sdk.kinematics import LeKiwiArmKinematics
from nerv_runtime_sdk.node import BodyNode, build_app

REPO_ROOT = Path(__file__).resolve().parents[3]
ARENA_FULL = REPO_ROOT / "nerv-assets" / "build" / "city-sandbox-lekiwi-full.xml"


def _make_runtime(
    *,
    family: str = "mobile_base",
    robot_id: str = "mobile-lekiwi",
    overrides: dict | None = None,
    transport: InMemoryRos2Transport | None = None,
) -> tuple[Ros2Runtime, InMemoryRos2Transport]:
    tp = transport or InMemoryRos2Transport()
    sensors = [{"name": "camera:front"}]
    if family == "mobile_manipulator":
        sensors = [{"name": "camera:front"}, {"name": "camera:wrist"}, {"name": "lidar:scan"}]
    elif family == "aerial_quadrotor":
        sensors = [{"name": "camera:front"}, {"name": "range:down"}, {"name": "imu:base"}]
    else:
        sensors = [{"name": "camera:front"}, {"name": "lidar:scan"}]
    profile = RobotProfile(id=robot_id, family=family, label=robot_id, configuration={"sensors": sensors})
    cams = {
        "camera:front": {
            "image_topic": "/front_camera/image_raw",
            "depth_topic": "/front_camera/depth/image_raw",
            "info_topic": "/front_camera/camera_info",
        }
    }
    if family == "mobile_manipulator":
        cams["camera:wrist"] = {
            "image_topic": "/wrist_camera/image_raw",
            "depth_topic": "/wrist_camera/depth/image_raw",
            "info_topic": "/wrist_camera/camera_info",
        }
    cfg = {
        "cmd_vel_topic": "/base_controller/cmd_vel",
        "odom_topic": "/base_controller/odom",
        "scan_topic": "" if family == "aerial_quadrotor" else "/scan",
        "range_down_topic": "/range/down" if family == "aerial_quadrotor" else "",
        "cameras": cams,
        "supervision_cameras": ["camera:front"],
        "prepare_wait_s": 0.0,
        "control_rate_hz": 25.0,
        "hold_still_s": 0.05,
        "hold_settle_s": 0.5,
        "hold_burst_count": 2,
        "hold_burst_interval_s": 0.005,
        **(overrides or {}),
    }
    binding = EnvironmentBinding(
        id=f"{robot_id}:sim:city-sandbox",
        profile_id=robot_id,
        mode="sim",
        provider="ros2",
        world="city-sandbox",
        configuration=cfg,
    )
    return Ros2Runtime(profile, binding, transport=tp), tp


def _seed_quiet_odom(tp: InMemoryRos2Transport, *, x: float = 0.0, y: float = 0.0, z: float = 0.0, yaw: float = 0.0) -> None:
    now = time.monotonic()
    for i in range(4):
        tp.push_odom(x, y, yaw, 0.0, 0.0, 0.0, z=z, vz=0.0, stamp_s=1.0 + i * 0.03, wall_mono=now + i * 0.03)


def _seed_arm_joints(tp: InMemoryRos2Transport, positions: dict[str, float] | None = None) -> None:
    pos_map = {jn: 0.0 for jn in ARM_JOINTS}
    if positions:
        pos_map.update(positions)
    tp.push_joints(
        list(ARM_JOINTS),
        [pos_map[jn] for jn in ARM_JOINTS],
        [0.0] * len(ARM_JOINTS),
        stamp_s=2.0,
    )


def test_quiet_base_window_max_sample_gap_decoupling():
    # Cold-launch jitter (0.35s gap > 0.20s duration_s) must NOT reset when max_sample_gap_s=0.50.
    win = QuietBaseWindow(
        linear_limit_m_s=0.03,
        angular_limit_rad_s=0.08,
        duration_s=0.20,
        max_age_s=1.0,
        max_sample_gap_s=0.50,
    )
    assert not win.update(1.00, 0.0, 0.0, 0.0, wall_mono=10.0)["stop_confirmed"]
    snap = win.update(1.35, 0.0, 0.0, 0.0, wall_mono=10.35)
    assert snap["stop_confirmed"] is True

    # Gap > max_sample_gap_s (0.55s > 0.50s) MUST reset window.
    snap2 = win.update(1.90, 0.0, 0.0, 0.0, wall_mono=10.90)
    assert snap2["stop_confirmed"] is False

    with pytest.raises(ValueError):
        QuietBaseWindow(max_sample_gap_s=0.0)
    with pytest.raises(ValueError):
        QuietBaseWindow(max_sample_gap_s=True)  # type: ignore[arg-type]

    rt, _ = _make_runtime(overrides={"hold_still_s": 0.20, "hold_max_sample_gap_s": 0.50, "max_sensor_age_s": 2.0})
    assert rt._stop_window.max_sample_gap_s == pytest.approx(0.50)


def test_decode_depth_image_32fc1_16uc1_and_inmemory_transport():
    # 32FC1 little-endian with row padding and non-finite/non-positive filtering.
    arr = np.array([[1.25, float("nan")], [0.0, float("inf")]], dtype="<f4")
    padded = np.zeros((2, 12), dtype=np.uint8)
    padded[:, :8] = np.frombuffer(arr.tobytes(), dtype=np.uint8).reshape(2, 8)
    msg32 = SimpleNamespace(height=2, width=2, step=12, encoding="32FC1", is_bigendian=0, data=padded.tobytes())
    dec32 = decode_depth_image(msg32)
    assert dec32.dtype == np.float32 and dec32.shape == (2, 2)
    assert dec32[0, 0] == pytest.approx(1.25)
    assert np.isnan(dec32[0, 1]) and np.isnan(dec32[1, 0]) and np.isnan(dec32[1, 1])

    # 16UC1 big-endian mm -> m.
    arr16 = np.array([[1500, 0], [420, 2000]], dtype=">u2")
    msg16 = SimpleNamespace(height=2, width=2, step=4, encoding="16UC1", is_bigendian=1, data=arr16.tobytes())
    dec16 = decode_depth_image(msg16)
    assert dec16[0, 0] == pytest.approx(1.5, rel=1e-4)
    assert np.isnan(dec16[0, 1])
    assert dec16[1, 0] == pytest.approx(0.42, rel=1e-4)
    assert dec16[1, 1] == pytest.approx(2.0, rel=1e-4)

    with pytest.raises(ValueError):
        decode_depth_image(SimpleNamespace(height=2, width=2, step=4, encoding="rgb8", is_bigendian=0, data=b"\x00" * 8))

    tp = InMemoryRos2Transport()
    tp.start()
    seen: list[tuple[tuple[str, ...], tuple[float, ...]]] = []
    tp.on_arm_targets = lambda names, pos: seen.append((names, pos))
    tp.publish_arm_targets(["arm_shoulder_pan"], [0.25])
    assert len(tp.arm_targets_history) == 1
    assert seen == [(("arm_shoulder_pan",), (0.25,))]


def test_stream_velocity_setpoint_slew_lidar_geofence_and_deadman():
    # 1. Ground LeKiwi: 10 Hz continuous setpoints with no inter-step zero braking, slew clamp, LiDAR brake, and <1 cycle deadman stop.
    rt, tp = _make_runtime(
        overrides={
            "control_rate_hz": 40.0,
            "max_linear_accel_m_s2": 1.0,
            "max_angular_accel_rad_s2": 2.0,
            "lidar_brake_margin_m": 0.25,
            "hold_still_s": 0.04,
            "hold_settle_s": 0.4,
        }
    )
    rt.prepare()
    _seed_quiet_odom(tp)
    rt.set_armed(True)

    sim_t = {"t": 2.0}
    tp.on_cmd_vel = lambda vx, vy, wz, vz=0.0: tp.push_odom(
        0.0, 0.0, 0.0, vx, vy, wz, stamp_s=(sim_t.__setitem__("t", sim_t["t"] + 0.015) or sim_t["t"])
    )

    try:
        for seq in range(1, 5):
            res = rt.setpoint(execution_id="sp-lekiwi", seq=seq, ttl_ms=250.0, target={"vx": 0.25, "vy": 0.0, "wz": 0.0})
            assert res["ok"] is True
            time.sleep(0.05)

        non_zero = [c for c in tp.cmd_vel_history if c[1] > 0.0]
        assert len(non_zero) >= 4
        # Slew-rate limit: first command must be clamped well below 0.25 m/s and ramp monotonically without zero dips.
        assert non_zero[0][1] < 0.20
        vx_seq = [c[1] for c in tp.cmd_vel_history]
        assert all(v > 0.0 for v in vx_seq), f"Unexpected zero brake between setpoints: {vx_seq}"

        # LiDAR obstacle ahead -> forward vx blocked to 0.0, reverse -vx permitted.
        ranges = np.full(360, 5.0, dtype=np.float64)
        ranges[0] = 0.15
        tp.push_scan(ranges, stamp_s=sim_t["t"] + 0.01)
        tp.cmd_vel_history.clear()
        rt.setpoint(execution_id="sp-lekiwi", seq=5, ttl_ms=250.0, target={"vx": 0.20, "vy": 0.0, "wz": 0.0})
        time.sleep(0.07)
        assert all(abs(c[1]) < 1e-6 for c in tp.cmd_vel_history)

        tp.cmd_vel_history.clear()
        rt.setpoint(execution_id="sp-lekiwi", seq=6, ttl_ms=100.0, target={"vx": -0.20, "vy": 0.0, "wz": 0.0})
        time.sleep(0.04)
        assert any(c[1] < -0.01 for c in tp.cmd_vel_history)

        # Deadman expiry (<1 cycle after ttl_ms + settle) -> zero burst + stop_confirmed=True.
        time.sleep(0.25)
        st = rt.execution_status()
        assert st["running"] is False
        assert st["stop_confirmed"] is True
        assert tp.cmd_vel_history[-1][1:4] == (0.0, 0.0, 0.0)
    finally:
        rt.close()

    # 2. Aerial Kite-1: 3D vz setpoint + altitude ceiling geofence.
    rt_air, tp_air = _make_runtime(
        family="aerial_quadrotor",
        robot_id="drone-kite1",
        overrides={"control_rate_hz": 40.0, "max_altitude_m": 2.2, "hold_still_s": 0.04, "hold_settle_s": 0.4},
    )
    rt_air.prepare()
    _seed_quiet_odom(tp_air, z=2.25)
    rt_air.set_armed(True)
    tp_air.on_cmd_vel = lambda vx, vy, wz, vz=0.0: tp_air.push_odom(
        0.0, 0.0, 0.0, vx, vy, wz, z=2.25, vz=vz, stamp_s=time.monotonic()
    )
    try:
        res_air = rt_air.setpoint(execution_id="sp-kite", seq=1, ttl_ms=200.0, target={"vx": 0.1, "vy": 0.0, "vz": 0.4, "wz": 0.0})
        assert res_air["ok"] is True
        time.sleep(0.06)
        assert any(c[1] > 0.0 and c[3] == 0.0 for c in tp_air.cmd_vel_3d_history)
    finally:
        rt_air.close()


def test_body_node_soft_preempt_deadman_and_decelerating_progress():
    rt, tp = _make_runtime(
        overrides={
            "control_rate_hz": 40.0,
            "hold_still_s": 0.04,
            "hold_settle_s": 0.5,
            "max_observation_age_s": 5.0,
            "supervision_timeout_s": 5.0,
        }
    )
    rt.prepare()
    tp.push_camera("camera:front", np.zeros((8, 8, 3), dtype=np.uint8), stamp_s=1.0)
    _seed_quiet_odom(tp)
    sim_t = {"t": 2.0}
    tp.on_cmd_vel = lambda vx, vy, wz, vz=0.0: tp.push_odom(
        0.0, 0.0, 0.0, vx, vy, wz, stamp_s=(sim_t.__setitem__("t", sim_t["t"] + 0.015) or sim_t["t"])
    )

    node = BodyNode(rt, guidance="test", stop=StopFlag(), armed=False, require_control=True)
    app = build_app(node, [])
    try:
        with TestClient(app) as client:
            assert client.post("/config", json={"key": "armed", "value": "true"}).json()["ok"] is True
            claim = client.post(
                "/control/claim",
                json={
                    "token": "tok-m2a3",
                    "owner": "agent-1",
                    "generation": 1,
                    "allowed_actions": ["stream_velocity", "drive_velocity"],
                    "max_runtime_s": 30.0,
                    "action_budget": 10,
                },
            )
            assert claim.status_code == 200 and claim.json()["ok"] is True

            obs_state, _ = rt.observe()
            unacked_seq = obs_state["frame_seq"]

            sp_res = client.post(
                "/executions/setpoint",
                json={
                    "token": "tok-m2a3",
                    "generation": 1,
                    "execution_id": "exec-preempt",
                    "seq": 1,
                    "ttl_ms": 400.0,
                    "target": {"vx": 0.2, "vy": 0.0, "wz": 0.0},
                },
            )
            assert sp_res.status_code == 200 and sp_res.json()["ok"] is True
            time.sleep(0.05)
            st_mid = client.post("/executions/status").json()
            assert st_mid["running"] is True
            assert st_mid["setpoint_active"] is True

            pre_res = client.post(
                "/executions/preempt",
                json={"token": "tok-m2a3", "generation": 1, "mode": "early_stop", "reason": "target_reached"},
            )
            assert pre_res.status_code == 200
            pre_body = pre_res.json()
            assert pre_body["ok"] is True
            assert pre_body["held"] is False
            assert pre_body["escalated_to_hold"] is False
            assert pre_body["stop_confirmed"] is True
            # Token, armed, and observation receipt MUST survive soft preempt!
            assert node.armed is True
            assert rt.supervise(unacked_seq)["ok"] is True

            # Deadman TTL via BodyNode must finish without double 2s wait.
            t0 = time.monotonic()
            sp_dead = client.post(
                "/executions/setpoint",
                json={
                    "token": "tok-m2a3",
                    "generation": 1,
                    "execution_id": "exec-deadman",
                    "seq": 2,
                    "ttl_ms": 90.0,
                    "target": {"vx": 0.15, "vy": 0.0, "wz": 0.0},
                },
            )
            assert sp_dead.status_code == 200 and sp_dead.json()["ok"] is True
            time.sleep(0.25)
            st_dead = client.post("/executions/status").json()
            assert st_dead["running"] is False
            assert st_dead["stop_confirmed"] is True
            assert time.monotonic() - t0 < 0.8

        # Progress callback receives (1.0, "decelerating") on drive_velocity and stream_velocity.
        rt.prepare()
        _seed_quiet_odom(tp)
        rt.set_armed(True)
        events: list[tuple[float, str]] = []
        drv = rt.invoke(
            "drive_velocity",
            vx_m_s=0.1,
            vy_m_s=0.0,
            wz_rad_s=0.0,
            duration_s=0.12,
            _progress=lambda p, m: events.append((p, m)),
        )
        assert drv["ok"] is True
        assert any(p == 1.0 and m == "decelerating" for p, m in events)

        events_sv: list[tuple[float, str]] = []
        sv = rt.invoke(
            "stream_velocity",
            vx_m_s=0.12,
            vy_m_s=0.0,
            wz_rad_s=0.0,
            ttl_ms=300.0,
            duration_s=0.12,
            _progress=lambda p, m: events_sv.append((p, m)),
        )
        assert sv["ok"] is True and sv["data"]["stop_confirmed"] is True
        assert any(p == 1.0 and m == "decelerating" for p, m in events_sv)
    finally:
        rt.close()


def test_world_bridge_rgbd_deproject_accuracy_and_arm_actuation(tmp_path):
    sim = MuJoCoRos2Sim(ARENA_FULL, body_name="mobile-manipulator-lekiwi", enable_renderer=True)
    try:
        # 1. RGB-D: <=1-LSB GPU render parity (pre/during/post disable_depth_rendering) + 32FC1 metric depth.
        rgb_only, _ = sim.render_camera("front_camera")
        rgb_d, depth_d, sim_t = sim.render_camera_rgbd("front_camera")
        rgb_after, _ = sim.render_camera("front_camera")
        for candidate in (rgb_d, rgb_after):
            assert candidate.shape == rgb_only.shape and candidate.dtype == np.uint8
            diff = np.abs(rgb_only.astype(np.int16) - candidate.astype(np.int16))
            assert float(np.mean(diff)) < 1e-3
            assert int(np.max(diff)) <= 1
        assert depth_d.shape == (480, 640) and depth_d.dtype == np.float32
        assert np.isfinite(depth_d[360, 320]) and depth_d[360, 320] > 0.05

        # 2. Deproject ground pixel (319.5, 360) via Ros2Runtime -> base-frame z_base matches 0.0 within < 5 mm!
        rt, tp = _make_runtime(family="mobile_manipulator", robot_id="mobile-manipulator-lekiwi")
        rt.prepare()
        try:
            _seed_arm_joints(tp)
            tp.push_depth("camera:front", depth_d, stamp_s=sim_t)
            ci = sim.camera_info("front_camera", "front_camera_optical_frame")
            tp.push_camera_info(
                "camera:front",
                ci["width"],
                ci["height"],
                fx=ci["k"][0],
                fy=ci["k"][4],
                cx=ci["k"][2],
                cy=ci["k"][5],
                stamp_s=sim_t,
            )
            deproj = rt.invoke("deproject_pixel", camera="camera:front", u=319.5, v=360.0)
            assert deproj["ok"] is True
            d_data = deproj["data"]
            assert d_data["valid"] is True and d_data["frame"] == "base"
            assert abs(d_data["z_base"] - 0.0) < 0.005, f"Expected z_base ~ 0.0 (< 5mm), got {d_data}"
            assert not (_FORBIDDEN_WORLD_KEYS & set(d_data))

            # Wrist camera deprojection + radius_px median + reachability mask.
            _, wrist_depth, w_t = sim.render_camera_rgbd("wrist_camera")
            tp.push_depth("camera:wrist", wrist_depth, stamp_s=w_t)
            w_deproj = rt.invoke("deproject_pixel", camera="camera:wrist", u=319.5, v=239.5, radius_px=1)
            assert w_deproj["ok"] is True and w_deproj["data"]["valid"] is True
            assert not (_FORBIDDEN_WORLD_KEYS & set(w_deproj["data"]))

            mask1 = rt.invoke("fk_reachability_mask", camera="camera:front", grid_rows=12, grid_cols=16)
            mask2 = rt.invoke("fk_reachability_mask", camera="camera:front", grid_rows=12, grid_cols=16)
            assert mask1["ok"] is True and mask1["data"] == mask2["data"]
            assert not (_FORBIDDEN_WORLD_KEYS & set(mask1["data"]))

            # Calibration file validation rejects world-frame leakage.
            bad_cal = tmp_path / "bad_cal.json"
            bad_cal.write_text(json.dumps({"schema_version": 1, "frame": "base", "world_pose": [0, 0, 0], "cameras": {}}))
            rt.settings["calibration_path"] = str(bad_cal)
            bad_res = rt.deproject_pixel("camera:front", 319.5, 360.0)
            assert bad_res["ok"] is False
            rt.settings.pop("calibration_path", None)
        finally:
            rt.close()

        # 3. Arm actuation in MuJoCoRos2Sim: partial target doesn't clobber, ctrlrange & slew clamp, reset holds qpos.
        sim.reset()
        init_ctrl = {j: float(sim.data.ctrl[aid]) for j, aid in zip(sim.arm_joint_names, sim.arm_act_ids)}
        sim.set_arm_targets(["arm_shoulder_pan", "arm_gripper"], [0.4, 9.99])  # 9.99 clamped to 1.74533
        assert sim._arm_targets["arm_gripper"] == pytest.approx(1.74533, abs=1e-4)
        sim.step_once()
        max_step = sim._arm_max_vel_rad_s * float(sim.model.opt.timestep)
        pan_aid = sim.arm_act_ids[sim.arm_joint_names.index("arm_shoulder_pan")]
        elbow_aid = sim.arm_act_ids[sim.arm_joint_names.index("arm_elbow_flex")]
        assert abs(float(sim.data.ctrl[pan_aid]) - init_ctrl["arm_shoulder_pan"]) <= max_step + 1e-9
        assert float(sim.data.ctrl[elbow_aid]) == pytest.approx(init_ctrl["arm_elbow_flex"], abs=1e-9)

        for _ in range(400):
            sim.step_once()
        grip_qadr = sim.arm_qadr[sim.arm_joint_names.index("arm_gripper")]
        assert float(sim.data.qpos[grip_qadr]) > 1.0

        sim.reset()
        assert sim._arm_targets == {}
        for j, aid, qadr in zip(sim.arm_joint_names, sim.arm_act_ids, sim.arm_qadr):
            assert float(sim.data.ctrl[aid]) == pytest.approx(float(sim.data.qpos[qadr]), abs=1e-9)
    finally:
        sim.stop()


def test_lekiwi_6axis_arm_closure_ik_rejection_and_settle():
    rt, tp = _make_runtime(
        family="mobile_manipulator",
        robot_id="mobile-manipulator-lekiwi",
        overrides={"control_rate_hz": 40.0, "arm_settle_timeout_s": 0.4},
    )
    rt.prepare()
    rt.set_armed(True)
    # Seed non-zero joints so we prove unspecified joints are NOT zero-filled!
    init_q = {
        "arm_shoulder_pan": 0.15,
        "arm_shoulder_lift": -0.20,
        "arm_elbow_flex": 0.35,
        "arm_wrist_flex": 0.10,
        "arm_wrist_roll": -0.25,
        "arm_gripper": 0.50,
    }
    _seed_arm_joints(tp, init_q)
    # Intentionally do NOT seed odom: arm settle MUST be independent of base odom!

    def _on_arm(names: tuple[str, ...], pos: tuple[float, ...]) -> None:
        tp.push_joints(names, pos, [0.0] * len(names), stamp_s=time.monotonic())

    tp.on_arm_targets = _on_arm
    try:
        # 1. Unreachable move_pose rejected BEFORE publishing any command.
        rej = rt.invoke("move_pose", x_m=3.0, y_m=0.0, z_m=0.5, duration_s=0.2)
        assert rej["ok"] is False
        assert rej["data"]["reason"] == "outside_workspace_envelope"
        assert tp.arm_targets_history == []

        # 2. Valid move_joints preserves unspecified joints (arm_gripper stays 0.50).
        mv = rt.invoke("move_joints", targets={"arm_shoulder_pan": 20.0}, duration_s=0.15)
        assert mv["ok"] is True, mv
        assert mv["data"]["stop_confirmed"] is True
        assert mv["data"]["stop_evidence"]["basis"] == "measured_joint_velocity"
        last_names, last_pos = tp.arm_targets_history[-1][1:]
        pos_dict = dict(zip(last_names, last_pos))
        assert pos_dict["arm_shoulder_pan"] == pytest.approx(math.radians(20.0), abs=1e-4)
        assert pos_dict["arm_gripper"] == pytest.approx(0.50, abs=1e-4)

        # 3. Valid move_pose & move_delta using LeKiwiArmKinematics FK target.
        kin = LeKiwiArmKinematics()
        fk_tgt = kin.fk([0.2, -0.3, 0.5, 0.2, -0.1], frame="base")[:3, 3]
        mp = rt.invoke("move_pose", x_m=float(fk_tgt[0]), y_m=float(fk_tgt[1]), z_m=float(fk_tgt[2]), duration_s=0.15)
        assert mp["ok"] is True and mp["data"]["stop_confirmed"] is True

        md = rt.invoke("move_delta", dx_m=0.0, dy_m=0.0, dz_m=0.02, duration_s=0.15)
        assert md["ok"] is True and md["data"]["stop_confirmed"] is True

        # 4. set_gripper maps [0, 100] to MJCF ctrlrange [-0.17453, 1.74533].
        sg = rt.invoke("set_gripper", percent=100.0, duration_s=0.12)
        assert sg["ok"] is True and sg["data"]["gripper_percent"] == pytest.approx(100.0, abs=1.0)
    finally:
        rt.close()


def test_provider_configure_ros2_arm_depth_and_control_schemes(tmp_path, monkeypatch):
    provider = Ros2Provider()
    saved = provider.manage(
        "configure_ros2",
        {
            "robot": "mobile-manipulator-lekiwi",
            "arm_command_topic": "/custom/arm_cmd",
            "cameras": {
                "camera:front": {
                    "image_topic": "/front_camera/image_raw",
                    "depth_topic": "/front_camera/depth/image_raw",
                    "info_topic": "/front_camera/camera_info",
                }
            },
        },
        home=tmp_path,
    )
    assert saved["ok"] is True
    assert saved["device"]["arm_command_topic"] == "/custom/arm_cmd"
    assert saved["device"]["cameras"]["camera:front"]["depth_topic"] == "/front_camera/depth/image_raw"

    monkeypatch.setenv("NERV_HOME", str(tmp_path))
    prof = RobotProfile(id="inst_manip", family="mobile_manipulator", label="LeKiwi", configuration={})
    real_b = EnvironmentBinding(
        id="inst_manip:real:",
        profile_id="inst_manip",
        mode="real",
        provider="ros2",
        world="",
        configuration={
            "robot_profile": "mobile-manipulator-lekiwi",
            "cmd_vel_topic": "/base_controller/cmd_vel",
            "odom_topic": "/base_controller/odom",
        },
    )
    rt = provider.create(prof, real_b)
    assert rt.settings["arm_command_topic"] == "/custom/arm_cmd"

    # ControlSchemes resolves provider actions with family passed properly.
    from nerv.platform.control_schemes import resolve_robot_actions
    from nerv.platform.hub import Nerv
    from nerv.platform.session import SessionStore

    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    for robot_name, expected_subset in (
        ("mobile-lekiwi", {"drive_velocity", "move_relative", "stop_base", "stream_velocity"}),
        ("mobile-manipulator-lekiwi", {"drive_velocity", "stream_velocity", "move_joints", "move_pose", "move_delta", "set_gripper"}),
        ("drone-kite1", {"takeoff", "land", "hover_hold", "fly_velocity", "fly_relative", "stream_velocity"}),
    ):
        resolved = resolve_robot_actions(hub, robot_name, "sim")
        names = {a["name"] for a in resolved["actions"]}
        assert expected_subset <= names, f"{robot_name}: missing {expected_subset - names}"


def test_stop_confirmed_never_stale_across_motion_transitions():
    rt, tp = _make_runtime(
        family="mobile_manipulator",
        robot_id="mobile-manipulator-lekiwi",
        overrides={"control_rate_hz": 40.0, "hold_still_s": 0.04, "hold_settle_s": 0.4},
    )
    rt.prepare()
    _seed_quiet_odom(tp)
    _seed_arm_joints(tp)
    rt.set_armed(True)

    sim_t = {"t": 2.0}
    tp.on_cmd_vel = lambda vx, vy, wz, vz=0.0: tp.push_odom(
        0.0, 0.0, 0.0, vx, vy, wz, stamp_s=(sim_t.__setitem__("t", sim_t["t"] + 0.015) or sim_t["t"])
    )

    try:
        # (a) PROBE_A: sequential setpoint -> deadman expiry -> second setpoint
        sp1 = rt.setpoint(execution_id="sp1", seq=1, ttl_ms=70.0, target={"vx": 0.20, "vy": 0.0, "wz": 0.0})
        assert sp1["ok"] is True
        time.sleep(0.22)
        st1 = rt.execution_status()
        assert st1["running"] is False and st1["stop_confirmed"] is True

        sp2 = rt.setpoint(execution_id="sp2", seq=2, ttl_ms=400.0, target={"vx": 0.25, "vy": 0.0, "wz": 0.0})
        assert sp2["ok"] is True
        time.sleep(0.06)
        st2 = rt.execution_status()
        rst2 = rt.status()
        assert st2["running"] is True
        assert st2["motion_phase"] == "moving"
        assert st2["stop_confirmed"] is False, st2
        assert rst2["stop_evidence"]["stop_confirmed"] is False, rst2["stop_evidence"]
        pre = rt.preempt(mode="early_stop", reason="done_sp2")
        assert pre["stop_confirmed"] is True

        # (b) stop_base -> active drive_velocity
        sb = rt.invoke("stop_base")
        assert sb["ok"] is True and sb["data"]["stop_confirmed"] is True
        drv_res: dict = {}
        th = threading.Thread(
            target=lambda: drv_res.update(
                rt.invoke("drive_velocity", vx_m_s=0.25, vy_m_s=0.0, wz_rad_s=0.0, duration_s=0.25)
            ),
            daemon=True,
        )
        th.start()
        time.sleep(0.08)
        mid_drv = rt.execution_status()
        assert mid_drv["running"] is True
        assert mid_drv["stop_confirmed"] is False, mid_drv
        assert rt.status()["stop_evidence"]["stop_confirmed"] is False
        th.join(timeout=2.0)
        assert drv_res.get("ok") is True

        # (c) stop_base -> active stream_velocity
        sb2 = rt.invoke("stop_base")
        assert sb2["ok"] is True and sb2["data"]["stop_confirmed"] is True
        sv_res: dict = {}
        th_sv = threading.Thread(
            target=lambda: sv_res.update(
                rt.invoke("stream_velocity", vx_m_s=0.22, vy_m_s=0.0, wz_rad_s=0.0, ttl_ms=350.0, duration_s=0.25)
            ),
            daemon=True,
        )
        th_sv.start()
        time.sleep(0.08)
        mid_sv = rt.execution_status()
        assert mid_sv["running"] is True
        assert mid_sv["stop_confirmed"] is False, mid_sv
        th_sv.join(timeout=2.0)
        assert sv_res.get("ok") is True

        # (d) move_joints -> post-completion confirmed -> active drive_velocity MUST be stop_confirmed=False
        arm_moving = threading.Event()
        arm_moving.set()

        def _on_arm_slow(names: tuple[str, ...], pos: tuple[float, ...]) -> None:
            vel = 1.5 if arm_moving.is_set() else 0.0
            tp.push_joints(names, pos, [vel] * len(names), stamp_s=time.monotonic())

        tp.on_arm_targets = _on_arm_slow
        # Run move_joints with settled feedback after trajectory
        arm_moving.clear()
        mj = rt.invoke("move_joints", targets={"arm_shoulder_pan": 15.0}, duration_s=0.12)
        assert mj["ok"] is True
        assert rt.status()["stop_evidence"]["stop_confirmed"] is True
        assert rt.status()["stop_evidence"]["basis"] == "measured_joint_velocity"

        drv2_res: dict = {}
        th_drv2 = threading.Thread(
            target=lambda: drv2_res.update(
                rt.invoke("drive_velocity", vx_m_s=0.20, vy_m_s=0.0, wz_rad_s=0.0, duration_s=0.25)
            ),
            daemon=True,
        )
        th_drv2.start()
        time.sleep(0.08)
        mid_drv2 = rt.execution_status()
        assert mid_drv2["running"] is True
        assert mid_drv2["stop_confirmed"] is False, mid_drv2
        assert rt.status()["stop_evidence"]["stop_confirmed"] is False
        th_drv2.join(timeout=2.0)
        assert drv2_res.get("ok") is True

        # (e) stop_base -> active move_joints MUST report stop_confirmed=False mid-motion
        sb3 = rt.invoke("stop_base")
        assert sb3["ok"] is True and sb3["data"]["stop_confirmed"] is True
        arm_moving.set()
        mj2_res: dict = {}
        th_mj = threading.Thread(
            target=lambda: mj2_res.update(
                rt.invoke("move_joints", targets={"arm_shoulder_pan": 30.0}, duration_s=0.25)
            ),
            daemon=True,
        )
        th_mj.start()
        time.sleep(0.08)
        mid_mj = rt.execution_status()
        assert mid_mj["running"] is True
        assert mid_mj["motion_phase"] == "moving"
        assert mid_mj["stop_confirmed"] is False, mid_mj
        assert rt.status()["stop_evidence"]["stop_confirmed"] is False
        arm_moving.clear()
        # Push settled zero-velocity joint state so settle succeeds
        last_t = tp.arm_targets_history[-1]
        tp.push_joints(last_t[1], last_t[2], [0.0] * len(last_t[1]), stamp_s=time.monotonic())
        th_mj.join(timeout=2.0)
        assert mj2_res.get("ok") is True
        assert rt.execution_status()["stop_confirmed"] is True
    finally:
        rt.close()


def test_body_node_preempt_on_stream_velocity_retarget_and_move_joints():
    rt, tp = _make_runtime(
        family="mobile_manipulator",
        robot_id="mobile-manipulator-lekiwi",
        overrides={
            "control_rate_hz": 40.0,
            "hold_still_s": 0.04,
            "hold_settle_s": 0.5,
            "arm_settle_timeout_s": 0.4,
            "max_observation_age_s": 5.0,
            "supervision_timeout_s": 5.0,
        },
    )
    rt.prepare()
    tp.push_camera("camera:front", np.zeros((8, 8, 3), dtype=np.uint8), stamp_s=1.0)
    _seed_quiet_odom(tp)
    _seed_arm_joints(tp)

    sim_t = {"t": 2.0}
    tp.on_cmd_vel = lambda vx, vy, wz, vz=0.0: tp.push_odom(
        0.0, 0.0, 0.0, vx, vy, wz, stamp_s=(sim_t.__setitem__("t", sim_t["t"] + 0.015) or sim_t["t"])
    )
    tp.on_arm_targets = lambda names, pos: tp.push_joints(names, pos, [0.0] * len(names), stamp_s=time.monotonic())

    node = BodyNode(rt, guidance="test", stop=StopFlag(), armed=False, require_control=True)
    app = build_app(node, [])
    try:
        with TestClient(app) as client:
            assert client.post("/config", json={"key": "armed", "value": "true"}).json()["ok"] is True
            claim = client.post(
                "/control/claim",
                json={
                    "token": "tok-preempt-2",
                    "owner": "agent-1",
                    "generation": 1,
                    "allowed_actions": ["stream_velocity", "move_joints"],
                    "max_runtime_s": 30.0,
                    "action_budget": 10,
                },
            )
            assert claim.status_code == 200 and claim.json()["ok"] is True

            # 1. BodyNode.preempt(mode="retarget") on active stream_velocity
            sv_out: dict = {}
            th_sv = threading.Thread(
                target=lambda: sv_out.update(
                    node.invoke(
                        "stream_velocity",
                        _nerv_control="tok-preempt-2",
                        vx_m_s=0.2,
                        ttl_ms=500.0,
                        duration_s=1.0,
                    )
                ),
                daemon=True,
            )
            th_sv.start()
            time.sleep(0.08)
            mid = client.post("/executions/status").json()
            assert mid["running"] is True and mid["stop_confirmed"] is False

            pre_ret = client.post(
                "/executions/preempt",
                json={"token": "tok-preempt-2", "generation": 1, "mode": "retarget", "reason": "goal_shift"},
            ).json()
            assert pre_ret["ok"] is True
            assert pre_ret["held"] is False
            assert pre_ret["stop_confirmed"] is True
            th_sv.join(timeout=2.0)
            assert client.post("/executions/status").json()["running"] is False

            # 2. BodyNode.preempt(mode="early_stop") on active move_joints
            mj_out: dict = {}
            th_mj = threading.Thread(
                target=lambda: mj_out.update(
                    node.invoke(
                        "move_joints",
                        _nerv_control="tok-preempt-2",
                        targets={"arm_shoulder_pan": 45.0},
                        duration_s=0.8,
                    )
                ),
                daemon=True,
            )
            th_mj.start()
            time.sleep(0.08)
            mid_arm = client.post("/executions/status").json()
            assert mid_arm["running"] is True and mid_arm["stop_confirmed"] is False

            pre_arm = client.post(
                "/executions/preempt",
                json={"token": "tok-preempt-2", "generation": 1, "mode": "early_stop", "reason": "arm_stop"},
            ).json()
            assert pre_arm["ok"] is True
            assert pre_arm["held"] is False
            assert pre_arm["stop_confirmed"] is True
            th_mj.join(timeout=2.0)
            assert client.post("/executions/status").json()["running"] is False
    finally:
        rt.close()


def test_arm_stop_evidence_honest_position_window_and_fail_closed_velocities():
    rt, tp = _make_runtime(
        family="mobile_manipulator",
        robot_id="mobile-manipulator-lekiwi",
        overrides={"hold_still_s": 0.05, "hold_max_sample_gap_s": 0.50, "arm_stop_vel_tol_rad_s": 0.10},
    )
    rt.prepare()
    try:
        # 1. PROBE_B: single sample with empty velocities MUST NOT confirm or claim measured_joint_velocity.
        pos0 = [0.0] * len(ARM_JOINTS)
        tp.push_joints(list(ARM_JOINTS), pos0, [], stamp_s=1.0)
        ev_b = rt._measure_arm_stop_evidence(None, "preempted")
        assert ev_b["stop_confirmed"] is False
        assert ev_b["stop_state"] == "stop_unconfirmed"
        assert ev_b["basis"] == "measured_joint_position_window"
        # Duplicate timestamp (dt == 0.0) MUST stay unconfirmed.
        ev_b2 = rt._measure_arm_stop_evidence(None, "preempted")
        assert ev_b2["stop_confirmed"] is False
        assert ev_b2["basis"] == "measured_joint_position_window"

        # 2. Genuine multi-sample stationary position window confirms after >= hold_still_s.
        tp.push_joints(list(ARM_JOINTS), pos0, [], stamp_s=1.06)
        ev_win = rt._measure_arm_stop_evidence(None, "settled")
        assert ev_win["stop_confirmed"] is True
        assert ev_win["stop_state"] == "stopped"
        assert ev_win["basis"] == "measured_joint_position_window"
        assert ev_win["stable_seconds"] >= 0.05

        # Large motion invalidates QuietArmWindow.
        pos_moved = [0.5, *pos0[1:]]
        tp.push_joints(list(ARM_JOINTS), pos_moved, [], stamp_s=1.08)
        ev_moved = rt._measure_arm_stop_evidence(None, "settled")
        assert ev_moved["stop_confirmed"] is False

        # Re-confirm, then invalidate via _arm_stop_window.mark_motion_dispatched() (as _write_arm_targets does).
        tp.push_joints(list(ARM_JOINTS), pos_moved, [], stamp_s=1.10)
        assert rt._measure_arm_stop_evidence(None, "settled")["stop_confirmed"] is False
        tp.push_joints(list(ARM_JOINTS), pos_moved, [], stamp_s=1.15)
        assert rt._measure_arm_stop_evidence(None, "settled")["stop_confirmed"] is True
        rt._arm_stop_window.mark_motion_dispatched()
        tp.push_joints(list(ARM_JOINTS), pos_moved, [], stamp_s=1.25)
        assert rt._measure_arm_stop_evidence(None, "settled")["stop_confirmed"] is False

        # 3. Partial / NaN / mismatched velocities fail closed under measured_joint_velocity.
        nan_vels = [0.0, float("nan"), *([0.0] * (len(ARM_JOINTS) - 2))]
        tp.push_joints(list(ARM_JOINTS), pos0, nan_vels, stamp_s=2.0)
        ev_nan = rt._measure_arm_stop_evidence(None, "settled")
        assert ev_nan["stop_confirmed"] is False
        assert ev_nan["basis"] == "measured_joint_velocity"

        tp.push_joints(list(ARM_JOINTS), pos0, [0.0, 0.0], stamp_s=2.1)
        ev_mismatch = rt._measure_arm_stop_evidence(None, "settled")
        assert ev_mismatch["stop_confirmed"] is False
        assert ev_mismatch["basis"] == "measured_joint_velocity"

        tp.push_joints(list(ARM_JOINTS[:-1]), pos0[:-1], [0.0] * (len(ARM_JOINTS) - 1), stamp_s=2.2)
        ev_missing = rt._measure_arm_stop_evidence(None, "settled")
        assert ev_missing["stop_confirmed"] is False
        assert ev_missing["basis"] == "measured_joint_velocity"

        # 4. Direct QuietArmWindow validation & gap reset check.
        win = QuietArmWindow(ARM_JOINTS, vel_limit_rad_s=0.10, duration_s=0.10, max_age_s=1.0, max_sample_gap_s=0.25)
        pos_map = {jn: 0.0 for jn in ARM_JOINTS}
        assert win.update(1.0, pos_map, wall_mono=10.0)["stop_confirmed"] is False
        assert win.update(1.15, pos_map, wall_mono=10.15)["stop_confirmed"] is True
        # Gap > max_sample_gap_s resets confirmation.
        assert win.update(1.50, pos_map, wall_mono=10.50)["stop_confirmed"] is False
    finally:
        rt.close()


def test_arm_invoke_missing_or_stale_joint_states_returns_structured_error():
    rt, tp = _make_runtime(
        family="mobile_manipulator",
        robot_id="mobile-manipulator-lekiwi",
        overrides={"max_sensor_age_s": 0.1, "hold_still_s": 0.05},
    )
    rt.prepare()
    _seed_quiet_odom(tp)
    rt.set_armed(True)

    try:
        # 1. Missing /joint_states -> structured ok=False without raising RuntimeError; no commands published.
        for action, kwargs in (
            ("move_joints", {"targets": {"arm_shoulder_pan": 10.0}}),
            ("set_gripper", {"percent": 50.0}),
            ("move_pose", {"x_m": 0.25, "y_m": 0.0, "z_m": 0.25}),
            ("move_delta", {"dx_m": 0.0, "dy_m": 0.0, "dz_m": 0.02}),
        ):
            res = rt.invoke(action, **kwargs)
            assert res["ok"] is False
            assert res["data"]["ok"] is False
            assert res["data"]["reason"] == "joint_states_unavailable"
            if action in ("move_pose", "move_delta"):
                assert res["data"]["frame"] == "base"
        assert tp.arm_targets_history == []

        # 2. Active setpoint MUST survive pre-flight joint_states_unavailable rejection.
        sp = rt.setpoint(execution_id="sp-keep", seq=1, ttl_ms=400.0, target={"vx": 0.15, "vy": 0.0, "wz": 0.0})
        assert sp["ok"] is True
        rej = rt.invoke("move_joints", targets={"arm_shoulder_pan": 10.0})
        assert rej["ok"] is False and rej["data"]["reason"] == "joint_states_unavailable"
        assert rt.execution_status()["setpoint_active"] is True
        rt.preempt(mode="early_stop", reason="cleanup")

        # 3. Stale /joint_states -> structured ok=False without raising RuntimeError.
        tp.push_joints(list(ARM_JOINTS), [0.0] * len(ARM_JOINTS), [0.0] * len(ARM_JOINTS), stamp_s=1.0, wall_mono=time.monotonic() - 1.0)
        res_stale = rt.invoke("move_pose", x_m=0.25, y_m=0.0, z_m=0.25)
        assert res_stale["ok"] is False
        assert res_stale["data"]["reason"] == "joint_states_unavailable"
        assert res_stale["data"]["frame"] == "base"
        assert tp.arm_targets_history == []
    finally:
        rt.close()


def test_setpoint_interrupts_confirm_stop_and_never_strands_servo():
    # PROBE_C2: new setpoint during >0.5s _confirm_stop() must abort settle immediately,
    # launch a live servo thread, and fail closed if a previous thread cannot exit in time.
    rt, tp = _make_runtime(
        overrides={
            "control_rate_hz": 40.0,
            "hold_still_s": 0.06,
            "hold_settle_s": 1.5,
            "hold_burst_count": 2,
            "hold_burst_interval_s": 0.005,
        }
    )
    rt.prepare()
    _seed_quiet_odom(tp)
    rt.set_armed(True)

    sim_t = {"t": 2.0}
    coasting = threading.Event()
    coasting.set()
    hold_publish = threading.Event()
    hold_publish_entered = threading.Event()
    release_publish = threading.Event()

    def _on_cmd(vx: float, vy: float, wz: float, vz: float = 0.0) -> None:
        if hold_publish.is_set() and not rt._sp_active:
            hold_publish_entered.set()
            release_publish.wait(timeout=1.5)
        sim_t["t"] += 0.015
        odom_vx = 0.15 if coasting.is_set() else vx
        tp.push_odom(0.0, 0.0, 0.0, odom_vx, vy, wz, stamp_s=sim_t["t"])

    tp.on_cmd_vel = _on_cmd
    try:
        # 1. Normal path: sp1 deadman expires -> enters _confirm_stop (coasting) -> sp2 aborts settle fast.
        sp1 = rt.setpoint(execution_id="sp-c2", seq=1, ttl_ms=60.0, target={"vx": 0.20, "vy": 0.0, "wz": 0.0})
        assert sp1["ok"] is True

        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if not rt._sp_active and rt._motion_phase == "decelerating" and rt._sp_thread is not None and rt._sp_thread.is_alive():
                break
            time.sleep(0.005)
        assert not rt._sp_active and rt._sp_thread is not None and rt._sp_thread.is_alive()
        time.sleep(0.03)  # Ensure old_th has entered _confirm_stop().

        coasting.clear()
        tp.cmd_vel_history.clear()
        t0 = time.monotonic()
        sp2 = rt.setpoint(execution_id="sp-c2", seq=2, ttl_ms=220.0, target={"vx": 0.25, "vy": 0.0, "wz": 0.0})
        assert sp2["ok"] is True
        assert time.monotonic() - t0 < 0.40

        time.sleep(0.08)
        assert rt._sp_active is True
        assert rt._sp_thread is not None and rt._sp_thread.is_alive() is True
        st_mid = rt.execution_status()
        assert st_mid["running"] is True and st_mid["setpoint_active"] is True
        assert any(c[1] > 0.05 for c in tp.cmd_vel_history), tp.cmd_vel_history

        time.sleep(0.35)
        st_end = rt.execution_status()
        assert st_end["running"] is False
        assert st_end["setpoint_active"] is False
        assert st_end["stop_confirmed"] is True
        assert rt._sp_thread is None or not rt._sp_thread.is_alive()

        # 2. Fail-closed path: if old_th stays alive past join(timeout=0.5), setpoint() MUST reject without stranding.
        coasting.set()
        hold_publish.set()
        sp3 = rt.setpoint(execution_id="sp-c2-blk", seq=1, ttl_ms=50.0, target={"vx": 0.20, "vy": 0.0, "wz": 0.0})
        assert sp3["ok"] is True
        assert hold_publish_entered.wait(timeout=1.0)
        res_blk = rt.setpoint(execution_id="sp-c2-blk", seq=2, ttl_ms=200.0, target={"vx": 0.25, "vy": 0.0, "wz": 0.0})
        assert res_blk["ok"] is False
        assert rt._sp_active is False
        assert rt.execution_status()["setpoint_active"] is False
        hold_publish.clear()
        release_publish.set()
        coasting.clear()
        if rt._sp_thread is not None:
            rt._sp_thread.join(timeout=1.5)
    finally:
        hold_publish.clear()
        release_publish.set()
        rt.close()


def test_setpoint_rejected_while_stream_velocity_decelerating():
    # PROBE_F: setpoint() during stream_velocity's deceleration/settle phase must fail closed
    # instead of stranding _sp_active=True after _stream_op finishes.
    rt, tp = _make_runtime(
        overrides={
            "control_rate_hz": 40.0,
            "hold_still_s": 0.05,
            "hold_settle_s": 0.6,
            "hold_burst_count": 2,
            "hold_burst_interval_s": 0.005,
        }
    )
    rt.prepare()
    _seed_quiet_odom(tp)
    rt.set_armed(True)

    sim_t = {"t": 2.0}
    coasting = threading.Event()
    tp.on_cmd_vel = lambda vx, vy, wz, vz=0.0: tp.push_odom(
        0.0,
        0.0,
        0.0,
        0.15 if coasting.is_set() else vx,
        vy,
        wz,
        stamp_s=(sim_t.__setitem__("t", sim_t["t"] + 0.015) or sim_t["t"]),
    )

    decel_entered = threading.Event()
    sv_out: dict = {}

    def _progress(pct: float, msg: str) -> None:
        if msg == "decelerating":
            decel_entered.set()

    try:
        # 1. Mid-stream setpoint update while active & moving still succeeds.
        th_sv = threading.Thread(
            target=lambda: sv_out.update(
                rt.invoke(
                    "stream_velocity",
                    vx_m_s=0.20,
                    vy_m_s=0.0,
                    wz_rad_s=0.0,
                    ttl_ms=400.0,
                    duration_s=0.14,
                    _progress=_progress,
                )
            ),
            daemon=True,
        )
        coasting.set()
        th_sv.start()
        time.sleep(0.05)
        ok_mid = rt.setpoint(execution_id="sp-stream-mid", seq=1, ttl_ms=300.0, target={"vx": 0.22, "vy": 0.0, "wz": 0.0})
        assert ok_mid["ok"] is True

        # 2. Once stream_velocity enters decelerating/_confirm_stop, setpoint() MUST be rejected.
        assert decel_entered.wait(timeout=1.5)
        res_late = rt.setpoint(execution_id="sp-late", seq=1, ttl_ms=100.0, target={"vx": 0.25, "vy": 0.0, "wz": 0.0})
        assert res_late["ok"] is False

        coasting.clear()
        th_sv.join(timeout=2.0)
        assert sv_out.get("ok") is True and sv_out["data"]["stop_confirmed"] is True

        time.sleep(0.15)
        st_end = rt.execution_status()
        assert st_end["running"] is False
        assert st_end["setpoint_active"] is False
        assert rt._sp_active is False
    finally:
        rt.close()


def test_arm_primitives_do_not_cancel_active_stream_velocity():
    # Challenger Finding B: arm/base primitives rejected while stream_velocity is running must raise
    # RuntimeError without calling _stop_setpoint_thread() and cancelling stream_velocity.
    rt, tp = _make_runtime(
        family="mobile_manipulator",
        robot_id="mobile-manipulator-lekiwi",
        overrides={"control_rate_hz": 40.0, "hold_still_s": 0.05, "hold_settle_s": 0.4},
    )
    rt.prepare()
    _seed_quiet_odom(tp)
    _seed_arm_joints(tp)
    rt.set_armed(True)

    sim_t = {"t": 2.0}
    tp.on_cmd_vel = lambda vx, vy, wz, vz=0.0: tp.push_odom(
        0.0, 0.0, 0.0, vx, vy, wz, stamp_s=(sim_t.__setitem__("t", sim_t["t"] + 0.015) or sim_t["t"])
    )
    fk_tgt = LeKiwiArmKinematics().fk([0.1, -0.2, 0.3, 0.1, 0.0], frame="base")[:3, 3]

    sv_out: dict = {}
    th_sv = threading.Thread(
        target=lambda: sv_out.update(
            rt.invoke("stream_velocity", vx_m_s=0.20, vy_m_s=0.0, wz_rad_s=0.0, ttl_ms=800.0, duration_s=0.35)
        ),
        daemon=True,
    )
    try:
        th_sv.start()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            st = rt.execution_status()
            if st["running"] and st.get("name") == "stream_velocity" and st["setpoint_active"]:
                break
            time.sleep(0.01)
        assert rt.execution_status()["setpoint_active"] is True

        for action, kwargs in (
            ("move_joints", {"targets": {"arm_shoulder_pan": 10.0}}),
            ("set_gripper", {"percent": 50.0}),
            ("move_pose", {"x_m": float(fk_tgt[0]), "y_m": float(fk_tgt[1]), "z_m": float(fk_tgt[2])}),
            ("move_delta", {"dx_m": 0.0, "dy_m": 0.0, "dz_m": 0.01}),
            ("stream_velocity", {"vx_m_s": 0.10, "vy_m_s": 0.0, "wz_rad_s": 0.0, "ttl_ms": 200.0, "duration_s": 0.1}),
            ("drive_velocity", {"vx_m_s": 0.10, "vy_m_s": 0.0, "wz_rad_s": 0.0, "duration_s": 0.1}),
        ):
            with pytest.raises(RuntimeError, match="another execution is still running"):
                rt.invoke(action, **kwargs)

        mid = rt.execution_status()
        assert mid["running"] is True
        assert mid["setpoint_active"] is True
        assert tp.arm_targets_history == []

        th_sv.join(timeout=2.0)
        assert sv_out.get("ok") is True
        assert sv_out["data"]["reason"] == "duration_complete"
        assert sv_out["data"]["stop_confirmed"] is True

        # Standalone setpoint is still cleanly stopped when drive_velocity starts with no active execution.
        sp_solo = rt.setpoint(execution_id="sp-solo", seq=1, ttl_ms=500.0, target={"vx": 0.15, "vy": 0.0, "wz": 0.0})
        assert sp_solo["ok"] is True
        time.sleep(0.05)
        drv = rt.invoke("drive_velocity", vx_m_s=0.10, vy_m_s=0.0, wz_rad_s=0.0, duration_s=0.10)
        assert drv["ok"] is True and drv["data"]["stop_confirmed"] is True
        assert rt._sp_thread is None or not rt._sp_thread.is_alive()
    finally:
        rt.close()


def test_body_node_preempt_retarget_with_concurrent_25hz_setpoint_stream():
    # Challenger r3 Scenario 1 & PROBE_G2: BodyNode.preempt(mode="retarget") under a concurrent
    # 25 Hz BodyNode.setpoint() stream must reject mid-preempt setpoints without false hold escalation
    # or motion-state clobbering, and allow retargeting setpoints after preempt() returns.
    rt, tp = _make_runtime(
        overrides={
            "control_rate_hz": 40.0,
            "hold_still_s": 0.06,
            "hold_settle_s": 0.5,
            "hold_burst_count": 2,
            "hold_burst_interval_s": 0.005,
        }
    )
    rt.prepare()
    _seed_quiet_odom(tp)
    node = BodyNode(rt, guidance="test", stop=StopFlag(), armed=False, require_control=False)
    rt.set_armed(True)
    node.armed = True

    sim_t = {"t": 2.0}
    coasting = threading.Event()
    zero_cmd_seen = threading.Event()

    def _on_cmd(vx: float, vy: float, wz: float, vz: float = 0.0) -> None:
        sim_t["t"] += 0.015
        if coasting.is_set() and abs(vx) < 1e-6 and abs(vy) < 1e-6 and abs(wz) < 1e-6:
            zero_cmd_seen.set()
        odom_vx = 0.20 if coasting.is_set() else vx
        tp.push_odom(0.0, 0.0, 0.0, odom_vx, vy, wz, stamp_s=sim_t["t"])

    tp.on_cmd_vel = _on_cmd

    stop_bg = threading.Event()
    seq = {"v": 1}
    mid_rejections = {"count": 0}

    def _tracker_25hz() -> None:
        while not stop_bg.is_set():
            code, res = node.setpoint(
                execution_id="trk",
                seq=seq["v"],
                ttl_ms=200.0,
                target={"vx": 0.20, "vy": 0.0, "wz": 0.0},
            )
            if code == 409 and "stopping/preempting" in str(res.get("message", "")):
                mid_rejections["count"] += 1
            seq["v"] += 1
            time.sleep(0.04)

    th_trk = threading.Thread(target=_tracker_25hz, daemon=True)
    try:
        th_trk.start()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if rt.execution_status()["setpoint_active"]:
                break
            time.sleep(0.01)
        assert rt.execution_status()["setpoint_active"] is True

        p_code, p_res = node.preempt(mode="retarget", reason="new_subgoal")
        stop_bg.set()
        th_trk.join(timeout=1.0)

        assert p_code == 200
        assert p_res["ok"] is True
        assert p_res["escalated_to_hold"] is False
        assert p_res["held"] is False
        assert p_res["stop_confirmed"] is True
        assert node.armed is True
        assert rt.held is False
        assert mid_rejections["count"] >= 1

        # Retargeting setpoint after preempt() returns must succeed cleanly.
        # Use a long ttl_ms here because PROBE_G2 below calls rt.preempt() directly
        # (bypassing BodyNode.preempt()) so BodyNode's deadman timer remains armed.
        c2, r2 = node.setpoint(
            execution_id="trk-retarget",
            seq=1,
            ttl_ms=2000.0,
            target={"vx": 0.15, "vy": 0.0, "wz": 0.0},
        )
        assert c2 == 200 and r2["ok"] is True
        assert rt.execution_status()["setpoint_active"] is True

        # Deterministic PROBE_G2: setpoint() during _confirm_stop() must fail closed and never
        # have active motion state overwritten by preempt() returning.
        coasting.set()
        zero_cmd_seen.clear()
        preempt_out: dict = {}
        th_p = threading.Thread(
            target=lambda: preempt_out.update(rt.preempt(mode="retarget", reason="new_subgoal")),
            daemon=True,
        )
        th_p.start()
        assert zero_cmd_seen.wait(timeout=1.0)
        sp_mid = rt.setpoint(execution_id="trk-retarget", seq=2, ttl_ms=300.0, target={"vx": 0.25, "vy": 0.0, "wz": 0.0})
        assert sp_mid["ok"] is False
        assert "stopping/preempting" in sp_mid["message"]

        coasting.clear()
        th_p.join(timeout=2.0)
        assert preempt_out.get("ok") is True
        assert preempt_out.get("stop_confirmed") is True
        st_after = rt.execution_status()
        assert st_after["setpoint_active"] is False
        assert st_after["motion_phase"] == "settled"
        assert rt._last_cmd_twist == (0.0, 0.0, 0.0, 0.0)
        assert rt._stopping_or_preempting == 0

        sp_post = rt.setpoint(execution_id="trk-retarget", seq=3, ttl_ms=200.0, target={"vx": 0.15, "vy": 0.0, "wz": 0.0})
        assert sp_post["ok"] is True
        rt.preempt(mode="early_stop", reason="cleanup")
    finally:
        stop_bg.set()
        th_trk.join(timeout=1.0)
        node.close_timers()
        rt.close()


def test_cancel_current_and_execution_reject_concurrent_setpoint_mid_settle():
    # Challenger r3 Scenario 2 (CANCEL_NATURAL): concurrent setpoint() and queued invoke()
    # while cancel_current() is settling in _confirm_stop() must fail closed.
    rt, tp = _make_runtime(
        overrides={
            "control_rate_hz": 40.0,
            "hold_still_s": 0.06,
            "hold_settle_s": 0.6,
            "hold_burst_count": 2,
            "hold_burst_interval_s": 0.005,
        }
    )
    rt.prepare()
    _seed_quiet_odom(tp)
    rt.set_armed(True)

    sim_t = {"t": 2.0}
    coasting = threading.Event()
    zero_cmd_seen = threading.Event()

    def _on_cmd(vx: float, vy: float, wz: float, vz: float = 0.0) -> None:
        sim_t["t"] += 0.015
        if coasting.is_set() and abs(vx) < 1e-6 and abs(vy) < 1e-6 and abs(wz) < 1e-6:
            zero_cmd_seen.set()
        odom_vx = 0.20 if coasting.is_set() else vx
        tp.push_odom(0.0, 0.0, 0.0, odom_vx, vy, wz, stamp_s=sim_t["t"])

    tp.on_cmd_vel = _on_cmd

    try:
        sp1 = rt.setpoint(execution_id="cn", seq=1, ttl_ms=400.0, target={"vx": 0.20, "vy": 0.0, "wz": 0.0})
        assert sp1["ok"] is True
        time.sleep(0.05)

        coasting.set()
        zero_cmd_seen.clear()
        cancel_out: dict = {}
        th_c = threading.Thread(target=lambda: cancel_out.update(rt.cancel_current("cancel")), daemon=True)
        th_c.start()
        assert zero_cmd_seen.wait(timeout=1.0)

        sp_mid = rt.setpoint(execution_id="cn", seq=2, ttl_ms=300.0, target={"vx": 0.25, "vy": 0.0, "wz": 0.0})
        assert sp_mid["ok"] is False
        assert "stopping/preempting" in sp_mid["message"]
        with pytest.raises(RuntimeError, match="stopping/preempting"):
            rt.invoke("drive_velocity", vx_m_s=0.10, vy_m_s=0.0, wz_rad_s=0.0, duration_s=0.10)

        coasting.clear()
        th_c.join(timeout=2.0)

        assert cancel_out.get("ok") is True
        assert cancel_out.get("stop_confirmed") is True
        assert rt._sp_active is False
        assert rt._last_cmd_twist == (0.0, 0.0, 0.0, 0.0)
        assert rt._stopping_or_preempting == 0
        st_end = rt.execution_status()
        assert st_end["setpoint_active"] is False
        assert st_end["motion_phase"] == "idle"

        # Subsequent setpoint after cancel_current() completes succeeds cleanly.
        sp_post = rt.setpoint(execution_id="cn-next", seq=1, ttl_ms=200.0, target={"vx": 0.12, "vy": 0.0, "wz": 0.0})
        assert sp_post["ok"] is True
        rt.preempt(mode="early_stop", reason="cleanup")
    finally:
        coasting.clear()
        rt.close()


def test_standalone_setpoint_deadman_cannot_clobber_preempt_settled_phase():
    # Regression for _standalone_setpoint_loop vs preempt() _motion_phase race:
    # if deadman_ttl_expired enters _confirm_stop() and finishes after preempt()
    # has already completed and cleared _sp_stop, it must NOT overwrite "settled" with "idle".
    rt, tp = _make_runtime(
        overrides={
            "control_rate_hz": 40.0,
            "hold_still_s": 0.05,
            "hold_settle_s": 0.2,
            "hold_burst_count": 2,
            "hold_burst_interval_s": 0.005,
        }
    )
    rt.prepare()
    _seed_quiet_odom(tp)
    rt.set_armed(True)

    sim_t = {"t": 2.0}

    def _on_cmd(vx: float, vy: float, wz: float, vz: float = 0.0) -> None:
        sim_t["t"] += 0.015
        tp.push_odom(0.0, 0.0, 0.0, vx, vy, wz, stamp_s=sim_t["t"])

    tp.on_cmd_vel = _on_cmd

    orig_confirm = rt._confirm_stop
    sp_confirm_entered = threading.Event()
    allow_sp_confirm_return = threading.Event()
    first_call = {"done": False}
    call_lock = threading.Lock()

    def _wrapped_confirm_stop(*args, **kwargs):
        with call_lock:
            is_first = not first_call["done"]
            if is_first:
                first_call["done"] = True
        if is_first:
            sp_confirm_entered.set()
            assert allow_sp_confirm_return.wait(timeout=3.0)
            return {
                "stop_confirmed": False,
                "stop_state": "stop_unconfirmed",
                "observed_stamp_s": sim_t["t"],
            }
        return orig_confirm(*args, **kwargs)

    rt._confirm_stop = _wrapped_confirm_stop  # type: ignore[method-assign]
    try:
        sp1 = rt.setpoint(execution_id="race-1", seq=1, ttl_ms=30.0, target={"vx": 0.20, "vy": 0.0, "wz": 0.0})
        assert sp1["ok"] is True
        assert sp_confirm_entered.wait(timeout=1.5)
        sp_thread = rt._sp_thread
        assert sp_thread is not None

        # Preempt runs while standalone thread is stuck inside _confirm_stop;
        # sp_thread.join(0.5) times out and preempt() clears _sp_stop and sets "settled".
        preempt_res = rt.preempt(mode="retarget", reason="new_subgoal")
        assert preempt_res["ok"] is True
        assert preempt_res["stop_confirmed"] is True
        assert rt.execution_status()["motion_phase"] == "settled"

        # Now let the stale standalone thread finish _confirm_stop with stop_confirmed=False.
        allow_sp_confirm_return.set()
        sp_thread.join(timeout=1.5)
        assert not sp_thread.is_alive()

        st_after = rt.execution_status()
        assert st_after["motion_phase"] == "settled"
        assert st_after["setpoint_active"] is False
    finally:
        allow_sp_confirm_return.set()
        rt.close()


def test_write_velocity_pre_lock_stall_emits_zero_stale_commands_after_preempt():
    # Challenger R3 Finding 2: if _run_setpoint_loop stalls >0.5s after reading target_twist
    # and before _write_velocity acquires _cmd_lock, _write_velocity must drop the stale
    # non-zero command inside _cmd_lock once preempt() has incremented _sp_epoch.
    rt, tp = _make_runtime(
        overrides={
            "control_rate_hz": 40.0,
            "hold_still_s": 0.05,
            "hold_settle_s": 0.25,
            "hold_burst_count": 2,
            "hold_burst_interval_s": 0.005,
        }
    )
    rt.prepare()
    _seed_quiet_odom(tp)
    rt.set_armed(True)

    sim_t = {"t": 2.0}
    preempt_done = threading.Event()
    nonzero_after_preempt: list[tuple[float, float, float, float]] = []

    def _on_cmd(vx: float, vy: float, wz: float, vz: float = 0.0) -> None:
        sim_t["t"] += 0.015
        if preempt_done.is_set() and (abs(vx) > 1e-9 or abs(vy) > 1e-9 or abs(vz) > 1e-9 or abs(wz) > 1e-9):
            nonzero_after_preempt.append((vx, vy, vz, wz))
        tp.push_odom(0.0, 0.0, 0.0, vx, vy, wz, stamp_s=sim_t["t"])

    tp.on_cmd_vel = _on_cmd

    orig_slew = rt._slew_twist
    stall_entered = threading.Event()
    allow_stall_exit = threading.Event()
    first_slew = {"done": False}
    call_lock = threading.Lock()

    def _stalling_slew(*args, **kwargs):
        with call_lock:
            is_first = not first_slew["done"]
            if is_first:
                first_slew["done"] = True
        out = orig_slew(*args, **kwargs)
        if is_first:
            stall_entered.set()
            assert allow_stall_exit.wait(timeout=3.0)
        return out

    rt._slew_twist = _stalling_slew  # type: ignore[method-assign]
    try:
        sp = rt.setpoint(execution_id="stall-1", seq=1, ttl_ms=2000.0, target={"vx": 0.20, "vy": 0.0, "wz": 0.0})
        assert sp["ok"] is True
        assert stall_entered.wait(timeout=1.5)
        sp_thread = rt._sp_thread
        assert sp_thread is not None

        # Preempt times out joining the >0.5s stalled thread, confirms zero velocity stop, and returns.
        pre = rt.preempt(mode="retarget", reason="stall_test")
        assert pre["ok"] is True
        assert pre["stop_confirmed"] is True
        assert rt.execution_status()["motion_phase"] == "settled"
        preempt_done.set()

        allow_stall_exit.set()
        sp_thread.join(timeout=1.5)
        assert not sp_thread.is_alive()

        assert nonzero_after_preempt == []
        assert rt._last_cmd_twist == (0.0, 0.0, 0.0, 0.0)
        assert rt.execution_status()["motion_phase"] == "settled"
    finally:
        allow_stall_exit.set()
        rt.close()


def test_concurrent_setpoint_preempt_stream_velocity_cancel_no_deadlock():
    """Unmocked >= 1.6s concurrent setpoint + preempt + stream_velocity + cancel + status stress."""
    rt, tp = _make_runtime(
        family="mobile_manipulator",
        robot_id="mobile-manipulator-lekiwi",
        overrides={
            "control_rate_hz": 40.0,
            "hold_still_s": 0.03,
            "hold_settle_s": 0.15,
            "hold_burst_count": 2,
            "hold_burst_interval_s": 0.004,
            "supervision_timeout_s": 10.0,
            "max_observation_age_s": 10.0,
        },
    )
    rt.prepare()
    _seed_quiet_odom(tp)
    _seed_arm_joints(tp)
    rt.set_armed(True)

    sim_t_lock = threading.Lock()
    sim_t = {"t": 2.0}

    def _on_cmd(vx: float, vy: float, wz: float, vz: float = 0.0) -> None:
        with sim_t_lock:
            sim_t["t"] += 0.012
            t_val = sim_t["t"]
        tp.push_odom(0.0, 0.0, 0.0, vx, vy, wz, stamp_s=t_val)

    tp.on_cmd_vel = _on_cmd

    node = BodyNode(rt, guidance="test", stop=StopFlag(), armed=True, require_control=False)
    try:
        # Phase 1: >= 1.6s direct Ros2Runtime high-contention concurrency
        stop_phase1 = threading.Event()
        errors_p1: list[tuple[str, BaseException]] = []
        now0 = time.monotonic()
        last_progress = {
            "setpoint": now0,
            "preempt": now0,
            "stream_cancel": now0,
            "status": now0,
        }

        def _w_setpoint() -> None:
            seq = 1
            while not stop_phase1.is_set():
                try:
                    rt.setpoint(
                        execution_id="stress-sp",
                        seq=seq,
                        ttl_ms=150.0,
                        target={"vx": 0.15, "vy": 0.0, "wz": 0.0},
                    )
                    seq += 1
                    last_progress["setpoint"] = time.monotonic()
                except BaseException as exc:
                    errors_p1.append(("setpoint", exc))
                    return
                time.sleep(0.002)

        def _w_preempt() -> None:
            while not stop_phase1.is_set():
                try:
                    rt.preempt(mode="retarget", reason="stress_retarget")
                    last_progress["preempt"] = time.monotonic()
                except BaseException as exc:
                    errors_p1.append(("preempt", exc))
                    return
                time.sleep(0.004)

        def _w_stream_cancel() -> None:
            cycle = 0
            while not stop_phase1.is_set():
                try:
                    if cycle % 3 == 2:
                        rt.cancel_current("stress_cancel")
                    else:
                        try:
                            rt.invoke(
                                "stream_velocity",
                                vx_m_s=0.12,
                                vy_m_s=0.0,
                                wz_rad_s=0.0,
                                ttl_ms=200.0,
                                duration_s=0.12,
                            )
                        except (RuntimeError, InterruptedError):
                            pass
                    cycle += 1
                    last_progress["stream_cancel"] = time.monotonic()
                except BaseException as exc:
                    errors_p1.append(("stream_cancel", exc))
                    return
                time.sleep(0.003)

        def _w_status() -> None:
            while not stop_phase1.is_set():
                try:
                    rt.execution_status()
                    rt.status()
                    last_progress["status"] = time.monotonic()
                except BaseException as exc:
                    errors_p1.append(("status", exc))
                    return
                time.sleep(0.003)

        workers_p1 = [
            threading.Thread(target=_w_setpoint, name="stress-p1-sp", daemon=True),
            threading.Thread(target=_w_preempt, name="stress-p1-pre", daemon=True),
            threading.Thread(target=_w_stream_cancel, name="stress-p1-sc", daemon=True),
            threading.Thread(target=_w_status, name="stress-p1-st", daemon=True),
        ]
        for th in workers_p1:
            th.start()

        phase1_end = time.monotonic() + 1.65
        while time.monotonic() < phase1_end:
            if errors_p1:
                stop_phase1.set()
                pytest.fail(f"Phase 1 worker raised: {errors_p1!r}")
            now = time.monotonic()
            stalled = [k for k, ts in last_progress.items() if now - ts > 0.75]
            if stalled:
                stop_phase1.set()
                pytest.fail(f"Phase 1 deadlock/stall (>0.75s) in workers: {stalled}")
            time.sleep(0.05)

        stop_phase1.set()
        for th in workers_p1:
            th.join(timeout=1.5)
            assert not th.is_alive(), f"Phase 1 thread {th.name} hung after 1.5s join"
        assert errors_p1 == []
        assert rt.held is False
        assert rt._stopping_or_preempting == 0

        # Phase 2: >= 0.5s BodyNode wrapper lock path (_control_lock -> _sp_lock / execution / dispatch -> _cmd_lock)
        stop_phase2 = threading.Event()
        errors_p2: list[tuple[str, BaseException]] = []
        now2 = time.monotonic()
        last_p2 = {"node_stream": now2, "node_sp": now2, "node_ctrl": now2}
        recover_lock = threading.Lock()

        def _w_node_stream() -> None:
            while not stop_phase2.is_set():
                try:
                    try:
                        node.invoke(
                            "stream_velocity",
                            vx_m_s=0.12,
                            ttl_ms=200.0,
                            duration_s=0.15,
                        )
                    except (RuntimeError, InterruptedError):
                        pass
                    last_p2["node_stream"] = time.monotonic()
                except BaseException as exc:
                    errors_p2.append(("node_stream", exc))
                    return
                time.sleep(0.005)

        def _w_node_sp() -> None:
            seq = 1
            while not stop_phase2.is_set():
                try:
                    node.setpoint(
                        execution_id="node-stress",
                        seq=seq,
                        ttl_ms=150.0,
                        target={"vx": 0.12, "vy": 0.0, "wz": 0.0},
                    )
                    seq += 1
                    last_p2["node_sp"] = time.monotonic()
                except BaseException as exc:
                    errors_p2.append(("node_sp", exc))
                    return
                time.sleep(0.004)

        def _w_node_ctrl() -> None:
            step = 0
            while not stop_phase2.is_set():
                try:
                    node.execution_status()
                    if step % 20 == 19:
                        _code, pre_res = node.preempt(mode="retarget", reason="node_stress")
                        if pre_res.get("escalated_to_hold") or rt.held:
                            with recover_lock:
                                node.release()
                                rt.set_armed(True)
                                node.stop.clear()
                                node.armed = True
                    step += 1
                    last_p2["node_ctrl"] = time.monotonic()
                except BaseException as exc:
                    errors_p2.append(("node_ctrl", exc))
                    return
                time.sleep(0.005)

        workers_p2 = [
            threading.Thread(target=_w_node_stream, name="stress-p2-stream", daemon=True),
            threading.Thread(target=_w_node_sp, name="stress-p2-sp", daemon=True),
            threading.Thread(target=_w_node_ctrl, name="stress-p2-ctrl", daemon=True),
        ]
        for th in workers_p2:
            th.start()

        phase2_end = time.monotonic() + 0.5
        while time.monotonic() < phase2_end:
            if errors_p2:
                stop_phase2.set()
                pytest.fail(f"Phase 2 worker raised: {errors_p2!r}")
            now = time.monotonic()
            stalled = [k for k, ts in last_p2.items() if now - ts > 0.75]
            if stalled:
                stop_phase2.set()
                pytest.fail(f"Phase 2 deadlock/stall (>0.75s) in workers: {stalled}")
            time.sleep(0.05)

        stop_phase2.set()
        for th in workers_p2:
            th.join(timeout=1.5)
            assert not th.is_alive(), f"Phase 2 thread {th.name} hung after 1.5s join"
        assert errors_p2 == []
        if rt.held:
            node.release()
            rt.set_armed(True)
            node.stop.clear()
            node.armed = True
        assert rt.held is False
        assert rt._stopping_or_preempting == 0

        # Clean post-stress recovery check
        pre_clean = rt.preempt(mode="early_stop", reason="post_stress_clean")
        assert pre_clean["ok"] is True
        sp_post = rt.setpoint(
            execution_id="post-stress",
            seq=1,
            ttl_ms=150.0,
            target={"vx": 0.10, "vy": 0.0, "wz": 0.0},
        )
        assert sp_post["ok"] is True, sp_post
        assert rt.preempt(mode="early_stop", reason="cleanup")["ok"] is True
    finally:
        node.close_timers()
        rt.close()
