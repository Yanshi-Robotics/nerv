"""Unit and physics end-to-end tests for S6-Kite1 (`drone-kite1`) in city-sandbox."""
from __future__ import annotations

import math
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from nerv_runtime_ros2.provider import Ros2Provider
from nerv_runtime_ros2.runtime import Ros2Runtime
from nerv_runtime_ros2.stopping import QuietBaseWindow
from nerv_runtime_ros2.transport import InMemoryRos2Transport
from nerv_bridge_mujoco_ros2.world_bridge import MuJoCoRos2Sim, Ros2WorldPublisher, build_world_app

REPO_ROOT = Path(__file__).resolve().parents[3]
KITE1_ARENA = REPO_ROOT / "nerv-assets" / "build" / "city-sandbox-kite1.xml"
KITE1_BODY_YAML = REPO_ROOT / "bodies" / "drone-kite1" / "body.yaml"


def _make_aerial_profile() -> SimpleNamespace:
    return SimpleNamespace(
        id="drone-kite1",
        family="aerial_quadrotor",
        configuration={
            "sensors": [
                {"name": "camera:front", "camera": "front_camera"},
                {"name": "range:down"},
                {"name": "imu:base"},
                {"name": "flow:down"},
            ]
        },
    )


def _make_aerial_binding(**overrides) -> SimpleNamespace:
    cfg = {
        "cmd_vel_topic": "/base_controller/cmd_vel",
        "odom_topic": "/base_controller/odom",
        "scan_topic": "",
        "range_down_topic": "/range/down",
        "imu_topic": "/imu/data",
        "cameras": {
            "camera:front": {
                "image_topic": "/front_camera/image_raw",
                "info_topic": "/front_camera/camera_info",
            }
        },
        "control_rate_hz": 25.0,
        "max_linear_x_m_s": 0.60,
        "max_linear_y_m_s": 0.60,
        "max_linear_z_m_s": 0.45,
        "max_angular_z_rad_s": 1.50,
        "max_altitude_m": 2.20,
        "xy_geofence_m": 2.75,
        "default_takeoff_agl_m": 0.50,
        "min_takeoff_agl_m": 0.20,
        "max_takeoff_agl_m": 1.20,
        "hold_linear_m_s": 0.08,
        "hold_vertical_m_s": 0.08,
        "hold_angular_rad_s": 0.15,
        "hold_still_s": 0.15,
        "hold_settle_s": 2.0,
        "hold_burst_count": 2,
        "hold_burst_interval_s": 0.0,
        "prepare_wait_s": 0.05,
        "enable_nav2_skill": False,
        **overrides,
    }
    return SimpleNamespace(mode="sim", profile_id="drone-kite1", configuration=cfg)


def test_quiet_window_3d_rejects_falling_drone() -> None:
    """A drone falling straight down (vx=vy=wz=0, vz=-1.2) must never confirm stop."""
    w = QuietBaseWindow(linear_limit_m_s=0.06, vertical_limit_m_s=0.06, angular_limit_rad_s=0.10, duration_s=0.20)
    now = 100.0
    for i in range(6):
        snap = w.update(
            i * 0.05,
            0.0,
            0.0,
            0.0,
            vz_m_s=-1.2,
            x_m=0.0,
            y_m=0.0,
            z_m=1.0 - i * 0.06,
            yaw_rad=0.0,
            wall_mono=now + i * 0.05,
        )
        assert snap["stop_confirmed"] is False
        assert snap["measured_vertical_speed_m_s"] >= 1.2

    # Even if reported vz=0, z pose drift must reject confirmation
    for i in range(6):
        snap = w.update(
            1.0 + i * 0.05,
            0.0,
            0.0,
            0.0,
            vz_m_s=0.0,
            x_m=0.0,
            y_m=0.0,
            z_m=1.0 - i * 0.02,
            yaw_rad=0.0,
            wall_mono=now + 1.0 + i * 0.05,
        )
        assert snap["stop_confirmed"] is False

    # True 3D stationary hover confirms cleanly after >= 0.20 s
    for i in range(6):
        snap = w.update(
            2.0 + i * 0.05,
            0.01,
            -0.01,
            0.01,
            vz_m_s=0.01,
            x_m=0.0,
            y_m=0.0,
            z_m=0.50,
            yaw_rad=0.0,
            wall_mono=now + 2.0 + i * 0.05,
        )
    assert snap["stop_confirmed"] is True


def test_registry_loads_drone_kite1_and_per_body_spawn() -> None:
    """NERV Registry loads drone-kite1 body and city-sandbox per-body rooftop H1 spawn."""
    from nerv.platform.registry import Registry

    reg = Registry([str(REPO_ROOT)])
    body = reg.body("drone-kite1")
    world = reg.world("city-sandbox")
    assert body.family == "aerial_quadrotor"
    assert body.buses["sim"].provider == "ros2"
    assert "drone-kite1" in world.supports
    by_body = world.spawn.get("by_body", {})
    assert "drone-kite1" in by_body
    assert by_body["drone-kite1"]["pos"] == [0.88, -2.52, 0.96]


def test_world_bridge_kite1_sensors_spawn_and_flight_loop() -> None:
    """500 Hz MuJoCoRos2Sim quadrotor loop: H1 settle -> takeoff -> hover -> translate -> land."""
    assert KITE1_ARENA.is_file(), f"Build {KITE1_ARENA} first"
    spawn_doc = {
        "pos": [0.60, -1.50, 0.0],
        "yaw_rad": math.pi,
        "by_body": {
            "drone-kite1": {"pos": [0.88, -2.52, 0.960], "yaw_rad": math.pi * 0.5},
        },
    }
    sim = MuJoCoRos2Sim(
        KITE1_ARENA,
        world_name="city-sandbox",
        body_name="drone-kite1",
        spawn=spawn_doc,
        enable_renderer=False,
    )
    try:
        assert sim.is_quadrotor is True
        assert sim.has_lidar is False
        assert sim.has_tof_down is True
        assert abs(sim.spawn_pose[2] - 0.960) < 1e-6

        # Verify offered sensors exclude lidar:scan and include range:down + flow:down
        from fastapi.testclient import TestClient

        app = build_world_app(
            sim,
            ["http://localhost:8100"],
            body_sensors=_make_aerial_profile().configuration["sensors"],
        )
        client = TestClient(app)
        sensors = client.get("/sensors").json()["sensors"]
        assert "camera:front" in sensors
        assert "range:down" in sensors
        assert "imu:base" in sensors
        assert "flow:down" in sensors
        assert "lidar:scan" not in sensors

        # Verify topic_prefix helper on Ros2WorldPublisher
        pub = Ros2WorldPublisher(sim, topic_prefix="/drone_1")
        assert pub._topic("/range/down") == "/drone_1/range/down"
        assert pub._topic("/base_controller/cmd_vel") == "/drone_1/base_controller/cmd_vel"

        # 1. Rest settle on H1 for 0.3 s (landed state, thrusts zero)
        now = 10.0
        for _ in range(150):
            sim.step_once(now_mono=now)
        st0 = sim.status()
        assert st0["flight_state"] == "landed"
        assert abs(st0["base"]["z"] - 0.960) < 0.005
        assert st0["tof_down_m"] is not None and st0["tof_down_m"] < 0.02

        # 2. Climb vertically +0.50 m AGL (1.5 s at vz=+0.38 m/s)
        for i in range(750):
            t_m = now + 0.002 * i
            sim.set_cmd_vel(0.0, 0.0, 0.0, vz=0.38, wall_mono=t_m)
            sim.step_once(now_mono=t_m)
        st_climb = sim.status()
        assert st_climb["flight_state"] == "flying"
        assert st_climb["base"]["z"] > 1.35, f"Expected climb > 1.35 m, got {st_climb['base']}"
        assert st_climb["tof_down_m"] is not None and st_climb["tof_down_m"] > 0.35

        # 3. Zero-velocity hover hold for 1.0 s -> stable altitude & low speed
        for i in range(500):
            t_m = now + 2.0 + 0.002 * i
            sim.set_cmd_vel(0.0, 0.0, 0.0, vz=0.0, wall_mono=t_m)
            sim.step_once(now_mono=t_m)
        st_hover = sim.status()
        assert st_hover["flight_state"] == "flying"
        assert abs(st_hover["odometry"]["vz"]) < 0.06
        assert math.hypot(st_hover["odometry"]["vx"], st_hover["odometry"]["vy"]) < 0.06

        # 4. Forward + yaw flight response (+X body = +Y world since spawn yaw = +pi/2)
        y_before = st_hover["base"]["y"]
        for i in range(400):
            t_m = now + 4.0 + 0.002 * i
            sim.set_cmd_vel(0.30, 0.0, 0.0, vz=0.0, wall_mono=t_m)
            sim.step_once(now_mono=t_m)
        assert sim.status()["base"]["y"] > y_before + 0.12

        # 5. Return to H1 and land smoothly until landed latch triggers
        for i in range(400):
            t_m = now + 6.0 + 0.002 * i
            sim.set_cmd_vel(-0.30, 0.0, 0.0, vz=0.0, wall_mono=t_m)
            sim.step_once(now_mono=t_m)
        for i in range(1800):
            t_m = now + 8.0 + 0.002 * i
            sim.set_cmd_vel(0.0, 0.0, 0.0, vz=-0.30, wall_mono=t_m)
            sim.step_once(now_mono=t_m)
            if sim.status()["flight_state"] == "landed":
                break
        st_land = sim.status()
        assert st_land["flight_state"] == "landed"
        assert abs(st_land["base"]["z"] - 0.960) < 0.015

        # 6. Altitude ceiling test (2.2 m soft cap) & XY arena containment (<= 2.85 m)
        for i in range(2200):
            t_m = now + 20.0 + 0.002 * i
            sim.set_cmd_vel(0.0, 0.0, 0.0, vz=0.50, wall_mono=t_m)
            sim.step_once(now_mono=t_m)
        assert sim.status()["base"]["z"] <= 2.30

        # Command sustained flight South (-X body = -Y world from yaw=+pi/2) -> clamped inside city perimeter (y >= -2.95)
        for i in range(1500):
            t_m = now + 30.0 + 0.002 * i
            sim.set_cmd_vel(-0.50, 0.0, 0.0, vz=0.0, wall_mono=t_m)
            sim.step_once(now_mono=t_m)
        assert sim.status()["base"]["y"] >= -2.95, f"Drone exited city perimeter: {sim.status()['base']}"
    finally:
        sim.stop()


def test_ros2_runtime_aerial_takeoff_hover_geofence_and_land_e2e() -> None:
    """End-to-end Ros2Runtime aerial actions coupled directly to real 500 Hz MuJoCoRos2Sim."""
    assert KITE1_ARENA.is_file()
    sim = MuJoCoRos2Sim(
        KITE1_ARENA,
        world_name="city-sandbox",
        body_name="drone-kite1",
        spawn={"by_body": {"drone-kite1": {"pos": [0.88, -2.52, 0.960], "yaw_rad": math.pi * 0.5}}},
        enable_renderer=False,
    )
    transport = InMemoryRos2Transport()
    transport.push_camera("camera:front", np.full((64, 64, 3), 128, dtype=np.uint8), stamp_s=0.0)

    def _on_cmd(vx: float, vy: float, wz: float, vz: float = 0.0) -> None:
        sim.set_cmd_vel(vx, vy, wz, vz=vz)

    transport.on_cmd_vel = _on_cmd

    stop_pump = threading.Event()

    def _pump() -> None:
        # Advance MuJoCo faster than wall-clock (500 Hz sim ticks) while feeding transport odom/range
        while not stop_pump.is_set():
            for _ in range(10):
                sim.step_once()
            snap = sim.read_sensor_snapshot()
            odom = snap["odom"]
            now_m = time.monotonic()
            transport.push_odom(
                odom.x,
                odom.y,
                odom.yaw,
                odom.vx,
                odom.vy,
                odom.wz,
                z=float(snap["odom_z"]),
                vz=float(snap["odom_vz"]),
                stamp_s=float(snap["sim_time"]),
                wall_mono=now_m,
            )
            if snap.get("tof_down_m") is not None:
                transport.push_range_down(float(snap["tof_down_m"]), stamp_s=float(snap["sim_time"]), wall_mono=now_m)
            transport.push_camera("camera:front", np.full((64, 64, 3), 128, dtype=np.uint8), stamp_s=float(snap["sim_time"]), wall_mono=now_m)
            time.sleep(0.004)

    pump_thread = threading.Thread(target=_pump, daemon=True)
    pump_thread.start()
    rt = Ros2Runtime(_make_aerial_profile(), _make_aerial_binding(), transport=transport)
    try:
        time.sleep(0.05)
        rt.prepare()
        rt.set_armed(True)

        action_names = {a["name"] for a in rt.actions()}
        assert {"takeoff", "land", "hover_hold", "fly_velocity", "fly_relative"} <= action_names
        assert "drive_velocity" not in action_names

        state, images = rt.observe()
        assert len(images) == 1
        assert state["range_down"] is not None
        assert state["optical_flow"] is not None
        assert "delta_z_m" in state["odometry"]

        # 1. Takeoff to 0.45 m AGL on H1
        r_to = rt.invoke("takeoff", altitude_agl_m=0.45, climb_speed_m_s=0.40, timeout_s=5.0)
        assert r_to["ok"] is True, f"takeoff failed: {r_to}"
        assert r_to["data"]["reached"] is True
        assert r_to["data"]["stop_confirmed"] is True
        assert sim.status()["base"]["z"] > 1.32

        # 2. Hover hold confirms 3D quiet window
        r_hh = rt.invoke("hover_hold")
        assert r_hh["ok"] is True
        assert r_hh["data"]["stop_confirmed"] is True

        # 3. Land cleanly back on H1
        r_ld = rt.invoke("land", descent_speed_m_s=0.30, timeout_s=6.0)
        assert r_ld["ok"] is True, f"land failed: {r_ld}"
        assert r_ld["data"]["landed"] is True
        assert r_ld["data"]["stop_confirmed"] is True
        assert abs(sim.status()["base"]["z"] - 0.960) < 0.02

        # 4. Reposition above lower rooftop H2 (z=0.760 m, odom.z = -0.20 m below H1!):
        #    fly_relative must descend below H1 spawn elevation (negative odom.z), land on H2,
        #    take off from H2, and keep repeated takeoff(altitude_agl_m=0.45) idempotent in AGL.
        with sim._lock:
            sim.data.qpos[sim.free_qadr : sim.free_qadr + 3] = [-1.22, 2.54, 1.16]
            sim.data.qvel[:] = 0.0
            sim._flight_state = "flying"
            sim._z_hold_m = 1.16
            sim._xy_hold = (-1.22, 2.54)
            sim._update_aerial_odom_unlocked()
        time.sleep(0.06)
        r_desc = rt.invoke("fly_relative", dx_m=0.0, dy_m=0.0, dz_m=-0.28, dyaw_deg=0.0, timeout_s=4.5)
        assert r_desc["ok"] is True, f"H2 descent failed: {r_desc}"
        assert r_desc["data"]["reached"] is True
        assert sim.status()["base"]["z"] < 0.92, f"fly_relative clamped above H1 spawn: {sim.status()['base']}"

        r_land_h2 = rt.invoke("land", descent_speed_m_s=0.30, timeout_s=5.0)
        assert r_land_h2["ok"] is True and r_land_h2["data"]["landed"] is True
        assert sim.status()["flight_state"] == "landed"
        assert abs(sim.status()["base"]["z"] - 0.760) < 0.02

        r_to_h2 = rt.invoke("takeoff", altitude_agl_m=0.45, climb_speed_m_s=0.40, timeout_s=5.0)
        assert r_to_h2["ok"] is True and r_to_h2["data"]["reached"] is True
        z_after_first_to = sim.status()["base"]["z"]
        assert abs(z_after_first_to - 1.21) < 0.06

        # Repeated takeoff to same 0.45 m AGL must NOT double-climb to 0.90 m AGL
        r_to_idem = rt.invoke("takeoff", altitude_agl_m=0.45, climb_speed_m_s=0.40, timeout_s=3.0)
        assert r_to_idem["ok"] is True and r_to_idem["data"]["reached"] is True
        assert abs(sim.status()["base"]["z"] - z_after_first_to) < 0.06

        # 5. Rapid takeoff -> cancel mid-climb -> recover with land
        sim.reset()
        time.sleep(0.08)
        holder: dict = {}

        def _run_to() -> None:
            holder["res"] = rt.invoke("takeoff", altitude_agl_m=0.80, climb_speed_m_s=0.35, timeout_s=6.0)

        t_to = threading.Thread(target=_run_to)
        t_to.start()
        time.sleep(0.25)
        c_res = rt.cancel_current("mid_climb_cancel")
        t_to.join(timeout=5.0)
        assert c_res["ok"] is True
        assert sim.status()["flight_state"] == "flying"
        r_rec = rt.invoke("land", descent_speed_m_s=0.30, timeout_s=6.0)
        assert r_rec["ok"] is True and r_rec["data"]["landed"] is True
        assert sim.status()["flight_state"] == "landed"
        assert abs(sim.status()["base"]["z"] - 0.960) < 0.02
    finally:
        stop_pump.set()
        pump_thread.join(timeout=2.0)
        rt.close()
        sim.stop()


def test_ros2_runtime_aerial_geofence_and_provider_schema(tmp_path: Path) -> None:
    """Verify Ros2Runtime enforces odom + ToF AGL ceiling & XY geofence, and Ros2Provider supports range_down_topic."""
    provider = Ros2Provider()
    manifest = provider.describe()
    assert "aerial_quadrotor" in manifest.features
    assert "max_altitude_m" in manifest.configuration_schema["properties"]

    # configure_ros2 must accept range_down_topic and empty scan_topic for drone-kite1
    saved = provider.manage(
        "configure_ros2",
        {
            "robot": "drone-kite1",
            "ros_domain_id": 12,
            "topic_prefix": "/kite1",
            "cmd_vel_topic": "/base_controller/cmd_vel",
            "odom_topic": "/base_controller/odom",
            "scan_topic": "",
            "range_down_topic": "/range/down",
        },
        home=tmp_path,
    )
    assert saved["ok"] is True
    assert saved["device"]["range_down_topic"] == "/range/down"
    assert saved["device"]["scan_topic"] == ""

    aerial_opts = provider.manage("scheme_options", {"family": "aerial_quadrotor"})
    assert {a["name"] for a in aerial_opts["actions"]} == {
        "takeoff",
        "land",
        "hover_hold",
        "fly_velocity",
        "fly_relative",
        "stream_velocity",
    }

    transport = InMemoryRos2Transport()
    rt = Ros2Runtime(_make_aerial_profile(), _make_aerial_binding(max_altitude_m=2.2, xy_geofence_m=2.0), transport=transport)
    rt.prepare()
    rt.set_armed(True)
    try:
        # Push stationary odom right at altitude ceiling (z=2.25 m) so upward fly_velocity trips altitude_ceiling
        now = time.monotonic()
        for i in range(6):
            transport.push_odom(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, z=2.25, vz=0.0, stamp_s=1.0 + i * 0.05, wall_mono=now + i * 0.05)
        res_alt = rt.invoke("fly_velocity", vx_m_s=0.0, vy_m_s=0.0, vz_m_s=0.30, wz_rad_s=0.0, duration_s=0.3)
        assert res_alt["data"]["geofence_triggered"] is True
        assert res_alt["data"]["geofence_reason"] == "altitude_ceiling"

        # Even if relative odom.z is below 2.2 m (e.g. over lower street), downward ToF AGL >= 2.2 m trips altitude_ceiling
        now_agl = time.monotonic()
        for i in range(6):
            transport.push_odom(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, z=1.25, vz=0.0, stamp_s=1.5 + i * 0.05, wall_mono=now_agl + i * 0.05)
        transport.push_range_down(2.22, stamp_s=1.8, wall_mono=now_agl + 0.3)
        res_agl = rt.invoke("fly_velocity", vx_m_s=0.0, vy_m_s=0.0, vz_m_s=0.30, wz_rad_s=0.0, duration_s=0.3)
        assert res_agl["data"]["geofence_triggered"] is True
        assert res_agl["data"]["geofence_reason"] == "altitude_ceiling"

        # Push stationary odom at XY geofence (x=2.10 m) moving outward (+vx) -> trips xy_geofence
        now2 = time.monotonic()
        for i in range(6):
            transport.push_odom(2.10, 0.0, 0.0, 0.0, 0.0, 0.0, z=0.50, vz=0.0, stamp_s=2.0 + i * 0.05, wall_mono=now2 + i * 0.05)
        transport.push_range_down(0.50, stamp_s=2.3, wall_mono=now2 + 0.3)
        res_xy = rt.invoke("fly_velocity", vx_m_s=0.30, vy_m_s=0.0, vz_m_s=0.0, wz_rad_s=0.0, duration_s=0.3)
        assert res_xy["data"]["geofence_triggered"] is True
        assert res_xy["data"]["geofence_reason"] == "xy_geofence"
    finally:
        rt.close()


def test_live_ros2_dds_drone_kite1_topic_prefix_flight_loop() -> None:
    """Live ROS 2 Jazzy DDS end-to-end flight test over real rclpy topics with topic_prefix."""
    try:
        import rclpy  # noqa: F401
    except Exception:
        pytest.skip("rclpy not installed in this environment")

    assert KITE1_ARENA.is_file()
    sim = MuJoCoRos2Sim(
        KITE1_ARENA,
        world_name="city-sandbox",
        body_name="drone-kite1",
        spawn={"by_body": {"drone-kite1": {"pos": [0.88, -2.52, 0.960], "yaw_rad": math.pi * 0.5}}},
        physics={"realtime_factor": 2.0, "render_width": 320, "render_height": 240, "stream_fps": 10},
        enable_renderer=True,
    )
    pub = Ros2WorldPublisher(
        sim,
        node_name="test_kite1_dds_pub",
        topic_prefix="/kite1_e2e",
        odom_hz=40.0,
        camera_fps=10.0,
    )
    binding = _make_aerial_binding(
        use_sim_time=True,
        topic_prefix="/kite1_e2e",
        cmd_vel_type="twist_stamped",
        cmd_vel_frame_id="base_link",
        joint_states_topic="/joint_states",
        prepare_wait_s=4.0,
        hold_still_s=0.20,
        hold_settle_s=2.5,
        hold_burst_count=3,
    )
    sim.start()
    pub.start()
    rt = Ros2Runtime(_make_aerial_profile(), binding)
    try:
        prep = rt.prepare()
        assert prep["ok"] is True
        assert "camera:front" in prep["preparation"]["cameras_seen"]
        assert prep["preparation"]["odom_seen"] is True
        assert prep["preparation"]["scan_seen"] is False

        t0 = time.monotonic()
        while rt._transport.latest_range_down() is None and time.monotonic() - t0 < 2.0:
            time.sleep(0.05)
        state, imgs = rt.observe()
        assert len(imgs) == 1
        assert state["lidar"] is None
        rng = state.get("range_down")
        assert rng is not None
        # REP-117 validity: resting range_m must be within [min_range_m, max_range_m]
        assert rng["min_range_m"] <= rng["range_m"] <= rng["max_range_m"]

        rt.set_armed(True)
        r_to = rt.invoke("takeoff", altitude_agl_m=0.40, climb_speed_m_s=0.40, timeout_s=6.0)
        assert r_to["ok"] is True and r_to["data"]["reached"] is True
        assert sim.status()["base"]["z"] > 1.30

        r_rel = rt.invoke("fly_relative", dx_m=0.20, dy_m=0.0, dz_m=0.0, dyaw_deg=0.0, timeout_s=6.0)
        assert r_rel["ok"] is True and r_rel["data"]["reached"] is True

        r_ld = rt.invoke("land", descent_speed_m_s=0.30, timeout_s=6.0)
        assert r_ld["ok"] is True and r_ld["data"]["landed"] is True
        assert sim.status()["flight_state"] == "landed"
        assert abs(sim.status()["base"]["z"] - 0.960) < 0.02

        # Verify live ROS 2 SetBool service toggles drone_aero cleanly over DDS
        import rclpy
        from rclpy.executors import SingleThreadedExecutor
        from std_srvs.srv import SetBool

        probe_ctx = rclpy.context.Context()
        rclpy.init(context=probe_ctx)
        probe_node = rclpy.create_node("test_kite1_aero_srv_probe", context=probe_ctx)
        probe_exec = SingleThreadedExecutor(context=probe_ctx)
        probe_exec.add_node(probe_node)
        try:
            cli = probe_node.create_client(SetBool, "/kite1_e2e/set_drone_aero")
            assert cli.wait_for_service(timeout_sec=3.0)
            req = SetBool.Request()
            req.data = False
            fut = cli.call_async(req)
            probe_exec.spin_until_future_complete(fut, timeout_sec=3.0)
            assert fut.done() and fut.result().success is True
            assert sim.drone_aero_state()["enabled"] is False
            req2 = SetBool.Request()
            req2.data = True
            fut2 = cli.call_async(req2)
            probe_exec.spin_until_future_complete(fut2, timeout_sec=3.0)
            assert fut2.done() and fut2.result().success is True
            assert sim.drone_aero_state()["enabled"] is True
        finally:
            probe_exec.shutdown()
            probe_node.destroy_node()
            rclpy.shutdown(context=probe_ctx)
    finally:
        rt.close()
        pub.stop()
        sim.stop()


def test_quadrotor_drone_aero_toggle_and_world_control() -> None:
    """Quadrotor exposes set_drone_aero in control_describe/invoke and /operator/drone_aero without mutating model.opt.density."""
    from fastapi.testclient import TestClient

    from nerv_bridge_mujoco_ros2.world_bridge import build_world_app

    assert KITE1_ARENA.is_file()
    sim = MuJoCoRos2Sim(
        KITE1_ARENA,
        world_name="city-sandbox",
        body_name="drone-kite1",
        spawn={"by_body": {"drone-kite1": {"pos": [0.88, -2.52, 0.960], "yaw_rad": math.pi * 0.5}}},
        enable_renderer=False,
    )
    try:
        assert sim.is_quadrotor is True
        # Global fluid medium MUST remain 0.0 so ground robots stay 100% decoupled even in SharedWorld.
        assert sim.model.opt.density == 0.0
        assert sim.model.opt.viscosity == 0.0
        assert sim.drone_aero_state()["enabled"] is True
        assert sim.status()["drone_aero"]["enabled"] is True

        app = build_world_app(sim, ["http://localhost:8100"])
        with TestClient(app) as client:
            ctrl = client.get("/control").json()
            cmds = {c["name"]: c for c in ctrl["commands"]}
            assert "set_drone_aero" in cmds
            props = cmds["set_drone_aero"]["parameters"]["properties"]
            assert props["enabled"]["default"] is True
            assert props["ground_effect"]["default"] is True
            assert props["motor_lag_ms"]["default"] == 20.0

            # Toggle OFF via /control -> ideal rigid-body baseline
            off_res = client.post(
                "/control",
                json={
                    "instance_id": ctrl["instance_id"],
                    "revision": ctrl["revision"],
                    "request_id": "req-aero-off",
                    "command": "set_drone_aero",
                    "arguments": {"enabled": False},
                },
            ).json()
            assert off_res["ok"] is True
            ctrl2 = client.get("/control").json()
            assert ctrl2["state"]["drone_aero"]["enabled"] is False
            cmds2 = {c["name"]: c for c in ctrl2["commands"]}
            assert cmds2["set_drone_aero"]["parameters"]["properties"]["enabled"]["default"] is False

            # Live mid-flight disturbance config via /operator/drone_aero
            op = client.post(
                "/operator/drone_aero",
                json={"enabled": True, "motor_lag_ms": 25.0, "crosswind_n": 0.20, "battery_sag": 0.90},
            )
            assert op.status_code == 200
            aero = op.json()["drone_aero"]
            assert aero["enabled"] is True
            assert aero["motor_lag_ms"] == 25.0
            assert aero["crosswind_n"] == 0.2
            assert aero["battery_sag"] == 0.9
            assert client.post("/operator/drone_aero", json={"crosswind_n": 9.0}).status_code == 400
    finally:
        sim.stop()


def test_quadrotor_motor_lag_first_order_step_response() -> None:
    """First-order motor lag (tau=20 ms) produces smooth exponential rise vs instantaneous step when aero is OFF."""
    assert KITE1_ARENA.is_file()
    sim_lag = MuJoCoRos2Sim(
        KITE1_ARENA,
        world_name="city-sandbox",
        body_name="drone-kite1",
        spawn={"by_body": {"drone-kite1": {"pos": [0.88, -2.52, 0.960], "yaw_rad": math.pi * 0.5}}},
        enable_renderer=False,
        drone_aero_enabled=True,
        drone_ground_effect=False,
        drone_motor_lag_ms=20.0,
    )
    sim_ideal = MuJoCoRos2Sim(
        KITE1_ARENA,
        world_name="city-sandbox",
        body_name="drone-kite1",
        spawn={"by_body": {"drone-kite1": {"pos": [0.88, -2.52, 0.960], "yaw_rad": math.pi * 0.5}}},
        enable_renderer=False,
        drone_aero_enabled=False,
    )
    try:
        now = time.monotonic()
        sim_lag.set_cmd_vel(0.0, 0.0, 0.0, vz=0.40, wall_mono=now)
        sim_ideal.set_cmd_vel(0.0, 0.0, 0.0, vz=0.40, wall_mono=now)

        sim_lag.step_once(now_mono=now)
        sim_ideal.step_once(now_mono=now)
        t1_lag = sum(float(sim_lag.data.ctrl[aid]) for aid in sim_lag.rotor_thrust_act_ids)
        t1_ideal = sum(float(sim_ideal.data.ctrl[aid]) for aid in sim_ideal.rotor_thrust_act_ids)
        # First 2 ms step: alpha = 2 / (20 + 2) = 0.0909 -> lagged thrust is ~9% of ideal step!
        assert 0.05 < (t1_lag / max(t1_ideal, 1e-6)) < 0.16

        # After 10 steps (20 ms = 1*tau), thrust should climb to ~55-75% of commanded hover/climb thrust
        for _ in range(9):
            sim_lag.step_once(now_mono=now)
        t10_lag = sum(float(sim_lag.data.ctrl[aid]) for aid in sim_lag.rotor_thrust_act_ids)
        assert t10_lag > t1_lag * 5.0
        assert t10_lag < t1_ideal * 0.85

        # After 60 more steps (140 ms = 7*tau), thrust reaches full flight authority (> 2.5 N)
        for _ in range(60):
            sim_lag.step_once(now_mono=now)
        t70_lag = sum(float(sim_lag.data.ctrl[aid]) for aid in sim_lag.rotor_thrust_act_ids)
        assert t70_lag > 2.5
    finally:
        sim_lag.stop()
        sim_ideal.stop()


def test_quadrotor_ground_effect_lift_boost_and_clean_touchdown() -> None:
    """Cheeseman-Bennett ground effect boosts near-helipad thrust (>1.05x) yet touchdown still settles cleanly."""
    assert KITE1_ARENA.is_file()
    sim = MuJoCoRos2Sim(
        KITE1_ARENA,
        world_name="city-sandbox",
        body_name="drone-kite1",
        spawn={"by_body": {"drone-kite1": {"pos": [0.88, -2.52, 0.960], "yaw_rad": math.pi * 0.5}}},
        enable_renderer=False,
        drone_aero_enabled=True,
        drone_ground_effect=True,
        drone_motor_lag_ms=20.0,
    )
    try:
        now = time.monotonic()
        # Climb off H1 helipad and record near-ground vs high-AGL Cheeseman-Bennett gain
        sim.set_cmd_vel(0.0, 0.0, 0.0, vz=0.45, wall_mono=now)
        near_gains: list[float] = []
        high_gains: list[float] = []
        for _ in range(700):  # 1.4 s climb
            sim.step_once(now_mono=now)
            tof = sim.read_tof_down()
            gain = sim.drone_aero_state()["last_ground_effect_gain"]
            if tof is not None and tof < 0.07:
                near_gains.append(gain)
            elif tof is not None and tof > 0.25:
                high_gains.append(gain)
        assert near_gains and max(near_gains) > 1.05
        assert high_gains and min(high_gains) < 1.02

        # Hover briefly then descend all the way onto H1 helipad -> must cut rotors cleanly without bouncing
        sim.set_cmd_vel(0.0, 0.0, 0.0, vz=0.0, wall_mono=now)
        for _ in range(150):
            sim.step_once(now_mono=now)
        sim.set_cmd_vel(0.0, 0.0, 0.0, vz=-0.30, wall_mono=now)
        for _ in range(1500):
            sim.step_once(now_mono=now)
            if sim.status()["flight_state"] == "landed":
                break
        st = sim.status()
        assert st["flight_state"] == "landed"
        assert abs(st["base"]["z"] - 0.960) < 0.02
        assert float(abs(sim.data.xfrc_applied).max()) == 0.0
    finally:
        sim.stop()


def test_quadrotor_aerodynamic_drag_opposes_cruise() -> None:
    """Horizontal body + rotor drag applies a real opposing force on xfrc_applied during cruise and zeroes when OFF."""
    assert KITE1_ARENA.is_file()
    sim = MuJoCoRos2Sim(
        KITE1_ARENA,
        world_name="city-sandbox",
        body_name="drone-kite1",
        spawn={"by_body": {"drone-kite1": {"pos": [0.88, -2.52, 0.960], "yaw_rad": math.pi * 0.5}}},
        enable_renderer=False,
        drone_aero_enabled=True,
    )
    try:
        now = time.monotonic()
        # Take off to clear H1 roof
        sim.set_cmd_vel(0.0, 0.0, 0.0, vz=0.45, wall_mono=now)
        for _ in range(550):
            sim.step_once(now_mono=now)
        # Cruise forward (+X body = +Y world since yaw=+pi/2)
        sim.set_cmd_vel(0.55, 0.0, 0.0, vz=0.0, wall_mono=now)
        for _ in range(450):
            sim.step_once(now_mono=now)
        vx_w = float(sim.data.qvel[sim.free_dadr + 0])
        vy_w = float(sim.data.qvel[sim.free_dadr + 1])
        drag = sim.drone_aero_state()["last_drag_force_n"]
        # Drag power (drag · vel) must be strictly negative (opposing motion)
        drag_power = drag[0] * vx_w + drag[1] * vy_w
        assert drag_power < -0.02, f"Expected opposing aero drag, got vel=({vx_w:.3f},{vy_w:.3f}) drag={drag}"
        assert float(abs(sim.data.xfrc_applied[sim.base_body]).max()) > 0.02

        # Turn drone aero OFF mid-cruise -> xfrc_applied must drop immediately to 0.0
        sim.set_drone_aero(enabled=False)
        sim.step_once(now_mono=now)
        assert float(abs(sim.data.xfrc_applied[sim.base_body]).max()) == 0.0
        assert sim.drone_aero_state()["last_drag_force_n"] == [0.0, 0.0, 0.0]
    finally:
        sim.stop()


def test_quadrotor_wind_gust_and_battery_sag_hover_stability() -> None:
    """High-CG quadrotor maintains stable bounded hover under 0.25 N crosswind gust + 0.85x battery sag."""
    assert KITE1_ARENA.is_file()
    sim = MuJoCoRos2Sim(
        KITE1_ARENA,
        world_name="city-sandbox",
        body_name="drone-kite1",
        spawn={"by_body": {"drone-kite1": {"pos": [0.88, -2.52, 0.960], "yaw_rad": math.pi * 0.5}}},
        enable_renderer=False,
        drone_aero_enabled=True,
    )
    try:
        now = time.monotonic()
        sim.set_cmd_vel(0.0, 0.0, 0.0, vz=0.45, wall_mono=now)
        for _ in range(600):
            sim.step_once(now_mono=now)
        sim.set_cmd_vel(0.0, 0.0, 0.0, vz=0.0, wall_mono=now)
        for _ in range(300):
            sim.step_once(now_mono=now)
        ref = sim.status()["base"]

        # Inject 0.25 N lateral wind gust + 0.85x end-of-pack voltage sag
        sim.set_drone_aero(enabled=True, crosswind_n=0.25, battery_sag=0.85)
        for _ in range(1500):  # 3.0 s sustained gust + sag
            sim.step_once(now_mono=now)
        st = sim.status()["base"]
        dz = abs(st["z"] - ref["z"])
        dxy = math.hypot(st["x"] - ref["x"], st["y"] - ref["y"])
        assert dz < 0.12, f"Altitude droop too large under 0.85x battery sag: dz={dz:.4f} m"
        assert dxy < 0.25, f"Lateral drift too large under 0.25 N crosswind: dxy={dxy:.4f} m"
        assert abs(st["x"]) < 2.85 and abs(st["y"]) < 2.85
    finally:
        sim.stop()
