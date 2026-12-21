"""Offline unit tests for Ros2Provider and Protocol 3.1 Ros2Runtime using InMemoryRos2Transport."""
from __future__ import annotations

import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from fastapi.testclient import TestClient
import numpy as np
from PIL import Image
import pytest

from nerv_runtime_ros2 import Ros2Provider
from nerv_runtime_ros2.runtime import Ros2Runtime
from nerv_runtime_ros2.transport import InMemoryRos2Transport
from nerv_runtime_sdk.contracts import EnvironmentBinding, RobotProfile
from nerv_runtime_sdk.control import StopFlag
from nerv_runtime_sdk.node import BodyNode, build_app

TRUTH_KEYS = {"pos", "position", "xyz", "pose", "room", "yaw_world", "world_xy", "truth"}
PKG_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PKG_ROOT.parents[1]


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


def _make_runtime(
    *,
    mode: str = "sim",
    nav2_available: bool = False,
    overrides: dict | None = None,
) -> tuple[Ros2Runtime, InMemoryRos2Transport]:
    transport = InMemoryRos2Transport(nav2_available=nav2_available)
    settings = {
        "use_sim_time": mode == "sim",
        "cmd_vel_topic": "/base_controller/cmd_vel",
        "odom_topic": "/base_controller/odom",
        "scan_topic": "/scan",
        "control_rate_hz": 50.0,
        "hold_still_s": 0.05,
        "hold_settle_s": 0.30,
        "hold_burst_count": 3,
        "hold_burst_interval_s": 0.0,
        "prepare_wait_s": 0.0,
        "supervision_timeout_s": 5.0,
        "max_observation_age_s": 5.0,
        "watchdog_poll_s": 0.01,
        "cancel_timeout_s": 1.0,
        "max_sensor_age_s": 2.0,
        "lidar_brake_margin_m": 0.25,
        "lidar_brake_cone_deg": 60.0,
        **(overrides or {}),
    }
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
        id=f"mobile-lekiwi:{mode}:city-sandbox",
        profile_id="mobile-lekiwi",
        mode=mode,
        provider="ros2",
        world="city-sandbox" if mode == "sim" else "",
        configuration=settings,
    )
    runtime = Ros2Runtime(profile, binding, transport=transport)
    return runtime, transport


def _seed_quiet_odom(transport: InMemoryRos2Transport, x: float = 0.0, y: float = 0.0, yaw: float = 0.0) -> None:
    now = time.monotonic()
    for i in range(4):
        transport.push_odom(x, y, yaw, 0.0, 0.0, 0.0, stamp_s=1.0 + i * 0.03, wall_mono=now)


def test_provider_discovery_imports_no_native_sdk():
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(
            [
                str(REPO_ROOT / "packages" / "nerv-runtime-sdk" / "src"),
                str(PKG_ROOT / "src"),
            ]
        ),
    )
    code = "\n".join(
        [
            "import sys",
            "from nerv_runtime_ros2 import Ros2Provider",
            "m = Ros2Provider().describe()",
            "m.check_protocol()",
            "assert m.id == 'ros2' and m.protocol_major == 3 and m.protocol_minor == 3",
            "for mod in ('rclpy', 'mujoco', 'torch', 'lerobot', 'cv2'):",
            "    assert mod not in sys.modules, mod",
        ]
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=10)
    assert res.returncode == 0, res.stderr


def test_nerv_runtime_cli_discover_and_conformance_check_via_dist_info(tmp_path):
    """Verify pyproject.toml entry point works with nerv_runtime_sdk.worker discover & check."""
    dist_info = tmp_path / "nerv_runtime_ros2-0.9.5.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: nerv-runtime-ros2\nVersion: 0.9.5\n")
    (dist_info / "entry_points.txt").write_text(
        "[nerv.runtime_providers]\nros2 = nerv_runtime_ros2:Ros2Provider\n\n"
        "[console_scripts]\nnerv-world-ros2 = nerv_bridge_mujoco_ros2.world_bridge:main\n"
    )
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(
            [
                str(tmp_path),
                str(PKG_ROOT / "src"),
                str(REPO_ROOT / "packages" / "nerv-runtime-sdk" / "src"),
            ]
        ),
    )
    disc = subprocess.run(
        [sys.executable, "-m", "nerv_runtime_sdk.worker", "discover"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert disc.returncode == 0, disc.stderr
    manifests = json.loads(disc.stdout)
    assert any(m["id"] == "ros2" and m["protocol_major"] == 3 and m["protocol_minor"] == 3 for m in manifests)

    chk = subprocess.run(
        [sys.executable, "-m", "nerv_runtime_sdk.worker", "check", "--provider", "ros2"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert chk.returncode == 0, chk.stderr
    result = json.loads(chk.stdout)
    assert result["checks"]["protocol"] == "passed"
    assert result["checks"]["description_serializable"] == "passed"


@pytest.mark.parametrize(
    "bad_key,bad_val",
    [
        ("supervision_timeout_s", float("nan")),
        ("max_observation_age_s", 0.0),
        ("watchdog_poll_s", -0.1),
        ("max_linear_x_m_s", float("inf")),
        ("jpeg_quality", 0),
        ("hold_burst_count", 0),
        ("supervision_timeout_s", True),
    ],
)
def test_invalid_runtime_configuration_rejected_before_prepare(bad_key, bad_val):
    with pytest.raises(ValueError):
        _make_runtime(overrides={bad_key: bad_val})


def test_observe_jpeg_stream_lidar_summary_and_zero_truth_keys():
    runtime, transport = _make_runtime()
    runtime.prepare()

    pattern = np.zeros((32, 48, 3), dtype=np.uint8)
    pattern[:, :24] = [220, 40, 20]
    pattern[:, 24:] = [15, 180, 250]
    transport.push_camera("camera:front", pattern, stamp_s=1.5)
    ranges = np.full(360, 2.5, dtype=np.float64)
    ranges[0] = 0.55
    ranges[90] = 1.10
    ranges[270] = 0.90
    transport.push_scan(ranges, stamp_s=1.5)
    _seed_quiet_odom(transport, x=0.4, y=-0.2, yaw=0.3)
    transport.push_imu(0.0, 0.0, 0.01, 0.0, 0.0, 9.81, stamp_s=1.5)
    transport.push_joints(["base_left_wheel", "base_back_wheel", "base_right_wheel"], [0.1, 0.2, 0.3], [0.0, 0.0, 0.0], stamp_s=1.5)

    state, images = runtime.observe()
    assert state["prepared"] is True
    assert state["frame_seq"] == 1
    assert len(images) == 1 and images[0][0] == "camera:front"
    assert images[0][1].startswith(b"\xff\xd8\xff"), "observe() must emit native JPEG bytes"
    with Image.open(io.BytesIO(images[0][1])) as img:
        assert img.format == "JPEG"
        decoded = np.array(img)
    assert decoded.shape == pattern.shape
    assert np.mean(np.abs(decoded[:, :20].astype(np.int16) - np.array([220, 40, 20]))) < 15
    assert np.mean(np.abs(decoded[:, 28:].astype(np.int16) - np.array([15, 180, 250]))) < 15

    # Zero ground truth keys anywhere in observation state.
    assert not (_all_keys_recursive(state) & TRUTH_KEYS)
    assert state["lidar"]["front_m"] == 0.55
    assert state["lidar"]["left_m"] == 1.10
    assert state["lidar"]["right_m"] == 0.90
    assert len(state["lidar"]["sectors_12"]) == 12
    assert state["stop_evidence"]["stop_confirmed"] is True

    # JPEG streaming & named sensor snapshots.
    jpg = runtime.sensor_jpeg("camera:front")
    assert jpg is not None and jpg[:2] == b"\xff\xd8"
    assert runtime.stream_jpeg() is not None
    assert runtime.sensor_jpeg("lidar:scan") is None
    assert runtime.supervision_sensors() == ["camera:front"]
    assert runtime.sensor_names() == ["camera:front", "lidar:scan", "imu:base"]


def test_supervision_receipts_monotonic_one_use_and_invalidated_by_cancel():
    runtime, transport = _make_runtime(overrides={"max_observation_age_s": 0.5})
    runtime.prepare()
    transport.push_camera("camera:front", np.zeros((8, 8, 3), dtype=np.uint8), stamp_s=1.0)
    _seed_quiet_odom(transport)

    s1, _ = runtime.observe()
    s2, _ = runtime.observe()
    assert s2["frame_seq"] == s1["frame_seq"] + 1
    assert not runtime.supervise(True)["ok"]
    assert not runtime.supervise(str(s1["frame_seq"]))["ok"]
    assert runtime.supervise(s2["frame_seq"])["ok"]
    assert not runtime.supervise(s1["frame_seq"])["ok"]
    assert not runtime.supervise(s2["frame_seq"])["ok"]

    # Cancel invalidates pending unacknowledged observations.
    s3, _ = runtime.observe()
    cancel_res = runtime.cancel_current("operator_takeover")
    assert cancel_res["stop_confirmed"] is True
    assert not runtime.supervise(s3["frame_seq"])["ok"]

    s4, _ = runtime.observe()
    assert runtime.supervise(s4["frame_seq"])["ok"]


def test_control_schemes_actions_and_conditional_nav2_skill():
    rt_no_nav, _ = _make_runtime(nav2_available=False)
    by_name = {a["name"]: a for a in rt_no_nav.actions()}
    assert by_name["read_state"]["kind"] == "read"
    assert by_name["execution_status"]["kind"] == "read"
    assert by_name["wait_execution"]["kind"] == "read"
    assert by_name["cancel_execution"]["kind"] == "control"
    assert by_name["drive_velocity"]["kind"] == "primitive"
    assert by_name["move_relative"]["kind"] == "primitive"
    assert by_name["stop_base"]["kind"] == "primitive"
    assert "navigate_to_pose" not in by_name

    rt_nav, transport = _make_runtime(nav2_available=True)
    rt_nav.prepare()
    _seed_quiet_odom(transport)
    sim_t = {"t": 1.2}

    def _feed_quiet_on_zero(vx: float, vy: float, wz: float) -> None:
        sim_t["t"] += 0.03
        transport.push_odom(1.0, 0.5, math.pi * 0.5, vx, vy, wz, stamp_s=sim_t["t"])

    transport.on_cmd_vel = _feed_quiet_on_zero
    by_name_nav = {a["name"]: a for a in rt_nav.actions()}
    assert by_name_nav["navigate_to_pose"]["kind"] == "skill"
    rt_nav.set_armed(True)
    res = rt_nav.invoke("navigate_to_pose", x_m=1.0, y_m=0.5, yaw_deg=90.0)
    assert res["ok"] is True and res["data"]["reached"] is True and res["data"]["stop_confirmed"] is True
    assert len(transport.nav2_goals) == 1


def test_drive_velocity_live_lidar_brake_and_directional_selectivity():
    runtime, transport = _make_runtime(overrides={"lidar_brake_margin_m": 0.25, "lidar_brake_cone_deg": 60.0})
    runtime.prepare()
    _seed_quiet_odom(transport)
    runtime.set_armed(True)

    # Obstacle straight ahead at 0.18 m -> forward drive MUST brake immediately with zero forward commands sent!
    ranges = np.full(360, 5.0, dtype=np.float64)
    ranges[0] = 0.18
    transport.push_scan(ranges, stamp_s=1.0)

    res = runtime.invoke("drive_velocity", vx_m_s=0.20, vy_m_s=0.0, wz_rad_s=0.0, duration_s=0.3)
    assert res["ok"] is True
    assert res["data"]["brake_triggered"] is True
    assert res["data"]["reason"] == "lidar_obstacle"
    assert res["data"]["commands_sent"] == 0
    assert res["data"]["stop_confirmed"] is True

    # Same front obstacle, but strafing RIGHT (-Y = 270 deg, clearance 5.0 m) MUST proceed cleanly
    # and confirm post-motion stop from fresh odometry!
    transport.cmd_vel_history.clear()
    sim_state = {"y": 0.0, "t": 2.0}

    def _step_strafe(vx: float, vy: float, wz: float) -> None:
        sim_state["t"] += 0.025
        sim_state["y"] += vy * 0.025
        transport.push_odom(0.0, sim_state["y"], 0.0, vx, vy, wz, stamp_s=sim_state["t"])

    transport.on_cmd_vel = _step_strafe
    res_strafe = runtime.invoke("drive_velocity", vx_m_s=0.0, vy_m_s=-0.20, wz_rad_s=0.0, duration_s=0.12)
    assert res_strafe["ok"] is True
    assert res_strafe["data"]["brake_triggered"] is False
    assert res_strafe["data"]["commands_sent"] >= 1
    assert res_strafe["data"]["stop_confirmed"] is True
    assert any(cmd[2] < -0.15 for cmd in transport.cmd_vel_history)
    # Final burst commands must be exact zero.
    assert transport.cmd_vel_history[-1][1:] == (0.0, 0.0, 0.0)


def test_move_relative_closed_loop_odometry_and_hold_stop_confirmation():
    runtime, transport = _make_runtime(overrides={"control_rate_hz": 50.0, "hold_still_s": 0.04, "hold_settle_s": 0.4})
    runtime.prepare()
    transport.push_scan(np.full(360, 4.0, dtype=np.float64), stamp_s=1.0)

    # Simulate planar kinematics in callback whenever cmd_vel arrives.
    sim_state = {"x": 0.0, "y": 0.0, "yaw": 0.0, "t": 1.0}
    _seed_quiet_odom(transport, 0.0, 0.0, 0.0)

    def _step_odom(vx: float, vy: float, wz: float) -> None:
        dt = 0.02
        sim_state["t"] += dt
        c, s = math.cos(sim_state["yaw"]), math.sin(sim_state["yaw"])
        sim_state["x"] += (c * vx - s * vy) * dt
        sim_state["y"] += (s * vx + c * vy) * dt
        sim_state["yaw"] += wz * dt
        transport.push_odom(
            sim_state["x"],
            sim_state["y"],
            sim_state["yaw"],
            vx,
            vy,
            wz,
            stamp_s=sim_state["t"],
        )

    transport.on_cmd_vel = _step_odom
    runtime.set_armed(True)

    res = runtime.invoke("move_relative", dx_m=0.12, dy_m=-0.08, dyaw_deg=0.0, speed_m_s=0.25, timeout_s=3.0)
    assert res["ok"] is True
    assert res["data"]["reached"] is True
    assert res["data"]["achieved"]["dx_m"] == pytest.approx(0.12, abs=0.03)
    assert res["data"]["achieved"]["dy_m"] == pytest.approx(-0.08, abs=0.03)
    assert res["data"]["stop_confirmed"] is True

    # Hold latches, publishes zero burst, confirms stop, and reports stop_evidence in status().
    hold_res = runtime.hold("operator_estop")
    assert hold_res["held"] is True and hold_res["stop_confirmed"] is True
    assert runtime.status()["stop_evidence"]["stop_confirmed"] is True
    assert runtime.status()["held"] is True

    # Cannot arm while held; must release first.
    with pytest.raises(RuntimeError, match="latched"):
        runtime.set_armed(True)
    assert runtime.release()["held"] is False


def test_hold_does_not_fabricate_stop_confirmed_when_still_moving():
    runtime, transport = _make_runtime(overrides={"hold_still_s": 0.08, "hold_settle_s": 0.12})
    runtime.prepare()
    # Keep feeding moving odometry -> stop MUST remain unconfirmed!
    transport.push_odom(0.0, 0.0, 0.0, 0.25, 0.0, 0.0, stamp_s=1.0)
    res = runtime.hold("emergency")
    assert res["held"] is True
    assert res["stop_confirmed"] is False
    assert res["stop_state"] == "stop_unconfirmed"
    assert runtime.status()["stop_evidence"]["stop_confirmed"] is False


def test_body_node_protocol_31_http_endpoints_and_guards():
    runtime, transport = _make_runtime()
    node = BodyNode(runtime, guidance="LeKiwi test", stop=StopFlag(), armed=False, world="city-sandbox", bus_kind="ros2", require_control=True)
    node.manifest = Ros2Provider().describe().model_dump()
    app = build_app(node, ["http://localhost:8100"])

    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["protocol_major"] == 3 and health["protocol_minor"] == 3
        assert health["supervision_sensors"] == ["camera:front"]
        assert health["armed"] is False

        cfg = client.get("/config").json()
        assert cfg["external_supervision"]["validated"] is True
        assert client.get("/policies").json() == {"policies": []}

        prep = client.post("/prepare").json()
        assert prep["ok"] is True and prep["prepare_state"] == "ready"
        transport.push_camera("camera:front", np.full((16, 24, 3), 120, dtype=np.uint8), stamp_s=1.0)
        _seed_quiet_odom(transport)
        assert client.get("/snapshots/camera:front").status_code == 200

        state, _ = runtime.observe()
        sup = client.post("/supervision", json={"epoch": health["epoch"], "frame_seq": state["frame_seq"]}).json()
        assert sup["ok"] is True

        # Disarmed motion must be refused by BodyNode even with valid control claim.
        claim = client.post(
            "/control/claim",
            json={
                "token": "tok-1",
                "owner": "agent-1",
                "generation": 1,
                "allowed_actions": ["stop_base", "drive_velocity"],
                "max_runtime_s": 10.0,
                "action_budget": 5,
            },
        ).json()
        assert claim["ok"] is True
        refused = node.invoke("stop_base", _nerv_control="tok-1")
        assert refused["ok"] is False and "not armed" in refused["message"]

        # Arm, invoke, then hold via HTTP.
        assert client.post("/config", json={"key": "armed", "value": "true"}).json()["armed"] is True
        ok_res = node.invoke("stop_base", _nerv_control="tok-1")
        assert ok_res["ok"] is True and ok_res["data"]["stop_confirmed"] is True

        hold_resp = client.post("/hold", json={"reason": "operator"}).json()
        assert hold_resp["held"] is True and hold_resp["stop_confirmed"] is True
        assert client.get("/status").json()["stop_evidence"]["stop_confirmed"] is True


def test_watchdog_stops_running_execution_on_supervision_loss():
    runtime, transport = _make_runtime(
        overrides={
            "supervision_timeout_s": 0.08,
            "max_observation_age_s": 0.08,
            "watchdog_poll_s": 0.01,
            "cancel_timeout_s": 0.5,
            "hold_still_s": 0.02,
            "hold_settle_s": 0.05,
        }
    )
    runtime.prepare()
    _seed_quiet_odom(transport)
    runtime.set_armed(True)

    result_box: dict = {}

    def _run():
        result_box["res"] = runtime.invoke(
            "drive_velocity", vx_m_s=0.10, vy_m_s=0.0, wz_rad_s=0.0, duration_s=2.0
        )

    th = threading.Thread(target=_run)
    th.start()
    th.join(timeout=2.0)
    assert not th.is_alive(), "Watchdog should have cancelled drive_velocity well before 2.0 s"
    assert result_box["res"]["ok"] is False
    assert runtime.execution.status()["stop_reason"] == "supervision_lost"
    assert transport.cmd_vel_history[-1][1:] == (0.0, 0.0, 0.0)


def test_nonzero_motion_never_recycles_pre_motion_quiet_window_and_failures_report_ok_false():
    # 1. Pre-motion quiet window MUST be invalidated on non-zero velocity dispatch.
    rt, tr = _make_runtime(overrides={"hold_still_s": 0.05, "hold_settle_s": 0.12})
    rt.prepare()
    _seed_quiet_odom(tr)
    rt.set_armed(True)
    # No post-motion odom arrives -> stop_confirmed MUST be False and ok MUST be False!
    res = rt.invoke("drive_velocity", vx_m_s=0.20, vy_m_s=0.0, wz_rad_s=0.0, duration_s=0.1)
    assert res["ok"] is False
    assert res["data"]["stop_confirmed"] is False
    assert res["data"]["stop_state"] == "stop_unconfirmed"

    # 2. Mid-flight cancellation MUST return ok=False and exit worker without double-waiting hold_settle_s.
    rt2, tr2 = _make_runtime(overrides={"hold_still_s": 0.05, "hold_settle_s": 0.15, "cancel_timeout_s": 1.0})
    rt2.prepare()
    _seed_quiet_odom(tr2)
    rt2.set_armed(True)
    box: dict = {}

    def _run_cancel():
        box["res"] = rt2.invoke("drive_velocity", vx_m_s=0.20, vy_m_s=0.0, wz_rad_s=0.0, duration_s=2.0)

    th = threading.Thread(target=_run_cancel)
    th.start()
    time.sleep(0.05)
    rt2.cancel_current("operator_stop")
    th.join(timeout=2.0)
    assert not th.is_alive()
    assert box["res"]["ok"] is False
    assert box["res"]["data"]["execution_state"] == "stopped"

    # 3. move_relative odometry_lost and timeout MUST return ok=False.
    rt3, tr3 = _make_runtime(overrides={"max_sensor_age_s": 0.06, "hold_settle_s": 0.08})
    rt3.prepare()
    _seed_quiet_odom(tr3)
    rt3.set_armed(True)
    res_lost = rt3.invoke("move_relative", dx_m=0.5, dy_m=0.0, dyaw_deg=0.0, timeout_s=0.2)
    assert res_lost["ok"] is False and res_lost["data"]["reason"] == "odometry_lost"

    rt4, tr4 = _make_runtime(overrides={"hold_still_s": 0.04, "hold_settle_s": 0.15})
    rt4.prepare()
    stop_feed = threading.Event()

    def _feed_stuck():
        t = 1.0
        while not stop_feed.is_set():
            tr4.push_odom(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, stamp_s=t)
            t += 0.02
            time.sleep(0.015)

    ft = threading.Thread(target=_feed_stuck, daemon=True)
    ft.start()
    try:
        time.sleep(0.08)
        rt4.set_armed(True)
        res_to = rt4.invoke("move_relative", dx_m=0.5, dy_m=0.0, dyaw_deg=0.0, timeout_s=0.12)
        assert res_to["ok"] is False and res_to["data"]["reason"] == "timeout"
        assert res_to["data"]["reached"] is False
    finally:
        stop_feed.set()
        ft.join(timeout=1.0)


def test_watchdog_supervision_loss_invalidates_pending_observations():
    runtime, transport = _make_runtime(
        overrides={
            "supervision_timeout_s": 0.14,
            "max_observation_age_s": 0.14,
            "watchdog_poll_s": 0.01,
            "cancel_timeout_s": 0.5,
            "hold_still_s": 0.02,
            "hold_settle_s": 0.05,
        }
    )
    runtime.prepare()
    _seed_quiet_odom(transport)
    runtime.set_armed(True)

    box: dict = {}

    def _run():
        box["res"] = runtime.invoke(
            "drive_velocity", vx_m_s=0.10, vy_m_s=0.0, wz_rad_s=0.0, duration_s=2.0
        )

    th = threading.Thread(target=_run)
    th.start()
    # Observe fresh frame right before watchdog expires (still well within 0.14s age after stop!).
    time.sleep(0.08)
    transport.push_camera("camera:front", np.zeros((8, 8, 3), dtype=np.uint8), stamp_s=2.0)
    pending_state, _ = runtime.observe()
    th.join(timeout=2.0)
    assert not th.is_alive()
    assert box["res"]["ok"] is False
    assert runtime.execution.status()["stop_reason"] == "supervision_lost"
    # Pre-loss pending observation MUST be invalidated even though its capture age is < 0.14 s.
    assert not runtime.supervise(pending_state["frame_seq"])["ok"]


@pytest.mark.parametrize("target_deg,expected_sign", [(180.0, 1), (-180.0, -1)])
def test_move_relative_180_deg_turn_stays_monotonic_without_branch_cut_flip(target_deg, expected_sign):
    runtime, transport = _make_runtime(
        overrides={"control_rate_hz": 50.0, "hold_still_s": 0.04, "hold_settle_s": 0.3}
    )
    runtime.prepare()
    transport.push_scan(np.full(360, 4.0, dtype=np.float64), stamp_s=1.0)
    _seed_quiet_odom(transport, 0.0, 0.0, 0.0)
    sim_state = {"yaw": 0.0, "t": 1.2, "step": 0}
    wz_signs: list[int] = []

    def _step(vx: float, vy: float, wz: float) -> None:
        sim_state["t"] += 0.02
        sim_state["step"] += 1
        if sim_state["step"] == 1:
            # Inject tiny opposite-direction encoder jitter on first tick.
            sim_state["yaw"] -= expected_sign * 0.002
        else:
            sim_state["yaw"] = ((sim_state["yaw"] + wz * 0.02 + math.pi) % (2.0 * math.pi)) - math.pi
        if abs(wz) > 1e-3:
            wz_signs.append(1 if wz > 0 else -1)
        transport.push_odom(0.0, 0.0, sim_state["yaw"], vx, vy, wz, stamp_s=sim_state["t"])

    transport.on_cmd_vel = _step
    runtime.set_armed(True)
    res = runtime.invoke(
        "move_relative", dx_m=0.0, dy_m=0.0, dyaw_deg=target_deg, yaw_rate_rad_s=1.2, timeout_s=5.0
    )
    assert res["ok"] is True, res
    assert res["data"]["reached"] is True
    assert set(wz_signs) == {expected_sign}
    assert res["data"]["achieved"]["dyaw_deg"] == pytest.approx(target_deg, abs=5.0)


def test_dual_camera_supervision_uses_supervision_cameras_and_low_speed_schema_is_valid():
    transport = InMemoryRos2Transport()
    profile = RobotProfile(
        id="mobile-manipulator-lekiwi",
        family="mobile_manipulator",
        label="LeKiwi full",
        configuration={
            "sensors": [
                {"name": "camera:front"},
                {"name": "camera:wrist"},
                {"name": "lidar:scan"},
            ]
        },
    )
    binding = EnvironmentBinding(
        id="mobile-manipulator-lekiwi:sim:city-sandbox",
        profile_id="mobile-manipulator-lekiwi",
        mode="sim",
        provider="ros2",
        world="city-sandbox",
        configuration={
            "cmd_vel_topic": "/base_controller/cmd_vel",
            "odom_topic": "/base_controller/odom",
            "cameras": {
                "camera:front": {"image_topic": "/front_camera/image_raw"},
                "camera:wrist": {"image_topic": "/wrist_camera/image_raw"},
            },
            "supervision_cameras": ["camera:front"],
            "max_sensor_age_s": 2.0,
            "supervision_timeout_s": 1.0,
            "max_observation_age_s": 1.0,
            "max_linear_x_m_s": 0.02,
            "max_linear_y_m_s": 0.02,
            "max_angular_z_rad_s": 0.05,
            "prepare_wait_s": 0.0,
        },
    )
    rt = Ros2Runtime(profile, binding, transport=transport)
    rt.prepare()

    # Low-speed binding MUST still emit valid JSON schema (minimum <= maximum).
    move_schema = next(a["parameters"] for a in rt.actions() if a["name"] == "move_relative")
    assert move_schema["properties"]["speed_m_s"]["minimum"] <= move_schema["properties"]["speed_m_s"]["maximum"]
    assert move_schema["properties"]["yaw_rate_rad_s"]["minimum"] <= move_schema["properties"]["yaw_rate_rad_s"]["maximum"]

    now = time.monotonic()
    # Fresh supervision camera (camera:front) + older non-supervision camera (camera:wrist) -> supervise MUST pass!
    transport.push_camera("camera:front", np.zeros((8, 8, 3), dtype=np.uint8), stamp_s=2.0, wall_mono=now - 0.01)
    transport.push_camera("camera:wrist", np.zeros((8, 8, 3), dtype=np.uint8), stamp_s=0.5, wall_mono=now - 1.5)
    st, imgs = rt.observe()
    assert [n for n, _ in imgs] == ["camera:front", "camera:wrist"]
    assert rt.supervise(st["frame_seq"])["ok"] is True

    # Missing supervision camera (camera:front stale) while camera:wrist is fresh -> supervise MUST fail!
    transport.push_camera("camera:front", np.zeros((8, 8, 3), dtype=np.uint8), stamp_s=0.1, wall_mono=now - 3.0)
    transport.push_camera("camera:wrist", np.zeros((8, 8, 3), dtype=np.uint8), stamp_s=2.1, wall_mono=now - 0.01)
    st2, imgs2 = rt.observe()
    assert [n for n, _ in imgs2] == ["camera:wrist"]
    assert rt.supervise(st2["frame_seq"])["ok"] is False
