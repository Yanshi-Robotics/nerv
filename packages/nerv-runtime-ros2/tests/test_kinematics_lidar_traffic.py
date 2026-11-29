"""Unit tests for omni kinematics, wheel odometry, LiDAR raycasting/summaries, traffic light, signs, and stopping."""
from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from nerv_runtime_ros2.kinematics import (
    OmniKinematics,
    WheelOdometry,
    mj_quat_wxyz_to_ros_xyzw,
    quat_xyzw_to_yaw,
    wrap_angle,
    yaw_to_quat_xyzw,
)
from nerv_bridge_mujoco_ros2.lidar_sim import LidarSimulator
from nerv_bridge_mujoco_ros2.traffic_light import RoadSignController, TrafficLightController
from nerv_runtime_ros2.lidar import directional_clearance, summarize_scan
from nerv_runtime_ros2.stopping import QuietBaseWindow
from nerv_runtime_ros2.transport import decode_image_rgb8

REPO_ROOT = Path(__file__).resolve().parents[3]
ARENA_BASE = REPO_ROOT / "nerv-assets" / "build" / "city-sandbox-lekiwi.xml"
ARENA_FULL = REPO_ROOT / "nerv-assets" / "build" / "city-sandbox-lekiwi-full.xml"
TRUTH_KEYS = {"pos", "position", "xyz", "pose", "room", "yaw_world", "world_xy", "truth"}


def test_omni_kinematics_ik_fk_round_trip_and_clipping():
    kin = OmniKinematics()
    for twist in [
        (0.20, 0.0, 0.0),
        (-0.18, 0.0, 0.0),
        (0.0, 0.20, 0.0),
        (0.0, -0.22, 0.0),
        (0.0, 0.0, 0.90),
        (0.12, -0.10, 0.45),
    ]:
        omegas = kin.inverse(*twist, clip=False)
        recovered = kin.forward(omegas)
        assert recovered == pytest.approx(twist, abs=1e-9)

    # Large command must clip each wheel cleanly at +-6.0 rad/s.
    clipped = kin.inverse(5.0, -5.0, 10.0, clip=True)
    assert np.all(np.abs(clipped) <= kin.max_wheel_rad_s + 1e-12)


def test_wheel_odometry_integrates_straight_strafe_rotation_and_reset():
    kin = OmniKinematics()
    odom = WheelOdometry(kin)
    odom.reset([0.0, 0.0, 0.0])

    # Straight forward 0.2 m/s for 1.0 s in 20 steps.
    q = np.zeros(3)
    w = kin.inverse(0.2, 0.0, 0.0)
    for _ in range(20):
        q = q + w * 0.05
        st = odom.update(q, w)
    assert st.x == pytest.approx(0.20, abs=1e-6)
    assert st.y == pytest.approx(0.0, abs=1e-6)
    assert st.yaw == pytest.approx(0.0, abs=1e-6)
    assert (st.vx, st.vy, st.wz) == pytest.approx((0.2, 0.0, 0.0), abs=1e-6)

    # Pure CCW turn by pi/2, then forward +0.15 m in body frame -> moves along +Y in odom frame!
    w_turn = kin.inverse(0.0, 0.0, math.pi * 0.5)
    for _ in range(20):
        q = q + w_turn * 0.05
        st = odom.update(q, w_turn)
    assert st.yaw == pytest.approx(math.pi * 0.5, abs=1e-6)

    w_fwd = kin.inverse(0.15, 0.0, 0.0)
    for _ in range(10):
        q = q + w_fwd * 0.1
        st = odom.update(q, w_fwd)
    assert st.x == pytest.approx(0.20, abs=1e-5)
    assert st.y == pytest.approx(0.15, abs=1e-5)

    # Reset restores origin without drift.
    st0 = odom.reset(q)
    assert (st0.x, st0.y, st0.yaw) == (0.0, 0.0, 0.0)


def test_quaternion_helpers():
    for yaw in (-math.pi + 0.01, -1.2, 0.0, 0.7, math.pi - 0.01):
        qx, qy, qz, qw = yaw_to_quat_xyzw(yaw)
        assert quat_xyzw_to_yaw(qx, qy, qz, qw) == pytest.approx(wrap_angle(yaw), abs=1e-9)
    assert mj_quat_wxyz_to_ros_xyzw([1.0, 0.0, 0.0, 0.0]) == (0.0, 0.0, 0.0, 1.0)
    assert mj_quat_wxyz_to_ros_xyzw([0.0, 0.0, 0.0, 0.0]) == (0.0, 0.0, 0.0, 1.0)


def test_summarize_scan_and_directional_clearance_edge_cases():
    # Empty scan.
    empty = summarize_scan([], 0.0, 0.1, 0.02, 12.0)
    assert empty["total_rays"] == 0 and empty["valid_rays"] == 0
    assert len(empty["sectors_12"]) == 12
    assert all(s["min_m"] is None for s in empty["sectors_12"])
    assert directional_clearance([], 0.0, 0.1, 0.02, 12.0, 0.0, 0.5) == math.inf

    # 360 rays with known obstacles at front (0 deg, 0.40 m), left (90 deg, 0.80 m),
    # right (270 deg, 1.20 m), plus NaN / +inf / below-min / above-max values.
    n = 360
    inc = 2.0 * math.pi / n
    ranges = np.full(n, np.inf, dtype=np.float64)
    ranges[0] = 0.40
    ranges[90] = 0.80
    ranges[270] = 1.20
    ranges[180] = float("nan")
    ranges[181] = 0.005  # below range_min
    ranges[182] = 25.0   # above range_max

    summary = summarize_scan(ranges, 0.0, inc, 0.02, 12.0)
    assert summary["valid_rays"] == 3
    assert summary["front_m"] == 0.40
    assert summary["left_m"] == 0.80
    assert summary["right_m"] == 1.20
    assert summary["back_m"] is None
    assert summary["overall_min_m"] == 0.40
    assert not (set(summary.keys()) & TRUTH_KEYS)

    # Check wrap-around across 0 / 2*pi when obstacle is at 358 deg.
    ranges_wrap = np.full(n, np.inf, dtype=np.float64)
    ranges_wrap[358] = 0.19
    assert directional_clearance(ranges_wrap, 0.0, inc, 0.02, 12.0, 0.0, math.radians(15.0)) == pytest.approx(0.19)
    assert directional_clearance(ranges_wrap, 0.0, inc, 0.02, 12.0, math.pi, math.radians(15.0)) == math.inf

    # Negative angle_min (-pi..pi) convention (common on real LiDARs).
    ranges_neg = np.full(n, np.inf, dtype=np.float64)
    ranges_neg[180] = 0.35  # angle = 0 rad (front)
    s_neg = summarize_scan(ranges_neg, -math.pi, inc, 0.02, 12.0)
    assert s_neg["front_m"] == 0.35


def test_lidar_simulator_on_city_sandbox_models():
    import mujoco

    model = mujoco.MjModel.from_xml_path(str(ARENA_BASE))
    data = mujoco.MjData(model)
    # Place at North construction approach (-0.52, 1.50, yaw=0) facing cones.
    data.qpos[0:3] = [-0.52, 1.50, 0.0]
    data.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]
    mujoco.mj_forward(model, data)

    sim_lidar = LidarSimulator(n_rays=450, noise_std_m=0.0)
    scan = sim_lidar.scan(model, data)
    assert scan.ranges.shape == (450,)
    assert scan.frame_id == "laser_frame"
    summary = summarize_scan(
        scan.ranges, scan.angle_min, scan.angle_increment, scan.range_min, scan.range_max
    )
    assert summary["valid_rays"] >= 400
    assert summary["front_m"] is not None and 0.35 < summary["front_m"] < 0.70
    assert summary["right_m"] is not None and summary["right_m"] > 0.70

    # Deterministic Gaussian noise with seed.
    noisy_a = LidarSimulator(n_rays=450, noise_std_m=0.01, seed=123).scan(model, data)
    noisy_b = LidarSimulator(n_rays=450, noise_std_m=0.01, seed=123).scan(model, data)
    assert np.allclose(noisy_a.ranges, noisy_b.ranges, equal_nan=True)

    # Full arm variant with arm occlusion flag runs cleanly without self-hitting chassis/rollers.
    if ARENA_FULL.is_file():
        m_full = mujoco.MjModel.from_xml_path(str(ARENA_FULL))
        d_full = mujoco.MjData(m_full)
        d_full.qpos[0:3] = [0.6, -1.5, 0.0]
        d_full.qpos[3:7] = [0.0, 0.0, 0.0, 1.0]
        mujoco.mj_forward(m_full, d_full)
        s_full = LidarSimulator(n_rays=450, include_arm_occlusion=True).scan(m_full, d_full)
        assert s_full.ranges.shape == (450,)
        assert np.all(s_full.ranges >= 0.02)


def test_traffic_light_and_road_sign_controllers_on_city_sandbox():
    import mujoco

    tl = TrafficLightController()
    assert tl.state_at(0.0) == "red"
    assert tl.state_at(9.99) == "red"
    assert tl.state_at(10.0) == "green"
    assert tl.state_at(19.99) == "green"
    assert tl.state_at(20.0) == "yellow"
    assert tl.state_at(22.99) == "yellow"
    assert tl.state_at(23.0) == "red"

    tl.set_mode("green")
    assert tl.state_at(0.0) == "green"
    with pytest.raises(ValueError):
        tl.set_mode("purple")

    model = mujoco.MjModel.from_xml_path(str(ARENA_BASE))
    tl.set_mode("auto")
    assert tl.apply(model, 0.0, force=True) == "red"
    mid_r = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_MATERIAL, "mat_tl_red")
    mid_g = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_MATERIAL, "mat_tl_green")
    assert float(model.mat_emission[mid_r]) > 0.8 and float(model.mat_emission[mid_g]) < 0.1

    assert tl.apply(model, 12.0) == "green"
    assert float(model.mat_emission[mid_g]) > 0.8 and float(model.mat_emission[mid_r]) < 0.1

    sign = RoadSignController()
    gid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_GEOM, "junction_sign_face")
    mid_str = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_MATERIAL, "mat_sign_straight")
    mid_rt = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_MATERIAL, "mat_sign_right_turn")

    sign.set_mode("right_turn", model)
    assert int(model.geom_matid[gid]) == mid_rt
    sign.set_mode("straight", model)
    assert int(model.geom_matid[gid]) == mid_str
    sign.set_mode("right", model)
    assert sign.mode == "right_turn" and int(model.geom_matid[gid]) == mid_rt
    with pytest.raises(ValueError):
        sign.set_mode("u_turn", model)


def test_decode_image_rgb8_all_encodings_and_padding():
    rgb = np.array([[[10, 20, 30], [40, 50, 60]], [[70, 80, 90], [100, 110, 120]]], dtype=np.uint8)
    # Padded step (2 extra bytes per row).
    padded_rows = np.concatenate([rgb.reshape(2, 6), np.zeros((2, 2), dtype=np.uint8)], axis=1)
    msg_rgb = SimpleNamespace(height=2, width=2, step=8, encoding="rgb8", data=padded_rows.tobytes())
    assert np.array_equal(decode_image_rgb8(msg_rgb), rgb)

    bgr = rgb[:, :, ::-1].copy()
    msg_bgr = SimpleNamespace(height=2, width=2, step=6, encoding="bgr8", data=bgr.tobytes())
    assert np.array_equal(decode_image_rgb8(msg_bgr), rgb)

    rgba = np.concatenate([rgb, np.full((2, 2, 1), 255, dtype=np.uint8)], axis=2)
    msg_rgba = SimpleNamespace(height=2, width=2, step=8, encoding="rgba8", data=rgba.tobytes())
    assert np.array_equal(decode_image_rgb8(msg_rgba), rgb)

    mono = np.array([[5, 10], [15, 20]], dtype=np.uint8)
    msg_mono = SimpleNamespace(height=2, width=2, step=2, encoding="mono8", data=mono.tobytes())
    decoded_mono = decode_image_rgb8(msg_mono)
    assert decoded_mono.shape == (2, 2, 3) and int(decoded_mono[1, 1, 0]) == 20

    with pytest.raises(ValueError, match="Unsupported"):
        decode_image_rgb8(SimpleNamespace(height=2, width=2, step=6, encoding="yuv422", data=b"\x00" * 12))


def test_quiet_base_window_anti_cheat_invariants():
    win = QuietBaseWindow(linear_limit_m_s=0.03, angular_limit_rad_s=0.08, duration_s=0.20, max_age_s=1.0)
    # Transition from moving at t=0.0 to quiet at t=0.1 must NOT credit [0.0, 0.1] as quiet.
    assert not win.update(0.0, 0.20, 0.0, 0.0, wall_mono=10.0)["stop_confirmed"]
    assert not win.update(0.10, 0.0, 0.0, 0.0, wall_mono=10.1)["stop_confirmed"]
    assert not win.update(0.20, 0.0, 0.0, 0.0, wall_mono=10.2)["stop_confirmed"]
    res = win.update(0.31, 0.0, 0.0, 0.0, wall_mono=10.31)
    assert res["stop_confirmed"] is True and res["stop_state"] == "stopped"

    # Same timestamp cannot hide sudden motion.
    assert not win.update(0.31, 0.15, 0.0, 0.0, wall_mono=10.31)["stop_confirmed"]

    # Non-finite sensor reading revokes confirmation.
    for t in (0.4, 0.5, 0.61):
        win.update(t, 0.0, 0.0, 0.0, wall_mono=10.0 + t)
    assert win.snapshot(now_mono=10.65)["stop_confirmed"] is True
    assert not win.update(0.65, float("nan"), 0.0, 0.0, wall_mono=10.65)["stop_confirmed"]

    # Missing interval (> duration_s) resets quiet window.
    for t in (1.0, 1.1, 1.21):
        win.update(t, 0.0, 0.0, 0.0, wall_mono=11.0 + (t - 1.0))
    assert win.snapshot(now_mono=11.25)["stop_confirmed"] is True
    assert not win.update(2.0, 0.0, 0.0, 0.0, wall_mono=12.0)["stop_confirmed"]

    # Staleness revokes confirmation.
    for t in (2.1, 2.21):
        win.update(t, 0.0, 0.0, 0.0, wall_mono=12.0 + (t - 2.0))
    assert win.snapshot(now_mono=12.3)["stop_confirmed"] is True
    assert win.snapshot(now_mono=14.0)["stop_confirmed"] is False

    # Pose drift cannot hide behind zeroed twist, and same-timestamp pose jump revokes stop.
    win2 = QuietBaseWindow(linear_limit_m_s=0.03, angular_limit_rad_s=0.08, duration_s=0.20, max_age_s=1.0)
    for t in (0.0, 0.10, 0.21):
        win2.update(t, 0.0, 0.0, 0.0, x_m=0.0, y_m=0.0, yaw_rad=0.0, wall_mono=20.0 + t)
    assert win2.snapshot(now_mono=20.25)["stop_confirmed"] is True
    # Zero twist, but base slid 0.05 m over 0.1 s -> 0.5 m/s > 0.03 m/s!
    assert not win2.update(0.31, 0.0, 0.0, 0.0, x_m=0.05, y_m=0.0, yaw_rad=0.0, wall_mono=20.31)["stop_confirmed"]

    for t in (0.40, 0.50, 0.61):
        win2.update(t, 0.0, 0.0, 0.0, x_m=0.05, y_m=0.0, yaw_rad=0.0, wall_mono=20.0 + t)
    assert win2.snapshot(now_mono=20.65)["stop_confirmed"] is True
    # Same-timestamp pose jump revokes stop immediately.
    assert not win2.update(0.61, 0.0, 0.0, 0.0, x_m=0.10, y_m=0.0, yaw_rad=0.0, wall_mono=20.65)["stop_confirmed"]

    # mark_motion_dispatched revokes prior quiet confirmation until fresh quiet samples arrive.
    for t in (0.70, 0.80, 0.91):
        win2.update(t, 0.0, 0.0, 0.0, x_m=0.10, y_m=0.0, yaw_rad=0.0, wall_mono=20.0 + t)
    assert win2.snapshot(now_mono=20.95)["stop_confirmed"] is True
    win2.mark_motion_dispatched()
    assert win2.snapshot(now_mono=20.96)["stop_confirmed"] is False


def test_traffic_light_reset_preserves_phase_with_monotonic_clock():
    tl = TrafficLightController()
    assert tl.state_at(12.0) == "green"
    tl.reset(sim_time_s=12.0)
    assert tl.state_at(12.0) == "red"
    assert tl.state_at(21.9) == "red"
    assert tl.state_at(22.1) == "green"
    assert tl.state_at(32.1) == "yellow"
