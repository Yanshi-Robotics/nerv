"""Protocol 3.1 RuntimeProvider for ROS 2 robots (simulation and hardware)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from nerv_runtime_sdk.contracts import (
    PROTOCOL_MAJOR,
    PROTOCOL_MINOR,
    EnvironmentBinding,
    RobotProfile,
    RuntimeManifest,
)

PROVIDER_ID = "ros2"
PROVIDER_VERSION = "0.1.0"

CONFIGURATION_SCHEMA = {
    "type": "object",
    "properties": {
        "use_sim_time": {"type": "boolean"},
        "topic_prefix": {"type": "string"},
        "cmd_vel_topic": {"type": "string"},
        "cmd_vel_type": {"type": "string", "enum": ["twist_stamped", "twist"]},
        "cmd_vel_frame_id": {"type": "string"},
        "odom_topic": {"type": "string"},
        "scan_topic": {"type": "string"},
        "imu_topic": {"type": "string"},
        "joint_states_topic": {"type": "string"},
        "cameras": {"type": "object"},
        "control_rate_hz": {"type": "number", "exclusiveMinimum": 0},
        "max_linear_x_m_s": {"type": "number", "exclusiveMinimum": 0},
        "max_linear_y_m_s": {"type": "number", "exclusiveMinimum": 0},
        "max_angular_z_rad_s": {"type": "number", "exclusiveMinimum": 0},
        "lidar_brake_margin_m": {"type": "number", "minimum": 0},
        "lidar_brake_cone_deg": {"type": "number", "exclusiveMinimum": 0, "maximum": 360},
        "supervision_timeout_s": {"type": "number", "exclusiveMinimum": 0},
        "max_observation_age_s": {"type": "number", "exclusiveMinimum": 0},
        "watchdog_poll_s": {"type": "number", "exclusiveMinimum": 0},
        "cancel_timeout_s": {"type": "number", "exclusiveMinimum": 0},
        "max_sensor_age_s": {"type": "number", "exclusiveMinimum": 0},
        "jpeg_quality": {"type": "integer", "minimum": 1, "maximum": 100},
    },
    "required": ["cmd_vel_topic", "odom_topic"],
}


class Ros2Provider:
    """Metadata-only provider; defers importing rclpy/mujoco until runtime preparation."""

    def describe(self) -> RuntimeManifest:
        package_dir = Path(__file__).parent
        adapter_hashes = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(package_dir.glob("*.py"))
        }
        return RuntimeManifest(
            id=PROVIDER_ID,
            version=PROVIDER_VERSION,
            protocol_major=PROTOCOL_MAJOR,
            protocol_minor=PROTOCOL_MINOR,
            features=[
                "sim",
                "real",
                "named_sensors",
                "managed_execution",
                "bounded_primitives",
                "external_supervision_receipts",
                "lidar_safety_brake",
                "ros2_jazzy",
            ],
            configuration_schema=CONFIGURATION_SCHEMA,
            source={
                "adapter": "nerv-runtime-ros2",
                "ros_distro": os.environ.get("ROS_DISTRO", ""),
                "adapter_sha256": adapter_hashes,
            },
        )

    def create(self, profile: RobotProfile, binding: EnvironmentBinding):
        from .runtime import Ros2Runtime

        return Ros2Runtime(profile, binding)
