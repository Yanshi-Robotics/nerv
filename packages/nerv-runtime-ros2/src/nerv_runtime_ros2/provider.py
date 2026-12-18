"""Protocol 3.1 RuntimeProvider for ROS 2 robots (simulation and hardware)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any
import uuid

from filelock import FileLock
from nerv_runtime_sdk.contracts import (
    PROTOCOL_MAJOR,
    PROTOCOL_MINOR,
    EnvironmentBinding,
    RobotProfile,
    RuntimeManifest,
)

PROVIDER_ID = "ros2"
PROVIDER_VERSION = "1.2.1"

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
        "range_down_topic": {"type": "string"},
        "imu_topic": {"type": "string"},
        "joint_states_topic": {"type": "string"},
        "arm_command_topic": {"type": "string"},
        "cameras": {"type": "object"},
        "control_rate_hz": {"type": "number", "exclusiveMinimum": 0},
        "max_linear_x_m_s": {"type": "number", "exclusiveMinimum": 0},
        "max_linear_y_m_s": {"type": "number", "exclusiveMinimum": 0},
        "max_linear_z_m_s": {"type": "number", "exclusiveMinimum": 0},
        "max_angular_z_rad_s": {"type": "number", "exclusiveMinimum": 0},
        "max_linear_accel_m_s2": {"type": "number", "exclusiveMinimum": 0},
        "max_vertical_accel_m_s2": {"type": "number", "exclusiveMinimum": 0},
        "max_angular_accel_rad_s2": {"type": "number", "exclusiveMinimum": 0},
        "max_altitude_m": {"type": "number", "exclusiveMinimum": 0},
        "xy_geofence_m": {"type": "number", "exclusiveMinimum": 0},
        "default_takeoff_agl_m": {"type": "number", "exclusiveMinimum": 0},
        "min_takeoff_agl_m": {"type": "number", "exclusiveMinimum": 0},
        "max_takeoff_agl_m": {"type": "number", "exclusiveMinimum": 0},
        "hold_vertical_m_s": {"type": "number", "exclusiveMinimum": 0},
        "hold_max_sample_gap_s": {"type": "number", "exclusiveMinimum": 0},
        "arm_max_vel_rad_s": {"type": "number", "exclusiveMinimum": 0},
        "arm_settle_tol_deg": {"type": "number", "exclusiveMinimum": 0},
        "arm_stop_vel_tol_rad_s": {"type": "number", "exclusiveMinimum": 0},
        "arm_settle_timeout_s": {"type": "number", "exclusiveMinimum": 0},
        "arm_default_duration_s": {"type": "number", "exclusiveMinimum": 0},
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
    """Metadata-only provider; defers importing rclpy until runtime preparation."""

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
                "aerial_quadrotor",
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

        effective_binding = binding
        if getattr(binding, "mode", "") == "real":
            raw_cfg = dict(getattr(binding, "configuration", None) or {})
            robot_id = raw_cfg.get("robot_profile") or getattr(binding, "profile_id", "") or getattr(profile, "id", "")
            try:
                safe_robot = self._validate_robot_id(robot_id)
            except ValueError:
                safe_robot = ""
            if safe_robot:
                nerv_home = Path(os.environ.get("NERV_HOME") or (Path.home() / ".nerv")).expanduser()
                device_path = nerv_home / "devices" / f"{safe_robot}.json"
                if device_path.is_file():
                    try:
                        saved = json.loads(device_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        saved = {}
                    if isinstance(saved, dict):
                        override_keys = (
                            "ros_domain_id",
                            "topic_prefix",
                            "cmd_vel_topic",
                            "scan_topic",
                            "range_down_topic",
                            "odom_topic",
                            "imu_topic",
                            "joint_states_topic",
                            "arm_command_topic",
                            "cameras",
                        )
                        merged = dict(raw_cfg)
                        for key in override_keys:
                            if key in saved and saved[key] is not None:
                                merged[key] = saved[key]
                        if hasattr(binding, "model_copy"):
                            effective_binding = binding.model_copy(update={"configuration": merged})
                        else:
                            binding.configuration = merged
        return Ros2Runtime(profile, effective_binding)

    def manage(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
        home: str | Path | None = None,
        *,
        _topic_lister: Any = None,
    ) -> dict[str, Any]:
        """Strictly read-only diagnostics and per-body ROS 2 settings persistence.

        Never creates publishers or sends /cmd_vel commands.
        """
        data = dict(payload or {})
        nerv_home = Path(home or os.environ.get("NERV_HOME") or (Path.home() / ".nerv")).expanduser()

        if action == "describe":
            return {
                "provider": PROVIDER_ID,
                "version": PROVIDER_VERSION,
                "operations": [
                    "describe",
                    "environment",
                    "probe_topics",
                    "configure_ros2",
                    "scheme_options",
                ],
            }

        if action == "scheme_options":
            family = str(data.get("family") or "").strip()
            if not family:
                robot_id = str(data.get("robot") or "").strip().lower()
                if "kite1" in robot_id or "drone" in robot_id:
                    family = "aerial_quadrotor"
                elif "manipulator" in robot_id:
                    family = "mobile_manipulator"
                elif robot_id:
                    family = "mobile"

            if family == "aerial_quadrotor":
                return {
                    "actions": [
                        {
                            "name": "takeoff",
                            "kind": "primitive",
                            "description": "Climb vertically to a bounded height above the pad/surface (AGL) and confirm a quiet 3D hover window.",
                        },
                        {
                            "name": "land",
                            "kind": "primitive",
                            "description": "Descend smoothly onto the surface below using downward ToF feedback and confirm a 3D quiet stop window.",
                        },
                        {
                            "name": "hover_hold",
                            "kind": "primitive",
                            "description": "Publish a zero 3D velocity burst and confirm a measured 3D quiet hover/stop window.",
                        },
                        {
                            "name": "fly_velocity",
                            "kind": "primitive",
                            "description": "Fly with bounded 3D body-frame velocity (vx, vy, vz, wz) respecting the altitude ceiling and XY geofence.",
                        },
                        {
                            "name": "fly_relative",
                            "kind": "primitive",
                            "description": "Execute a closed-loop 3D odometry displacement (dx, dy, dz, dyaw) respecting the altitude ceiling and XY geofence.",
                        },
                        {
                            "name": "stream_velocity",
                            "kind": "primitive",
                            "description": "Run a continuous 20-50 Hz slew-limited 3D velocity setpoint stream bounded by deadman ttl_ms.",
                        },
                    ]
                }

            base_actions = [
                {
                    "name": "drive_velocity",
                    "kind": "primitive",
                    "description": "Drive with bounded body-frame velocity (vx, vy, wz) with live directional LiDAR braking.",
                },
                {
                    "name": "move_relative",
                    "kind": "primitive",
                    "description": "Execute a closed-loop odometry displacement (dx, dy, dyaw) with live LiDAR braking.",
                },
                {
                    "name": "stop_base",
                    "kind": "primitive",
                    "description": "Publish a zero-velocity burst and confirm a measured quiet odometry window.",
                },
                {
                    "name": "stream_velocity",
                    "kind": "primitive",
                    "description": "Run a continuous 20-50 Hz slew-limited velocity setpoint stream bounded by deadman ttl_ms with live LiDAR braking.",
                },
            ]
            if family == "mobile_manipulator":
                base_actions.extend(
                    [
                        {
                            "name": "move_joints",
                            "kind": "primitive",
                            "description": "Move LeKiwi arm joints to target angles in degrees.",
                        },
                        {
                            "name": "move_pose",
                            "kind": "primitive",
                            "description": "Move the LeKiwi end-effector to a base-frame Cartesian pose solved via DLS IK.",
                        },
                        {
                            "name": "move_delta",
                            "kind": "primitive",
                            "description": "Move the LeKiwi end-effector by a base-frame displacement solved via DLS IK.",
                        },
                        {
                            "name": "set_gripper",
                            "kind": "primitive",
                            "description": "Open or close the LeKiwi gripper between 0 (closed) and 100 (open).",
                        },
                    ]
                )
            return {"actions": base_actions}

        if action == "environment":
            return self._manage_environment()

        if action == "probe_topics":
            return self._manage_probe_topics(data, nerv_home, _topic_lister=_topic_lister)

        if action == "configure_ros2":
            return self._manage_configure_ros2(data, nerv_home)

        raise ValueError(f"Unknown ros2 management operation: {action!r}")

    @staticmethod
    def _validate_robot_id(robot: Any) -> str:
        if (
            not isinstance(robot, str)
            or not robot
            or len(robot) > 120
            or robot in {"standard", "display", "last-check", "prerequisites"}
            or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in robot)
        ):
            raise ValueError("Provide a valid robot profile identifier")
        return robot

    @staticmethod
    def _validate_topic(name: str, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError(f"{name} must be a topic string")
        cleaned = value.strip()
        if not cleaned or not cleaned.startswith("/") or any(c.isspace() or ord(c) < 32 for c in cleaned):
            raise ValueError(f"{name} must be a valid ROS 2 topic starting with '/'")
        return cleaned

    @staticmethod
    def _validate_domain_id(value: Any) -> int:
        if isinstance(value, bool):
            raise ValueError("ros_domain_id must be an integer between 0 and 232")
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped.isdigit():
                raise ValueError("ros_domain_id must be an integer between 0 and 232")
            parsed = int(stripped)
        elif isinstance(value, int):
            parsed = value
        else:
            raise ValueError("ros_domain_id must be an integer between 0 and 232")
        if not 0 <= parsed <= 232:
            raise ValueError("ros_domain_id must be between 0 and 232")
        return parsed

    @staticmethod
    def _join_topic(prefix: str, topic: str) -> str:
        clean_prefix = (prefix or "").strip().rstrip("/")
        if not clean_prefix:
            return topic
        if not clean_prefix.startswith("/"):
            clean_prefix = "/" + clean_prefix
        return clean_prefix + (topic if topic.startswith("/") else "/" + topic)

    @staticmethod
    def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _manage_environment(self) -> dict[str, Any]:
        rclpy_available = False
        rclpy_error = ""
        try:
            import rclpy  # noqa: F401
            rclpy_available = True
        except Exception as err:
            rclpy_error = f"{type(err).__name__}: {err}"
        raw_domain = os.environ.get("ROS_DOMAIN_ID", "0").strip() or "0"
        return {
            "ok": True,
            "provider": PROVIDER_ID,
            "version": PROVIDER_VERSION,
            "rclpy_available": rclpy_available,
            "rclpy_error": rclpy_error,
            "ros_distro": os.environ.get("ROS_DISTRO", ""),
            "ros_domain_id": raw_domain,
            "ament_prefix_path": os.environ.get("AMENT_PREFIX_PATH", ""),
        }

    def _manage_probe_topics(
        self,
        data: dict[str, Any],
        nerv_home: Path,
        *,
        _topic_lister: Any = None,
    ) -> dict[str, Any]:
        from .runtime import DEFAULT_SETTINGS

        saved: dict[str, Any] = {}
        robot = data.get("robot")
        if isinstance(robot, str) and robot.strip():
            safe_robot = self._validate_robot_id(robot.strip())
            device_path = nerv_home / "devices" / f"{safe_robot}.json"
            if device_path.is_file():
                try:
                    loaded = json.loads(device_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        saved = loaded
                except (OSError, ValueError):
                    saved = {}

        effective = {**DEFAULT_SETTINGS, **saved, **{k: v for k, v in data.items() if v is not None}}
        prefix = str(effective.get("topic_prefix") or "")
        expected: dict[str, str] = {
            "odom": self._join_topic(prefix, str(effective.get("odom_topic") or "/base_controller/odom")),
            "imu": self._join_topic(prefix, str(effective.get("imu_topic") or "/imu/data")),
            "cmd_vel": self._join_topic(prefix, str(effective.get("cmd_vel_topic") or "/base_controller/cmd_vel")),
        }
        scan_t = str(effective.get("scan_topic") or "").strip()
        if scan_t:
            expected["scan"] = self._join_topic(prefix, scan_t)
        range_t = str(effective.get("range_down_topic") or "").strip()
        if range_t:
            expected["range_down"] = self._join_topic(prefix, range_t)
        cameras = effective.get("cameras")
        if isinstance(cameras, dict):
            for cam_key, cam_cfg in cameras.items():
                if isinstance(cam_cfg, dict) and cam_cfg.get("image_topic"):
                    expected[str(cam_key)] = self._join_topic(prefix, str(cam_cfg["image_topic"]))

        raw_domain = effective.get("ros_domain_id", os.environ.get("ROS_DOMAIN_ID", "0"))
        try:
            domain_id = self._validate_domain_id(raw_domain if str(raw_domain).strip() else 0)
        except ValueError:
            domain_id = 0

        raw_timeout = effective.get("timeout_s", 0.35)
        timeout_s = min(max(float(raw_timeout), 0.05), 2.0) if isinstance(raw_timeout, (int, float)) else 0.35

        found: list[tuple[str, list[str]]] = []
        diagnostics: list[str] = []
        if _topic_lister is not None:
            rclpy_available = True
            found = [(str(name), list(types)) for name, types in _topic_lister(domain_id=domain_id)]
        else:
            try:
                import rclpy
                from rclpy.node import Node
                rclpy_available = True
            except Exception as err:
                return {
                    "ok": False,
                    "read_only": True,
                    "rclpy_available": False,
                    "ros_domain_id": domain_id,
                    "topics": [],
                    "expected": expected,
                    "checks": {k: {"topic": t, "present": False, "types": []} for k, t in expected.items()},
                    "missing": list(expected.values()),
                    "diagnostics": [f"rclpy unavailable: {type(err).__name__}: {err}"],
                }
            ctx = rclpy.Context()
            node = None
            try:
                try:
                    ctx.init(domain_id=domain_id)
                except TypeError:
                    ctx.init()
                node = Node(f"nerv_probe_{uuid.uuid4().hex[:8]}", context=ctx)
                time.sleep(timeout_s)
                found = [(str(name), list(types)) for name, types in node.get_topic_names_and_types()]
            except Exception as err:
                diagnostics.append(f"ROS 2 graph probe failed: {type(err).__name__}: {err}")
                return {
                    "ok": False,
                    "read_only": True,
                    "rclpy_available": rclpy_available,
                    "ros_domain_id": domain_id,
                    "topics": [],
                    "expected": expected,
                    "checks": {k: {"topic": t, "present": False, "types": []} for k, t in expected.items()},
                    "missing": list(expected.values()),
                    "diagnostics": diagnostics,
                }
            finally:
                if node is not None:
                    try:
                        node.destroy_node()
                    except Exception:
                        pass
                try:
                    if ctx.ok():
                        ctx.shutdown()
                except Exception:
                    pass

        topic_map = {name: types for name, types in found}
        checks: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        for label, topic_name in expected.items():
            present = topic_name in topic_map
            checks[label] = {
                "topic": topic_name,
                "present": present,
                "types": list(topic_map.get(topic_name, [])),
            }
            if not present:
                missing.append(topic_name)

        if not found:
            diagnostics.append(
                f"No ROS 2 topics discovered on ROS_DOMAIN_ID={domain_id}. "
                "Verify the robot bring-up launch and domain ID match."
            )
        elif missing:
            diagnostics.append("Missing expected topics: " + ", ".join(missing))
        else:
            diagnostics.append("All expected ROS 2 sensor and control topics are present (read-only check).")

        return {
            "ok": True,
            "read_only": True,
            "rclpy_available": rclpy_available,
            "ros_domain_id": domain_id,
            "topics": [{"name": name, "types": list(types)} for name, types in sorted(found)],
            "expected": expected,
            "checks": checks,
            "missing": missing,
            "diagnostics": diagnostics,
        }

    def _manage_configure_ros2(self, data: dict[str, Any], nerv_home: Path) -> dict[str, Any]:
        robot = self._validate_robot_id(data.get("robot"))
        allowed = {
            "robot",
            "ros_domain_id",
            "topic_prefix",
            "cmd_vel_topic",
            "scan_topic",
            "range_down_topic",
            "odom_topic",
            "imu_topic",
            "joint_states_topic",
            "arm_command_topic",
            "cameras",
        }
        unknown = set(data) - allowed
        if unknown:
            raise ValueError(f"Unsupported ROS 2 configuration fields: {', '.join(sorted(unknown))}")

        updates: dict[str, Any] = {"provider": PROVIDER_ID, "robot": robot}
        if "ros_domain_id" in data and data["ros_domain_id"] is not None:
            updates["ros_domain_id"] = self._validate_domain_id(data["ros_domain_id"])
        if "topic_prefix" in data and data["topic_prefix"] is not None:
            prefix = data["topic_prefix"]
            if not isinstance(prefix, str) or any(c.isspace() or ord(c) < 32 for c in prefix):
                raise ValueError("topic_prefix must be a string without whitespace or control characters")
            updates["topic_prefix"] = prefix.strip()
        for key in ("cmd_vel_topic", "odom_topic", "imu_topic", "joint_states_topic", "arm_command_topic"):
            if key in data and data[key] is not None:
                updates[key] = self._validate_topic(key, data[key])
        for opt_key in ("scan_topic", "range_down_topic"):
            if opt_key in data and data[opt_key] is not None:
                if isinstance(data[opt_key], str) and data[opt_key].strip() == "":
                    updates[opt_key] = ""
                else:
                    updates[opt_key] = self._validate_topic(opt_key, data[opt_key])
        if "cameras" in data and data["cameras"] is not None:
            if not isinstance(data["cameras"], dict):
                raise ValueError("cameras must be a mapping")
            validated_cams: dict[str, dict[str, str]] = {}
            for cam_name, cam_cfg in data["cameras"].items():
                if not isinstance(cam_name, str) or not cam_name.strip() or not isinstance(cam_cfg, dict):
                    raise ValueError("Each camera entry must map a name to an object")
                entry: dict[str, str] = {}
                if "image_topic" in cam_cfg:
                    entry["image_topic"] = self._validate_topic(f"{cam_name}.image_topic", cam_cfg["image_topic"])
                if "depth_topic" in cam_cfg and cam_cfg["depth_topic"]:
                    entry["depth_topic"] = self._validate_topic(f"{cam_name}.depth_topic", cam_cfg["depth_topic"])
                if "info_topic" in cam_cfg and cam_cfg["info_topic"]:
                    entry["info_topic"] = self._validate_topic(f"{cam_name}.info_topic", cam_cfg["info_topic"])
                validated_cams[cam_name.strip()] = entry
            updates["cameras"] = validated_cams

        devices_dir = nerv_home / "devices"
        devices_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = devices_dir / f"{robot}.json"
        with FileLock(str(devices_dir / f"{robot}.lock")):
            existing: dict[str, Any] = {}
            if target.is_file():
                try:
                    loaded = json.loads(target.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        existing = loaded
                except (OSError, ValueError):
                    existing = {}
            merged = {**existing, **updates, "updated_at": time.time()}
            self._atomic_write_json(target, merged)
        return {"ok": True, "robot": robot, "path": str(target), "device": merged}
