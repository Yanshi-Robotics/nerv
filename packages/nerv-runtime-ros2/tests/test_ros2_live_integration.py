"""Live ROS 2 Jazzy + MuJoCo CPU integration tests (isolated ROS_DOMAIN_ID)."""
from __future__ import annotations

import io
import math
import os
from pathlib import Path
import socket
import threading
import time

import numpy as np
from PIL import Image
import pytest

try:
    import rclpy  # noqa: F401

    HAS_RCLPY = True
except ImportError:
    HAS_RCLPY = False

pytestmark = pytest.mark.skipif(not HAS_RCLPY, reason="ROS 2 Jazzy rclpy not on PYTHONPATH")

from nerv_runtime_ros2 import Ros2Provider  # noqa: E402
from nerv_runtime_ros2.runtime import Ros2Runtime  # noqa: E402
from nerv_bridge_mujoco_ros2.world_bridge import MuJoCoRos2Sim, Ros2WorldPublisher  # noqa: E402
from nerv_runtime_sdk.contracts import EnvironmentBinding, RobotProfile  # noqa: E402
from nerv_runtime_sdk.control import StopFlag  # noqa: E402
from nerv_runtime_sdk.node import BodyNode, build_app  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[3]
ARENA_BASE = REPO_ROOT / "nerv-assets" / "build" / "city-sandbox-lekiwi.xml"
TRUTH_KEYS = {"pos", "position", "xyz", "pose", "room", "yaw_world", "world_xy", "truth"}


def _all_keys_recursive(obj) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            found.add(str(k))
            found |= _all_keys_recursive(v)
    elif isinstance(obj, list):
        for item in obj:
            found |= _all_keys_recursive(item)
    return found


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _isolated_domain_id(offset: int, fallback: int) -> int:
    raw = os.environ.get("ROS_DOMAIN_ID", "").strip()
    if raw.isdigit():
        return (int(raw) * 16 + offset) % 101
    return fallback


def test_live_ros2_world_bridge_topics_services_runtime_and_lidar_brake(monkeypatch):
    monkeypatch.setenv("ROS_DOMAIN_ID", str(_isolated_domain_id(0, 89)))
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.setenv("LIBGL_ALWAYS_SOFTWARE", "1")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")

    import rclpy
    from geometry_msgs.msg import Twist
    from nav_msgs.msg import Odometry
    from rclpy.context import Context
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
    from rosgraph_msgs.msg import Clock
    from sensor_msgs.msg import CameraInfo, Image as RosImage, Imu, JointState, LaserScan
    from std_srvs.srv import SetBool, Trigger
    from tf2_msgs.msg import TFMessage

    sim = MuJoCoRos2Sim(
        ARENA_BASE,
        world_name="city-sandbox",
        body_name="mobile-lekiwi",
        cmd_timeout_s=0.4,
        enable_renderer=True,
    )
    bridge = Ros2WorldPublisher(sim, odom_hz=50.0, lidar_hz=10.0, camera_fps=12.0)

    # Probe node in the same isolated ROS_DOMAIN_ID to assert every topic & service contract.
    probe_ctx = Context()
    probe_node = None
    probe_exec = None
    probe_stop = threading.Event()
    probe_thread = None
    runtime: Ros2Runtime | None = None

    received: dict[str, list] = {
        "clock": [],
        "scan": [],
        "image": [],
        "camera_info": [],
        "odom": [],
        "odom_compat": [],
        "tf": [],
        "joints": [],
        "imu": [],
    }
    recv_lock = threading.Lock()

    try:
        sim.start()
        bridge.start()

        rclpy.init(args=None, context=probe_ctx)
        probe_node = rclpy.create_node("test_city_probe", context=probe_ctx)
        qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=10,
            reliability=ReliabilityPolicy.BEST_EFFORT,
            durability=DurabilityPolicy.VOLATILE,
        )
        rel_qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=10,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.VOLATILE,
        )

        def _cap(key: str):
            def _cb(msg):
                with recv_lock:
                    if len(received[key]) < 20:
                        received[key].append(msg)

            return _cb

        probe_node.create_subscription(Clock, "/clock", _cap("clock"), qos)
        probe_node.create_subscription(LaserScan, "/scan", _cap("scan"), qos)
        probe_node.create_subscription(RosImage, "/front_camera/image_raw", _cap("image"), qos)
        probe_node.create_subscription(CameraInfo, "/front_camera/camera_info", _cap("camera_info"), qos)
        probe_node.create_subscription(Odometry, "/base_controller/odom", _cap("odom"), qos)
        probe_node.create_subscription(Odometry, "/odom", _cap("odom_compat"), qos)
        probe_node.create_subscription(TFMessage, "/tf", _cap("tf"), qos)
        probe_node.create_subscription(JointState, "/joint_states", _cap("joints"), qos)
        probe_node.create_subscription(Imu, "/imu/data", _cap("imu"), qos)
        cmd_compat_pub = probe_node.create_publisher(Twist, "/cmd_vel", rel_qos)

        srv_sign = probe_node.create_client(SetBool, "/city/set_junction_sign_right")
        srv_tl = probe_node.create_client(SetBool, "/city/set_traffic_light_green")
        srv_tl_auto = probe_node.create_client(Trigger, "/city/set_traffic_light_auto")
        srv_reset = probe_node.create_client(Trigger, "/city/reset")

        probe_exec = SingleThreadedExecutor(context=probe_ctx)
        probe_exec.add_node(probe_node)

        def _spin_probe():
            while not probe_stop.is_set() and probe_ctx.ok():
                try:
                    probe_exec.spin_once(timeout_sec=0.02)
                except Exception:
                    break

        probe_thread = threading.Thread(target=_spin_probe, daemon=True)
        probe_thread.start()

        # 1. Wait up to 8 s for ALL required ROS 2 topics to deliver live messages.
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            with recv_lock:
                if all(len(v) >= 2 for v in received.values()):
                    break
            time.sleep(0.05)

        with recv_lock:
            missing = [k for k, v in received.items() if len(v) < 1]
            assert not missing, f"Missing ROS 2 messages on topics: {missing}"

            clk_times = [m.clock.sec + m.clock.nanosec * 1e-9 for m in received["clock"]]
            assert clk_times[-1] > clk_times[0], f"/clock did not advance: {clk_times[:5]}"

            scan_msg = received["scan"][-1]
            assert scan_msg.header.frame_id == "laser_frame"
            assert len(scan_msg.ranges) == 450
            finite_rays = [r for r in scan_msg.ranges if math.isfinite(r)]
            assert len(finite_rays) >= 380

            img_msg = received["image"][-1]
            assert img_msg.header.frame_id == "front_camera_optical_frame"
            assert (img_msg.width, img_msg.height, img_msg.encoding) == (640, 480, "rgb8")
            assert len(img_msg.data) == 640 * 480 * 3

            ci_msg = received["camera_info"][-1]
            expected_f = 240.0 / math.tan(math.radians(32.5))
            assert ci_msg.k[0] == pytest.approx(expected_f, rel=1e-4)
            assert ci_msg.k[2] == pytest.approx(319.5) and ci_msg.k[5] == pytest.approx(239.5)
            assert list(ci_msg.d) == [0.0, 0.0, 0.0, 0.0, 0.0]

            odom_msg = received["odom"][-1]
            assert odom_msg.header.frame_id == "odom" and odom_msg.child_frame_id == "base_footprint"

            tf_msg = received["tf"][-1]
            assert tf_msg.transforms[0].header.frame_id == "odom"
            assert tf_msg.transforms[0].child_frame_id == "base_footprint"

            js_msg = received["joints"][-1]
            assert set(js_msg.name) >= {"base_left_wheel", "base_back_wheel", "base_right_wheel"}

            imu_msg = received["imu"][-1]
            assert imu_msg.header.frame_id == "imu_link"

        # 2. Verify ROS 2 services switch junction sign, traffic light, and reset cleanly.
        assert srv_sign.wait_for_service(timeout_sec=3.0)
        fut = srv_sign.call_async(SetBool.Request(data=True))
        t_end = time.monotonic() + 3.0
        while not fut.done() and time.monotonic() < t_end:
            time.sleep(0.02)
        assert fut.done() and fut.result().success and sim.road_sign.mode == "right_turn"

        fut2 = srv_tl.call_async(SetBool.Request(data=True))
        t_end = time.monotonic() + 3.0
        while not fut2.done() and time.monotonic() < t_end:
            time.sleep(0.02)
        assert fut2.done() and fut2.result().success and sim.traffic_light.mode == "green"

        fut3 = srv_tl_auto.call_async(Trigger.Request())
        t_end = time.monotonic() + 3.0
        while not fut3.done() and time.monotonic() < t_end:
            time.sleep(0.02)
        assert fut3.done() and fut3.result().success and sim.traffic_light.mode == "auto"

        # 3. Verify /cmd_vel (Twist) compat topic drives robot and 0.4 s watchdog stops it.
        x_before = float(sim.data.qpos[sim.free_qadr])
        tw = Twist()
        tw.linear.x = 0.22
        for _ in range(8):
            cmd_compat_pub.publish(tw)
            time.sleep(0.05)
        x_after = float(sim.data.qpos[sim.free_qadr])
        assert abs(x_after - x_before) > 0.03, "Robot did not move under /cmd_vel Twist"
        time.sleep(0.6)
        assert sim.active_cmd_vel() == (0.0, 0.0, 0.0)

        fut_rst = srv_reset.call_async(Trigger.Request())
        t_end = time.monotonic() + 3.0
        while not fut_rst.done() and time.monotonic() < t_end:
            time.sleep(0.02)
        assert fut_rst.done() and fut_rst.result().success

        # 4. Connect live Ros2Runtime (real RclpyTransport) and exercise full Protocol 3.1 flow!
        profile = RobotProfile(
            id="mobile-lekiwi",
            family="mobile_base",
            label="LeKiwi mobile base",
            configuration={
                "sensors": [
                    {"name": "camera:front", "camera": "front_camera"},
                    {"name": "lidar:scan"},
                    {"name": "imu:base"},
                ]
            },
        )
        binding = EnvironmentBinding(
            id="mobile-lekiwi:sim:city-sandbox",
            profile_id="mobile-lekiwi",
            mode="sim",
            provider="ros2",
            world="city-sandbox",
            configuration={
                "use_sim_time": True,
                "cmd_vel_topic": "/base_controller/cmd_vel",
                "cmd_vel_type": "twist_stamped",
                "odom_topic": "/base_controller/odom",
                "scan_topic": "/scan",
                "imu_topic": "/imu/data",
                "joint_states_topic": "/joint_states",
                "cameras": {"camera:front": {"image_topic": "/front_camera/image_raw"}},
                "control_rate_hz": 20.0,
                "max_linear_x_m_s": 0.30,
                "max_linear_y_m_s": 0.30,
                "max_angular_z_rad_s": 1.50,
                "default_linear_m_s": 0.20,
                "lidar_brake_margin_m": 0.24,
                "lidar_brake_cone_deg": 50.0,
                "hold_still_s": 0.15,
                "hold_settle_s": 2.5,
                "prepare_wait_s": 4.0,
                "supervision_timeout_s": 20.0,
                "max_observation_age_s": 20.0,
                "watchdog_poll_s": 0.05,
                "cancel_timeout_s": 5.0,
                "max_sensor_age_s": 3.0,
            },
        )
        runtime = Ros2Runtime(profile, binding)
        prep = runtime.prepare()
        assert prep["ok"] is True

        # Wait until live camera + scan + odom are populated.
        obs_deadline = time.monotonic() + 5.0
        state, images = {}, []
        while time.monotonic() < obs_deadline:
            state, images = runtime.observe()
            if images and state.get("lidar") and state.get("odometry"):
                break
            time.sleep(0.05)
        assert len(images) == 1 and images[0][0] == "camera:front"
        decoded_png = np.array(Image.open(io.BytesIO(images[0][1])))
        assert decoded_png.shape == (480, 640, 3)
        assert not (_all_keys_recursive(state) & TRUTH_KEYS)
        assert len(state["lidar"]["sectors_12"]) == 12

        assert runtime.supervise(state["frame_seq"])["ok"] is True
        runtime.set_armed(True)

        # Forward closed-loop move_relative (+0.16 m) on South straight.
        p0 = sim.data.qpos[sim.free_qadr : sim.free_qadr + 2].copy()
        mv = runtime.invoke("move_relative", dx_m=0.16, dy_m=0.0, dyaw_deg=0.0, speed_m_s=0.22, timeout_s=5.0)
        assert mv["ok"] is True, mv
        assert mv["data"]["stop_confirmed"] is True, mv
        p1 = sim.data.qpos[sim.free_qadr : sim.free_qadr + 2].copy()
        assert float(np.linalg.norm(p1 - p0)) > 0.09

        # Live LiDAR brake test: place robot at North construction facing cone 0 (~0.26 m ahead).
        sim.reset((-0.30, 1.50, 0.0, 0.0))
        time.sleep(0.35)  # allow fresh /scan and /odom to arrive
        obs2, _ = runtime.observe()
        assert runtime.supervise(obs2["frame_seq"])["ok"] is True
        brake_res = runtime.invoke("drive_velocity", vx_m_s=0.22, vy_m_s=0.0, wz_rad_s=0.0, duration_s=2.0)
        assert brake_res["ok"] is True
        assert brake_res["data"]["brake_triggered"] is True, brake_res
        assert brake_res["data"]["reason"] == "lidar_obstacle"
        assert brake_res["data"]["stop_confirmed"] is True

        # Hold confirms quiet stop window.
        hold_res = runtime.hold("live_test_estop")
        assert hold_res["held"] is True and hold_res["stop_confirmed"] is True
        assert runtime.status()["stop_evidence"]["stop_confirmed"] is True

        # 5. Live BodyNode HTTP conformance check.
        import uvicorn

        port = _free_port()
        node = BodyNode(
            runtime,
            guidance="Live LeKiwi",
            stop=StopFlag(),
            armed=False,
            world="city-sandbox",
            bus_kind="ros2",
            require_control=True,
        )
        node.manifest = Ros2Provider().describe().model_dump()
        app = build_app(node, ["http://localhost:8100"])
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        srv_thread = threading.Thread(target=server.run, daemon=True)
        srv_thread.start()
        try:
            import urllib.request

            t_http = time.monotonic() + 5.0
            while time.monotonic() < t_http:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1.0) as r:
                        if r.status == 200:
                            break
                except Exception:
                    time.sleep(0.05)

            for resource, req_keys in (
                ("health", {"epoch", "family", "armed", "protocol_major", "supervision_sensors"}),
                ("sensors", {"sensors"}),
                ("config", {"options", "external_supervision"}),
                ("policies", {"policies"}),
                ("status", {"stop_evidence", "held", "prepared"}),
            ):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/{resource}", timeout=3.0) as resp:
                    import json

                    data = json.load(resp)
                assert req_keys <= set(data), f"/{resource} missing {req_keys - set(data)}"
        finally:
            server.should_exit = True
            srv_thread.join(timeout=3.0)
    finally:
        if runtime is not None:
            runtime.close()
        probe_stop.set()
        if probe_thread is not None:
            probe_thread.join(timeout=2.0)
        if probe_exec is not None:
            try:
                probe_exec.shutdown()
            except Exception:
                pass
        if probe_node is not None:
            try:
                probe_node.destroy_node()
            except Exception:
                pass
        if probe_ctx.ok():
            try:
                rclpy.shutdown(context=probe_ctx)
            except Exception:
                pass
        bridge.stop()
        sim.stop()


def test_launcher_multiprocess_shared_world_and_ros2_runtime(tmp_path, monkeypatch):
    """End-to-end Wave 1 + Wave 2 multi-process launch through real NERV Registry & Launcher."""
    import sys

    import httpx

    from nerv import paths
    from nerv.platform.launcher import Launcher
    from nerv.platform.registry import Registry

    monkeypatch.setenv("ROS_DOMAIN_ID", str(_isolated_domain_id(1, 90)))
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.setenv("LIBGL_ALWAYS_SOFTWARE", "1")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    monkeypatch.setenv("NERV_HOME", str(tmp_path / "nerv_home"))
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path / "nerv_home"))
    monkeypatch.setattr(paths, "DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(paths, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(paths, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(paths, "node_coordination_dir", lambda: str(tmp_path / "coord"))

    # Provide temporary dist-info for entry-point discovery and bin/nerv-world-ros2 shim on PATH
    # without installing into the author checkout or mutating the managed validation venv.
    meta_dir = tmp_path / "site_meta"
    dist_info = meta_dir / "nerv_runtime_ros2-1.2.1.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: nerv-runtime-ros2\nVersion: 1.2.1\n")
    (dist_info / "entry_points.txt").write_text(
        "[nerv.runtime_providers]\nros2 = nerv_runtime_ros2:Ros2Provider\n"
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "nerv-world-ros2"
    shim.write_text(
        f"#!{sys.executable}\n"
        "from nerv_bridge_mujoco_ros2.world_bridge import main\n"
        "raise SystemExit(main())\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)

    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(
            [
                str(meta_dir),
                str(REPO_ROOT / "src"),
                str(REPO_ROOT / "packages" / "nerv-runtime-sdk" / "src"),
                str(REPO_ROOT / "packages" / "nerv-runtime-ros2" / "src"),
                str(REPO_ROOT / "packages" / "nerv-bridge-mujoco-ros2" / "src"),
            ]
        ),
    )

    reg = Registry(roots=[str(REPO_ROOT)])
    world_spec = reg.world("city-sandbox")
    body_spec = reg.body("mobile-lekiwi")
    launcher = Launcher(reg)

    try:
        world_handle = launcher.ensure_shared_world(
            world_spec,
            body_spec,
            {
                "world_instance_id": "world_city_mp_test",
                "topology_revision": 1,
                "arena": str(ARENA_BASE),
                "physics": dict(world_spec.physics),
                "roster": [
                    {
                        "robot_instance_id": "robot_lekiwi_mp",
                        "project_id": "proj_mp",
                        "spawn": {"x": 0.6, "y": -1.5, "z": 0.0, "yaw": math.pi},
                    }
                ],
            },
        )
        assert world_handle.alive()
        assert world_handle.meta["ok"] is True

        robot_world_handle = launcher.nodes["world:world_city_mp_test/robot_lekiwi_mp"]
        body_handle = launcher.ensure_runtime(
            body_spec.model_copy(update={"name": "robot_lekiwi_mp"}),
            "sim",
            world_spec.model_copy(update={"name": "world_city_mp_test"}),
            robot_world_handle,
            scene_profile="city-sandbox",
        )
        assert body_handle.alive()
        assert body_handle.meta["protocol_major"] == 3
        assert body_handle.meta["supervision_sensors"] == ["camera:front"]

        # Verify live camera frame crossed OS process boundary over ROS 2 Jazzy DDS!
        deadline = time.monotonic() + 8.0
        snap_resp = None
        while time.monotonic() < deadline:
            snap_resp = httpx.get(body_handle.url + "/snapshots/camera:front", timeout=3.0)
            if snap_resp.status_code == 200 and len(snap_resp.content) > 1000:
                break
            time.sleep(0.1)
        assert snap_resp is not None and snap_resp.status_code == 200
        img = Image.open(io.BytesIO(snap_resp.content))
        assert img.size == (640, 480)

        # Verify /hold across process boundary confirms quiet velocity window via live /base_controller/odom!
        hold_resp = httpx.post(body_handle.url + "/hold", json={"reason": "mp_test"}, timeout=10.0).json()
        assert hold_resp["held"] is True
        assert hold_resp["stop_confirmed"] is True
        st = httpx.get(body_handle.url + "/status", timeout=3.0).json()
        assert st["stop_evidence"]["stop_confirmed"] is True

        # Verify SharedWorld /robots/<rid>/status & /operator/geometry.
        assert httpx.get(robot_world_handle.url + "/status", timeout=3.0).status_code == 200
        assert httpx.get(world_handle.url + "/operator/geometry", timeout=3.0).status_code == 200
    finally:
        launcher.stop_all()
        assert not launcher.nodes


def test_live_ros2_params_atomic_sync_monotonic_reset_clock_and_full_dual_camera(monkeypatch):
    """Verify atomic SetParametersAtomically, service->param sync, monotonic /clock across reset, and wrist_camera."""
    monkeypatch.setenv("ROS_DOMAIN_ID", str(_isolated_domain_id(2, 91)))
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.setenv("LIBGL_ALWAYS_SOFTWARE", "1")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")

    import rclpy
    from rcl_interfaces.msg import Parameter, ParameterType, ParameterValue
    from rcl_interfaces.srv import GetParameters, SetParameters, SetParametersAtomically
    from rclpy.context import Context
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
    from rosgraph_msgs.msg import Clock
    from sensor_msgs.msg import CameraInfo, Image as RosImage
    from std_srvs.srv import SetBool, Trigger

    arena_full = REPO_ROOT / "nerv-assets" / "build" / "city-sandbox-lekiwi-full.xml"
    sim = MuJoCoRos2Sim(arena_full, body_name="mobile-manipulator-lekiwi", enable_renderer=True)
    bridge = Ros2WorldPublisher(sim, odom_hz=50.0, lidar_hz=10.0, camera_fps=12.0)

    ctx = Context()
    node = None
    ex = None
    stop_ev = threading.Event()
    th = None
    clocks: list[float] = []
    wrist_imgs: list = []
    wrist_infos: list = []
    lock = threading.Lock()

    def _call_sync(cli, req, timeout: float = 3.0):
        assert cli.wait_for_service(timeout_sec=timeout), f"{cli.srv_name} unavailable"
        fut = cli.call_async(req)
        deadline = time.monotonic() + timeout
        while not fut.done() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert fut.done(), f"{cli.srv_name} timed out"
        return fut.result()

    try:
        sim.start()
        bridge.start()

        rclpy.init(args=None, context=ctx)
        node = rclpy.create_node("test_params_clock_probe", context=ctx)
        qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=20,
            reliability=ReliabilityPolicy.BEST_EFFORT,
            durability=DurabilityPolicy.VOLATILE,
        )

        def _on_clk(m):
            with lock:
                clocks.append(m.clock.sec + m.clock.nanosec * 1e-9)

        def _on_wrist(m):
            with lock:
                if len(wrist_imgs) < 10:
                    wrist_imgs.append(m)

        def _on_wrist_info(m):
            with lock:
                if len(wrist_infos) < 10:
                    wrist_infos.append(m)

        node.create_subscription(Clock, "/clock", _on_clk, qos)
        node.create_subscription(RosImage, "/wrist_camera/image_raw", _on_wrist, qos)
        node.create_subscription(CameraInfo, "/wrist_camera/camera_info", _on_wrist_info, qos)

        set_atomic_cli = node.create_client(SetParametersAtomically, "/nerv_world_ros2/set_parameters_atomically")
        set_param_cli = node.create_client(SetParameters, "/nerv_world_ros2/set_parameters")
        get_param_cli = node.create_client(GetParameters, "/nerv_world_ros2/get_parameters")
        srv_sign = node.create_client(SetBool, "/city/set_junction_sign_right")
        srv_reset = node.create_client(Trigger, "/city/reset")

        ex = SingleThreadedExecutor(context=ctx)
        ex.add_node(node)

        def _spin():
            while not stop_ev.is_set() and ctx.ok():
                try:
                    ex.spin_once(timeout_sec=0.02)
                except Exception:
                    break

        th = threading.Thread(target=_spin, daemon=True)
        th.start()

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            with lock:
                if clocks and wrist_imgs and wrist_infos:
                    break
            time.sleep(0.05)

        with lock:
            assert wrist_imgs and wrist_infos, "Expected live /wrist_camera/image_raw and camera_info"
            wi = wrist_imgs[-1]
            assert (wi.width, wi.height, wi.encoding) == (640, 480, "rgb8")
            assert wi.header.frame_id == "wrist_camera_optical_frame"
            assert wrist_infos[-1].header.frame_id == "wrist_camera_optical_frame"

        # 1. Partial-invalid SetParametersAtomically MUST NOT mutate traffic_light_mode.
        assert sim.traffic_light.mode == "auto"
        p_good = Parameter(
            name="traffic_light_mode",
            value=ParameterValue(type=ParameterType.PARAMETER_STRING, string_value="green"),
        )
        p_bad = Parameter(
            name="junction_sign",
            value=ParameterValue(type=ParameterType.PARAMETER_STRING, string_value="invalid_sign"),
        )
        atomic_res = _call_sync(set_atomic_cli, SetParametersAtomically.Request(parameters=[p_good, p_bad]))
        assert atomic_res.result.successful is False
        assert sim.traffic_light.mode == "auto"

        # 2. Valid SetParameters mutates junction_sign -> right_turn.
        p_rt = Parameter(
            name="junction_sign",
            value=ParameterValue(type=ParameterType.PARAMETER_STRING, string_value="right_turn"),
        )
        set_res = _call_sync(set_param_cli, SetParameters.Request(parameters=[p_rt]))
        assert set_res.results[0].successful is True
        assert sim.road_sign.mode == "right_turn"

        # 3. /city/set_junction_sign_right(False) MUST keep ROS param junction_sign synchronized!
        srv_res = _call_sync(srv_sign, SetBool.Request(data=False))
        assert srv_res.success is True and sim.road_sign.mode == "straight"
        gp = _call_sync(get_param_cli, GetParameters.Request(names=["junction_sign"]))
        assert gp.values[0].string_value == "straight"

        # 4. /clock MUST remain monotonically non-decreasing across /city/reset!
        time.sleep(0.25)
        with lock:
            t_before = max(clocks)
            clocks.clear()
        rst = _call_sync(srv_reset, Trigger.Request())
        assert rst.success is True
        time.sleep(0.25)
        with lock:
            assert clocks, "Expected /clock ticks after reset"
            assert min(clocks) >= t_before - 1e-6, f"/clock went backwards: {min(clocks)} < {t_before}"
            assert max(clocks) > t_before
    finally:
        stop_ev.set()
        if th is not None:
            th.join(timeout=2.0)
        if ex is not None:
            try:
                ex.shutdown()
            except Exception:
                pass
        if node is not None:
            try:
                node.destroy_node()
            except Exception:
                pass
        if ctx.ok():
            try:
                rclpy.shutdown(context=ctx)
            except Exception:
                pass
        bridge.stop()
        sim.stop()


def test_live_concurrent_stop_and_hold_mid_motion_over_ros2_dds(monkeypatch):
    """Stress-test concurrent /stop + /hold while drive_velocity is actively moving over ROS 2 DDS."""
    from concurrent.futures import ThreadPoolExecutor
    from fastapi.testclient import TestClient

    monkeypatch.setenv("ROS_DOMAIN_ID", str(_isolated_domain_id(3, 92)))
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.setenv("LIBGL_ALWAYS_SOFTWARE", "1")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")

    sim = MuJoCoRos2Sim(ARENA_BASE, cmd_timeout_s=0.5, enable_renderer=False)
    bridge = Ros2WorldPublisher(sim, odom_hz=50.0, lidar_hz=10.0, camera_fps=10.0)
    runtime = Ros2Runtime(
        RobotProfile(id="mobile-lekiwi", family="mobile_base", configuration={"sensors": [{"name": "camera:front"}]}),
        EnvironmentBinding(
            id="mobile-lekiwi:sim:city-sandbox",
            profile_id="mobile-lekiwi",
            mode="sim",
            provider="ros2",
            world="city-sandbox",
            configuration={
                "use_sim_time": True,
                "cmd_vel_topic": "/base_controller/cmd_vel",
                "odom_topic": "/base_controller/odom",
                "scan_topic": "/scan",
                "hold_still_s": 0.15,
                "hold_settle_s": 2.5,
                "prepare_wait_s": 2.0,
                "supervision_timeout_s": 20.0,
                "max_observation_age_s": 20.0,
                "watchdog_poll_s": 0.02,
                "cancel_timeout_s": 5.0,
                "max_sensor_age_s": 2.0,
            },
        ),
    )
    try:
        sim.start()
        bridge.start()
        runtime.prepare()
        time.sleep(0.3)

        node = BodyNode(
            runtime,
            guidance="Live stop stress",
            stop=StopFlag(),
            armed=True,
            world="city-sandbox",
            bus_kind="ros2",
            require_control=False,
        )
        runtime.set_armed(True)
        app = build_app(node, ["http://localhost:8100"])

        drive_box: dict = {}

        def _drive():
            drive_box["res"] = node.invoke(
                "drive_velocity", vx_m_s=0.25, vy_m_s=0.0, wz_rad_s=0.0, duration_s=4.0
            )

        t_drv = threading.Thread(target=_drive)
        t_drv.start()
        time.sleep(0.4)
        assert abs(sim.odometry.state.vx) > 0.12

        with TestClient(app) as client:
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_stop = pool.submit(lambda: client.post("/stop").json())
                f_hold = pool.submit(lambda: client.post("/hold", json={"reason": "concurrent_estop"}).json())
                r_stop = f_stop.result(timeout=10.0)
                r_hold = f_hold.result(timeout=10.0)

        t_drv.join(timeout=5.0)
        assert not t_drv.is_alive()
        assert r_stop["ok"] is True and r_stop["stop_confirmed"] is True
        assert r_hold["ok"] is True and r_hold["held"] is True and r_hold["stop_confirmed"] is True
        assert drive_box["res"]["ok"] is False
    finally:
        runtime.close()
        bridge.stop()
        sim.stop()


def test_live_brain_core_shared_world_and_single_world_end_to_end(tmp_path, monkeypatch):
    """Full NERV Hub + BrainCore + WorldInstances + ControlSchemes (external_vlm) + ExternalExecution e2e."""
    import sys

    from nerv import paths
    from nerv.brain_core.core import BrainCore
    from nerv.platform.hub import Nerv
    from nerv.platform.projects import ProjectService
    from nerv.platform.registry import Registry
    from nerv.platform.session import SessionStore

    monkeypatch.setenv("ROS_DOMAIN_ID", str(_isolated_domain_id(4, 93)))
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.setenv("LIBGL_ALWAYS_SOFTWARE", "1")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    monkeypatch.setenv("NERV_HOME", str(tmp_path / "nerv_home"))
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path / "nerv_home"))
    monkeypatch.setattr(paths, "DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(paths, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(paths, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(paths, "node_coordination_dir", lambda: str(tmp_path / "coord"))

    meta_dir = tmp_path / "site_meta"
    dist_info = meta_dir / "nerv_runtime_ros2-1.2.1.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: nerv-runtime-ros2\nVersion: 1.2.1\n")
    (dist_info / "entry_points.txt").write_text("[nerv.runtime_providers]\nros2 = nerv_runtime_ros2:Ros2Provider\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "nerv-world-ros2"
    shim.write_text(
        f"#!{sys.executable}\nfrom nerv_bridge_mujoco_ros2.world_bridge import main\nraise SystemExit(main())\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(
            [
                str(meta_dir),
                str(REPO_ROOT / "src"),
                str(REPO_ROOT / "packages" / "nerv-runtime-sdk" / "src"),
                str(REPO_ROOT / "packages" / "nerv-runtime-ros2" / "src"),
                str(REPO_ROOT / "packages" / "nerv-bridge-mujoco-ros2" / "src"),
            ]
        ),
    )

    reg = Registry(roots=[str(REPO_ROOT)])
    store = SessionStore(root=str(tmp_path / "sessions"))
    hub = Nerv(registry=reg, store=store)
    projects = ProjectService(hub, root=str(tmp_path / "projects"))
    core = BrainCore(hub, projects, root=str(tmp_path / "agents"))

    try:
        # 1. Single-world lifecycle: hub.new_session + reset_world + world_controls + stop_simulation.
        sess = hub.new_session("operator", "mobile-lekiwi", "city-sandbox", operator_workspace=True)
        sid = sess["id"]
        body_cli = hub.body_client("mobile-lekiwi")
        assert body_cli is not None
        body_cli.approve()
        ready_deadline = time.monotonic() + 5.0
        while time.monotonic() < ready_deadline:
            st0 = body_cli.status()
            if (st0.get("stop_evidence") or {}).get("stop_confirmed") is True:
                break
            time.sleep(0.05)
        assert hub.reset_world(sid)["ok"] is True
        assert hub.world_controls.invoke(sid, "reset", {})["ok"] is True
        body_handle = hub.launcher.nodes["body:mobile-lekiwi"]
        assert hub.stop_simulation(body_handle.name, "city-sandbox", body_handle.meta["epoch"], sid)["ok"] is True

        # 2. SharedWorld + BrainCore + ControlSchemes(external_vlm) + ExternalExecution.
        scheme = hub.schemes.save(
            {
                "name": "LeKiwi External VLM",
                "robot": "mobile-lekiwi",
                "mode": "sim",
                "template": "external_vlm",
                "actions": ["drive_velocity", "move_relative", "stop_base"],
                "max_runtime_s": 60.0,
                "action_budget": 10,
            }
        )
        proj = projects.create(
            {
                "name": "City Sandbox E2E",
                "mode": "sim",
                "robot": "mobile-lekiwi",
                "world": "city-sandbox",
                "execution": "external_vlm",
                "scheme": scheme.id,
                "scheme_revision": scheme.revision,
            }
        )
        pid = proj["id"]
        conn = core.create("Test Agent", [pid], permissions=["observe", "control"])
        token, cid = conn["token"], conn["connection"]["id"]

        w = projects.worlds.create("city-sandbox", "mobile-lekiwi")
        w = projects.worlds.prepare(w)
        assert w["status"] == "ready"

        binding = core.reserve(pid, cid)
        res_rec = projects.resources.bind_world(pid, w["world_instance_id"])
        res_rec = projects.resources.save(dict(res_rec, allow_control=True))
        w = projects.worlds.add_robot(res_rec, {"x": 0.6, "y": -1.5, "z": 0.0, "yaw": math.pi})
        assert w["topology_revision"] == 2
        hub.body_client(binding["robot_instance_id"]).approve()

        run_res = core.invoke(token, "run_start", {"project_id": pid, "request_id": "req-run-1"})
        assert run_res["run"]["status"] == "running"

        deadline = time.monotonic() + 6.0
        obs1 = None
        while time.monotonic() < deadline:
            obs1 = core.invoke(token, "observe", {"project_id": pid})
            if obs1.get("images") and obs1["state"].get("odometry") and obs1["state"].get("lidar"):
                break
            time.sleep(0.1)
        assert obs1 is not None and len(obs1["images"]) == 1

        acq = core.invoke(token, "control_acquire", {"project_id": pid, "receipt_id": obs1["receipt_id"]})
        assert acq["ok"] is True

        obs2 = core.invoke(token, "observe", {"project_id": pid})
        ack = core.invoke(token, "acknowledge", {"project_id": pid, "receipt_id": obs2["receipt_id"]})
        assert ack["ok"] is True

        ts = core.invoke(
            token,
            "task_start",
            {"project_id": pid, "request_id": "req-task-1", "goal": "Drive forward 0.14 m"},
        )
        assert ts["ok"] is True
        tid, tver = ts["data"]["task_id"], ts["data"]["version"]

        act = core.invoke(
            token,
            "action",
            {
                "project_id": pid,
                "request_id": "req-act-1",
                "task_id": tid,
                "version": tver,
                "action": "move_relative",
                "arguments": {"dx_m": 0.14, "dy_m": 0.0, "dyaw_deg": 0.0, "speed_m_s": 0.22},
            },
        )
        assert act["ok"] is True and act["data"]["reached"] is True and act["data"]["stop_confirmed"] is True

        tc = core.invoke(token, "task_cancel", {"project_id": pid, "request_id": "req-cancel-1"})
        assert tc["ok"] is True and tc["stop_confirmed"] is True

        assert core.invoke(token, "run_end", {"project_id": pid, "request_id": "req-end-1"})["ok"] is True
        projects.worlds.remove_robot(projects.resources.for_project(pid))
        assert projects.worlds.stop(w["world_instance_id"])["ok"] is True
    finally:
        core.shutdown()
        hub.launcher.stop_all()
        assert not hub.launcher.nodes


def test_live_lekiwi_full_rgbd_arm_and_stream_velocity(monkeypatch):
    domain_id = _isolated_domain_id(5, 73)
    monkeypatch.setenv("ROS_DOMAIN_ID", str(domain_id))

    from nerv_bridge_mujoco_ros2.world_bridge import MuJoCoRos2Sim, Ros2WorldPublisher
    from nerv_runtime_ros2.runtime import Ros2Runtime
    from nerv_runtime_sdk.contracts import EnvironmentBinding, RobotProfile

    arena_full = REPO_ROOT / "nerv-assets" / "build" / "city-sandbox-lekiwi-full.xml"
    sim = MuJoCoRos2Sim(arena_full, body_name="mobile-manipulator-lekiwi", enable_renderer=True)
    bridge = Ros2WorldPublisher(sim, odom_hz=40.0, lidar_hz=10.0, camera_fps=12.0)

    profile = RobotProfile(
        id="mobile-manipulator-lekiwi",
        family="mobile_manipulator",
        label="LeKiwi Full Live",
        configuration={"sensors": [{"name": "camera:front"}, {"name": "camera:wrist"}, {"name": "lidar:scan"}]},
    )
    binding = EnvironmentBinding(
        id="mobile-manipulator-lekiwi:sim:city-sandbox",
        profile_id="mobile-manipulator-lekiwi",
        mode="sim",
        provider="ros2",
        world="city-sandbox",
        configuration={
            "ros_domain_id": domain_id,
            "use_sim_time": False,
            "cmd_vel_topic": "/base_controller/cmd_vel",
            "odom_topic": "/base_controller/odom",
            "scan_topic": "/scan",
            "joint_states_topic": "/joint_states",
            "arm_command_topic": "/arm_controller/joint_commands",
            "cameras": {
                "camera:front": {
                    "image_topic": "/front_camera/image_raw",
                    "depth_topic": "/front_camera/depth/image_raw",
                    "info_topic": "/front_camera/camera_info",
                },
                "camera:wrist": {
                    "image_topic": "/wrist_camera/image_raw",
                    "depth_topic": "/wrist_camera/depth/image_raw",
                    "info_topic": "/wrist_camera/camera_info",
                },
            },
            "supervision_cameras": ["camera:front"],
            "control_rate_hz": 30.0,
            "hold_still_s": 0.15,
            "hold_max_sample_gap_s": 0.50,
            "hold_settle_s": 1.5,
            "arm_settle_tol_deg": 4.0,
            "arm_stop_vel_tol_rad_s": 0.15,
            "arm_settle_timeout_s": 2.0,
            "prepare_wait_s": 4.0,
        },
    )
    rt = Ros2Runtime(profile, binding)
    try:
        sim.start()
        bridge.start()
        rt.prepare()
        rt.set_armed(True)

        # Wait for live depth + camera_info + joint_states over rclpy.
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if (
                rt._transport.latest_depth("camera:front") is not None
                and rt._transport.latest_depth("camera:wrist") is not None
                and rt._transport.latest_camera_info("camera:front") is not None
                and rt._transport.latest_joints() is not None
                and rt._transport.latest_odom() is not None
            ):
                break
            time.sleep(0.05)

        ci_front = rt._transport.latest_camera_info("camera:front")
        assert ci_front is not None
        assert ci_front.cx == pytest.approx(319.5) and ci_front.cy == pytest.approx(239.5)

        # Live RGB-D deproject_pixel on ground plane (< 5 mm vertical error).
        dep = rt.invoke("deproject_pixel", camera="camera:front", u=319.5, v=360.0)
        assert dep["ok"] is True and dep["data"]["valid"] is True
        assert abs(dep["data"]["z_base"] - 0.0) < 0.005

        # Live 6-axis arm closure over /arm_controller/joint_commands <-> /joint_states.
        mv = rt.invoke("move_joints", targets={"arm_shoulder_pan": 22.0}, duration_s=0.4)
        assert mv["ok"] is True and mv["data"]["stop_confirmed"] is True
        assert mv["data"]["measured_deg"]["arm_shoulder_pan"] == pytest.approx(22.0, abs=4.0)

        sg = rt.invoke("set_gripper", percent=80.0, duration_s=0.4)
        assert sg["ok"] is True and sg["data"]["stop_confirmed"] is True
        assert sg["data"]["gripper_percent"] == pytest.approx(80.0, abs=6.0)

        # Live setpoint + soft preempt over /base_controller/cmd_vel <-> /base_controller/odom.
        sp = rt.setpoint(execution_id="live-sp", seq=1, ttl_ms=500.0, target={"vx": 0.12, "vy": 0.0, "wz": 0.0})
        assert sp["ok"] is True
        time.sleep(0.20)
        pre = rt.preempt(mode="early_stop", reason="live_smoke")
        assert pre["ok"] is True and pre["stop_confirmed"] is True and pre["held"] is False
    finally:
        rt.close()
        bridge.stop()
        sim.stop()


