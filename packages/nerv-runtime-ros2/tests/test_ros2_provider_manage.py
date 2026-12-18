"""Unit & read-only integration tests for Ros2Provider.manage()."""
from __future__ import annotations

import json
from pathlib import Path
import pytest

from nerv_runtime_ros2.provider import Ros2Provider


def test_describe_and_scheme_options():
    provider = Ros2Provider()
    desc = provider.manage("describe")
    assert desc["provider"] == "ros2"
    assert {"describe", "environment", "probe_topics", "configure_ros2", "scheme_options"} <= set(desc["operations"])

    opts = provider.manage("scheme_options")
    names = [a["name"] for a in opts["actions"]]
    assert names == ["drive_velocity", "move_relative", "stop_base", "stream_velocity"]
    assert all(a["kind"] == "primitive" for a in opts["actions"])

    kite_opts = provider.manage("scheme_options", {"robot": "drone-kite1"})
    assert [a["name"] for a in kite_opts["actions"]] == [
        "takeoff",
        "land",
        "hover_hold",
        "fly_velocity",
        "fly_relative",
        "stream_velocity",
    ]
    manip_opts = provider.manage("scheme_options", {"robot": "mobile-manipulator-lekiwi"})
    assert [a["name"] for a in manip_opts["actions"]] == [
        "drive_velocity",
        "move_relative",
        "stop_base",
        "stream_velocity",
        "move_joints",
        "move_pose",
        "move_delta",
        "set_gripper",
    ]


def test_environment_is_read_only_and_reports_fields(monkeypatch):
    monkeypatch.setenv("ROS_DOMAIN_ID", "42")
    provider = Ros2Provider()
    env = provider.manage("environment")
    assert env["ok"] is True
    assert env["provider"] == "ros2"
    assert env["ros_domain_id"] == "42"
    assert isinstance(env["rclpy_available"], bool)


def test_configure_ros2_persists_per_body_device_and_validates_inputs(tmp_path):
    provider = Ros2Provider()
    saved = provider.manage(
        "configure_ros2",
        {
            "robot": "mobile-lekiwi",
            "ros_domain_id": 15,
            "topic_prefix": "/lekiwi1",
            "cmd_vel_topic": "/base_controller/cmd_vel",
            "scan_topic": "/scan",
            "odom_topic": "/base_controller/odom",
        },
        home=tmp_path,
    )
    assert saved["ok"] is True
    target = Path(saved["path"])
    assert target == tmp_path / "devices" / "mobile-lekiwi.json"
    disk = json.loads(target.read_text(encoding="utf-8"))
    assert disk["ros_domain_id"] == 15
    assert disk["topic_prefix"] == "/lekiwi1"
    assert disk["cmd_vel_topic"] == "/base_controller/cmd_vel"
    assert disk["provider"] == "ros2"

    # Rejects path traversal, out-of-range domain IDs, invalid topics, and unknown keys.
    with pytest.raises(ValueError):
        provider.manage("configure_ros2", {"robot": "../escape"}, home=tmp_path)
    with pytest.raises(ValueError):
        provider.manage("configure_ros2", {"robot": "mobile-lekiwi", "ros_domain_id": 300}, home=tmp_path)
    with pytest.raises(ValueError):
        provider.manage("configure_ros2", {"robot": "mobile-lekiwi", "scan_topic": "no_leading_slash"}, home=tmp_path)
    with pytest.raises(ValueError):
        provider.manage("configure_ros2", {"robot": "mobile-lekiwi", "unknown_key": 1}, home=tmp_path)
    with pytest.raises(ValueError):
        provider.manage("unsupported_action", {}, home=tmp_path)


def test_probe_topics_is_read_only_and_uses_saved_device_defaults(tmp_path):
    provider = Ros2Provider()
    provider.manage(
        "configure_ros2",
        {
            "robot": "mobile-lekiwi",
            "ros_domain_id": 9,
            "topic_prefix": "/bot1",
            "cmd_vel_topic": "/cmd_vel",
            "scan_topic": "/scan",
            "odom_topic": "/odom",
        },
        home=tmp_path,
    )
    seen_domains = []

    def fake_lister(domain_id):
        seen_domains.append(domain_id)
        return [
            ("/bot1/odom", ["nav_msgs/msg/Odometry"]),
            ("/bot1/scan", ["sensor_msgs/msg/LaserScan"]),
            ("/bot1/front_camera/image_raw", ["sensor_msgs/msg/Image"]),
        ]

    report = provider.manage(
        "probe_topics",
        {"robot": "mobile-lekiwi"},
        home=tmp_path,
        _topic_lister=fake_lister,
    )
    assert seen_domains == [9]
    assert report["ok"] is True
    assert report["read_only"] is True
    assert report["checks"]["odom"]["present"] is True
    assert report["checks"]["scan"]["present"] is True
    assert report["checks"]["camera:front"]["present"] is True
    assert report["checks"]["cmd_vel"]["present"] is False
    assert "/bot1/cmd_vel" in report["missing"]


def test_probe_topics_real_rclpy_graph_when_available(tmp_path):
    provider = Ros2Provider()
    env = provider.manage("environment")
    if not env["rclpy_available"]:
        pytest.skip("rclpy not installed in this environment")
    report = provider.manage(
        "probe_topics",
        {"robot": "mobile-lekiwi", "timeout_s": 0.1},
        home=tmp_path,
    )
    assert report["ok"] is True
    assert report["read_only"] is True
    assert report["rclpy_available"] is True
    assert isinstance(report["topics"], list)
    assert isinstance(report["diagnostics"], list)


def test_create_overlays_saved_device_settings_in_real_mode_only(tmp_path, monkeypatch):
    from nerv_runtime_sdk.contracts import EnvironmentBinding, RobotProfile

    provider = Ros2Provider()
    monkeypatch.setenv("NERV_HOME", str(tmp_path))
    provider.manage(
        "configure_ros2",
        {
            "robot": "mobile-lekiwi",
            "ros_domain_id": 19,
            "topic_prefix": "/lab",
            "cmd_vel_topic": "/custom/cmd_vel",
            "scan_topic": "/custom/scan",
            "odom_topic": "/custom/odom",
        },
        home=tmp_path,
    )
    profile = RobotProfile(id="robot_inst_1", family="mobile_base", label="LeKiwi", configuration={})
    real_binding = EnvironmentBinding(
        id="robot_inst_1:real:",
        profile_id="robot_inst_1",
        mode="real",
        provider="ros2",
        world="",
        configuration={"robot_profile": "mobile-lekiwi", "cmd_vel_topic": "/base_controller/cmd_vel", "odom_topic": "/base_controller/odom"},
    )
    rt_real = provider.create(profile, real_binding)
    assert rt_real.settings["ros_domain_id"] == 19
    assert rt_real.settings["topic_prefix"] == "/lab"
    assert rt_real.settings["cmd_vel_topic"] == "/custom/cmd_vel"
    assert rt_real.settings["scan_topic"] == "/custom/scan"
    assert rt_real.settings["odom_topic"] == "/custom/odom"

    sim_binding = real_binding.model_copy(update={"id": "robot_inst_1:sim:city-sandbox", "mode": "sim", "world": "city-sandbox"})
    rt_sim = provider.create(profile, sim_binding)
    assert rt_sim.settings.get("ros_domain_id") is None
    assert rt_sim.settings["topic_prefix"] == ""
    assert rt_sim.settings["cmd_vel_topic"] == "/base_controller/cmd_vel"

