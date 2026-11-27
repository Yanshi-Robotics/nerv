"""Unit tests for MuJoCoRos2Sim and the NERV SharedWorld HTTP control plane."""
from __future__ import annotations

import math
from pathlib import Path

from fastapi.testclient import TestClient
import numpy as np
import pytest

from nerv_bridge_mujoco_ros2.world_bridge import MuJoCoRos2Sim, build_world_app, pinhole_camera_info_dict

REPO_ROOT = Path(__file__).resolve().parents[3]
ARENA_BASE = REPO_ROOT / "nerv-assets" / "build" / "city-sandbox-lekiwi.xml"
ARENA_FULL = REPO_ROOT / "nerv-assets" / "build" / "city-sandbox-lekiwi-full.xml"


def test_pinhole_camera_info_matches_lekiwi_65deg_fovy():
    info = pinhole_camera_info_dict(640, 480, 65.0, "front_camera_optical_frame")
    expected_f = 240.0 / math.tan(math.radians(32.5))
    assert info["k"][0] == pytest.approx(expected_f, rel=1e-6)
    assert info["k"][4] == pytest.approx(expected_f, rel=1e-6)
    assert info["k"][2] == 320.0 and info["k"][5] == 240.0
    assert info["d"] == [0.0, 0.0, 0.0, 0.0, 0.0]
    assert info["frame_id"] == "front_camera_optical_frame"


def test_velocity_actuator_reset_fix_and_cmd_vel_watchdog():
    sim = MuJoCoRos2Sim(ARENA_BASE, cmd_timeout_s=0.5, enable_renderer=False)
    try:
        # Drive forward for 0.4 s so wheel angles & velocities become significantly non-zero.
        sim.set_cmd_vel(0.22, 0.0, 0.0, wall_mono=100.0)
        for _ in range(200):
            sim.step_once(now_mono=100.1)
        assert abs(sim.odometry.state.x) > 0.05
        assert any(abs(sim.data.qpos[a]) > 0.5 for a in sim.wheel_qadr)

        # Watchdog expiry (> 0.5 s) MUST zero wheel velocity actuators automatically.
        sim.step_once(now_mono=100.6)
        assert sim.active_cmd_vel(now_mono=100.6) == (0.0, 0.0, 0.0)
        for aid in sim.wheel_act_ids:
            assert float(sim.data.ctrl[aid]) == 0.0

        # Reset MUST set ALL velocity actuators to 0.0 (never copy joint angles into velocity ctrl)
        # and restore spawn pose & odometry origin.
        sim.reset()
        for aid in sim.wheel_act_ids:
            assert float(sim.data.ctrl[aid]) == 0.0
        assert sim.odometry.state.x == 0.0 and sim.odometry.state.y == 0.0
        assert sim.data.qpos[sim.free_qadr] == pytest.approx(sim.spawn_pose[0], abs=1e-6)
    finally:
        sim.stop()


def test_lekiwi_full_mixed_velocity_and_position_actuator_reset():
    sim = MuJoCoRos2Sim(ARENA_FULL, body_name="mobile-manipulator-lekiwi", enable_renderer=False)
    try:
        assert len(sim.velocity_actuator_ids) == 3
        assert len(sim.position_actuator_ids) == 6
        sim.reset()
        for aid in sim.velocity_actuator_ids:
            assert float(sim.data.ctrl[aid]) == 0.0
        for aid, qadr in sim.position_actuator_ids.items():
            assert float(sim.data.ctrl[aid]) == pytest.approx(float(sim.data.qpos[qadr]), abs=1e-9)
    finally:
        sim.stop()


def test_cpu_egl_camera_rendering_and_live_traffic_light_and_sign_switching():
    sim = MuJoCoRos2Sim(ARENA_BASE, enable_renderer=True)
    try:
        # Station A: South stop line facing traffic light.
        sim.reset((0.28, -1.50, 0.0, math.pi))
        sim.set_traffic_light_mode("red")
        img_r, _ = sim.render_camera("front_camera")
        sim.set_traffic_light_mode("green")
        img_g, _ = sim.render_camera("front_camera")
        assert img_r.shape == (480, 640, 3) and img_r.dtype == np.uint8
        assert float(np.mean(np.abs(img_r.astype(float) - img_g.astype(float)))) > 0.05

        # Station B: West junction facing switchable road sign.
        sim.reset((-1.50, -0.32, 0.0, math.pi * 0.5))
        sim.set_junction_sign("straight")
        img_s, _ = sim.render_camera("front_camera")
        sim.set_junction_sign("right_turn")
        img_rt, _ = sim.render_camera("front_camera")
        assert float(np.mean(np.abs(img_s.astype(float) - img_rt.astype(float)))) > 0.05

        # Chase camera renders cleanly for humans.
        chase, _ = sim.render_chase()
        assert chase.shape == (480, 640, 3)
    finally:
        sim.stop()


def test_world_bridge_shared_world_http_contract(monkeypatch):
    monkeypatch.setenv("NERV_LAUNCH_TOKEN", "secret-world-token")
    sim = MuJoCoRos2Sim(
        ARENA_BASE,
        world_instance_id="world_city_1",
        roster=[{"robot_instance_id": "robot_lekiwi_1", "spawn": {"x": 0.6, "y": -1.5, "z": 0.0, "yaw": math.pi}}],
        enable_renderer=True,
    )
    app = build_world_app(sim, ["http://localhost:8100"])
    try:
        with TestClient(app) as client:
            h = client.get("/health").json()
            assert h["ok"] is True and h["launch_token"] == "secret-world-token"
            assert h["world"] == "world_city_1"
            assert h["configuration"]["topology_revision"] == 1

            st = client.get("/status").json()
            assert "robot_lekiwi_1" in st["robots"]
            assert st["junction_sign"] == "straight"

            geo = client.get("/operator/geometry").json()
            assert "robot_lekiwi_1" in geo["robots"] and geo["collision_geometry"]

            # Per-robot mounted routes.
            assert client.get("/robots/robot_lekiwi_1/health").status_code == 200
            assert client.get("/robots/robot_lekiwi_1/sensors/front_camera").status_code == 200
            assert client.get("/robots/unknown_robot/health").status_code == 404

            # Operator traffic light & junction sign HTTP control.
            assert client.post("/operator/traffic_light", json={"mode": "green"}).json()["state"] == "green"
            assert client.post("/operator/junction_sign", json={"mode": "right_turn"}).json()["mode"] == "right_turn"
            assert client.post("/operator/traffic_light", json={"mode": "invalid"}).status_code == 400

            # Reset via /control and /reset.
            ctrl = client.get("/control").json()
            reset_res = client.post(
                "/control",
                json={
                    "instance_id": ctrl["instance_id"],
                    "revision": ctrl["revision"],
                    "request_id": "req-1",
                    "command": "reset",
                    "arguments": {},
                },
            ).json()
            assert reset_res["ok"] is True and reset_res["revision"] == 1
            assert client.post("/reset").json()["ok"] is True

            # Topology requires X-Nerv-World-Token.
            assert client.post("/operator/topology", json={"expected_revision": 1, "remove": "robot_lekiwi_1"}).status_code == 403
            headers = {"X-Nerv-World-Token": "secret-world-token"}
            # Capacity 1 rejects adding a 2nd robot while slot 1 is occupied.
            full_res = client.post(
                "/operator/topology",
                json={"expected_revision": 1, "add": {"robot_instance_id": "robot_2"}},
                headers=headers,
            ).json()
            assert full_res["ok"] is False

            # Remove robot_lekiwi_1 then add robot_2 cleanly.
            rm = client.post(
                "/operator/topology",
                json={"expected_revision": 1, "remove": "robot_lekiwi_1"},
                headers=headers,
            ).json()
            assert rm["ok"] is True and rm["topology_revision"] == 2
            add = client.post(
                "/operator/topology",
                json={
                    "expected_revision": 2,
                    "add": {"robot_instance_id": "robot_2", "spawn": {"x": 0.4, "y": -1.5, "z": 0.0, "yaw": math.pi}},
                },
                headers=headers,
            ).json()
            assert add["ok"] is True and add["topology_revision"] == 3
            assert client.get("/robots/robot_2/health").status_code == 200
    finally:
        sim.stop()


def test_empty_shared_world_roster_and_monotonic_reset_clock():
    sim = MuJoCoRos2Sim(
        ARENA_BASE,
        world_instance_id="world_empty_city",
        roster=[],
        enable_renderer=False,
    )
    app = build_world_app(sim, ["http://localhost:8100"])
    try:
        with TestClient(app) as client:
            assert client.get("/robots/ghost_robot/health").status_code == 404
            assert client.get("/status").json()["robots"] == {}
            assert client.get("/operator/geometry").json()["robots"] == {}

        # Advance simulation past red -> green, then reset: time MUST NOT go backwards,
        # while traffic light auto cycle restarts at red!
        for _ in range(5500):  # 11.0 s
            sim.step_once()
        t_before = float(sim.data.time)
        assert t_before >= 10.9
        assert sim.traffic_light.current_state == "green"

        sim.reset()
        assert float(sim.data.time) >= t_before
        assert sim.traffic_light.current_state == "red"
        sim.step_once()
        assert float(sim.data.time) > t_before
    finally:
        sim.stop()


def test_world_app_exposes_declared_body_sensor_aliases():
    sim = MuJoCoRos2Sim(
        ARENA_BASE,
        world_instance_id="world_city_aliases",
        roster=[{"robot_instance_id": "robot_1", "spawn": {"x": 0.6, "y": -1.5, "z": 0.0, "yaw": math.pi}}],
        enable_renderer=False,
    )
    app = build_world_app(
        sim,
        ["http://localhost:8100"],
        body_sensors=[
            {"name": "camera:front", "camera": "front_camera"},
            {"name": "lidar:scan"},
            {"name": "imu:base"},
        ],
    )
    try:
        with TestClient(app) as client:
            offered = set(client.get("/sensors").json()["sensors"])
            assert {"camera:front", "lidar:scan", "imu:base"} <= offered
            assert "camera:front_camera" not in offered
            assert set(client.get("/robots/robot_1/sensors").json()["sensors"]) == offered
    finally:
        sim.stop()


def test_robot_view_and_world_control_traffic_and_sign_without_lock_reentry():
    import threading

    sim = MuJoCoRos2Sim(
        ARENA_BASE,
        world_instance_id="world_city_ctrl",
        roster=[{"robot_instance_id": "robot_1", "spawn": {"x": 0.6, "y": -1.5, "z": 0.0, "yaw": math.pi}}],
        enable_renderer=False,
    )
    notifications: list[tuple[str, str, bool]] = []

    def listener(key: str, value: str) -> None:
        # Prove sim._lock is NOT held during listener notification (prevents rclpy AB-BA deadlock).
        acquired = {"ok": False}

        def probe() -> None:
            got = sim._lock.acquire(blocking=False)
            if got:
                acquired["ok"] = True
                sim._lock.release()

        th = threading.Thread(target=probe)
        th.start()
        th.join(timeout=2.0)
        notifications.append((key, value, acquired["ok"]))

    sim.add_state_listener(listener)
    app = build_world_app(sim, ["http://localhost:8100"])
    try:
        with TestClient(app) as client:
            # Per-robot view alias routes.
            v0 = client.get("/robots/robot_1/view")
            assert v0.status_code == 200 and v0.json()["zoom"] == 1.0
            v1 = client.post("/robots/robot_1/view", json={"zoom": 1.5, "yaw": 25.0, "pitch": -10.0})
            assert v1.status_code == 200 and v1.json()["ok"] is True
            assert client.get("/robots/robot_1/view").json() == {"zoom": 1.5, "yaw": 25.0, "pitch": -10.0}
            assert client.get("/robots/unknown/view").status_code == 404
            assert client.post("/robots/unknown/view", json={"zoom": 1.2}).status_code == 404
            assert client.post("/robots/robot_1/view", json={"zoom": "not-a-number"}).status_code == 400
            assert client.post("/view", json={"pitch": "bad"}).status_code == 400

            # Control descriptor declares set_traffic_light and set_junction_sign + live state.
            # Ground vehicles MUST NOT expose set_drone_aero or receive aerodynamic forces.
            ctrl = client.get("/robots/robot_1/control").json()
            cmds = {c["name"]: c for c in ctrl["commands"]}
            assert {"reset", "set_traffic_light", "set_junction_sign"} <= set(cmds)
            assert "set_drone_aero" not in cmds
            assert "drone_aero" not in ctrl["state"]
            assert "drone_aero" not in sim.status()
            assert sim.model.opt.density == 0.0
            assert sim.model.opt.viscosity == 0.0
            assert client.post("/operator/drone_aero", json={"enabled": True}).status_code == 400
            sim.set_cmd_vel(0.25, 0.0, 0.0)
            for _ in range(25):
                sim.step_once()
            assert float(abs(sim.data.xfrc_applied).max()) == 0.0
            assert cmds["set_traffic_light"]["parameters"]["properties"]["mode"]["enum"] == [
                "auto", "red", "yellow", "green"
            ]
            assert set(cmds["set_junction_sign"]["parameters"]["properties"]["mode"]["enum"]) == {
                "straight", "right_turn"
            }
            assert ctrl["state"]["traffic_light"]["mode"] == "auto"
            assert ctrl["state"]["junction_sign"] == "straight"

            # Invoke set_traffic_light via /robots/{rid}/control.
            tl_res = client.post(
                "/robots/robot_1/control",
                json={
                    "instance_id": ctrl["instance_id"],
                    "revision": ctrl["revision"],
                    "request_id": "req-tl-1",
                    "command": "set_traffic_light",
                    "arguments": {"mode": "green"},
                },
            ).json()
            assert tl_res["ok"] is True and tl_res["revision"] == 1
            assert client.get("/robots/robot_1/control").json()["state"]["traffic_light"] == {
                "mode": "green",
                "state": "green",
            }

            # Invoke set_junction_sign via /robots/{rid}/control.
            sign_res = client.post(
                "/robots/robot_1/control",
                json={
                    "instance_id": ctrl["instance_id"],
                    "revision": 1,
                    "request_id": "req-sign-1",
                    "command": "set_junction_sign",
                    "arguments": {"mode": "right_turn"},
                },
            ).json()
            assert sign_res["ok"] is True and sign_res["revision"] == 2
            assert client.get("/robots/robot_1/control").json()["state"]["junction_sign"] == "right_turn"

            # Idempotent replay must not re-fire state listener.
            replay = client.post(
                "/robots/robot_1/control",
                json={
                    "instance_id": ctrl["instance_id"],
                    "revision": 1,
                    "request_id": "req-sign-1",
                    "command": "set_junction_sign",
                    "arguments": {"mode": "right_turn"},
                },
            ).json()
            assert replay == sign_res
            assert notifications == [
                ("traffic_light_mode", "green", True),
                ("junction_sign", "right_turn", True),
            ]
    finally:
        sim.stop()
