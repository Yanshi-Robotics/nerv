"""NERV Protocol 3.1 Runtime for ROS 2 mobile robots (simulation and hardware)."""
from __future__ import annotations

from collections import deque
from contextlib import nullcontext
import io
import math
import threading
import time
from typing import Any
import uuid

import jsonschema
from PIL import Image

from nerv_runtime_sdk.control import DispatchAuthority, ManagedExecutions

from .kinematics import wrap_angle
from .lidar import directional_clearance, summarize_scan
from .stopping import QuietBaseWindow
from .transport import OdomSample, RclpyTransport, Ros2Transport

DEFAULT_SETTINGS: dict[str, Any] = {
    "use_sim_time": False,
    "topic_prefix": "",
    "cmd_vel_topic": "/base_controller/cmd_vel",
    "cmd_vel_type": "twist_stamped",
    "cmd_vel_frame_id": "base_link",
    "odom_topic": "/base_controller/odom",
    "scan_topic": "/scan",
    "range_down_topic": "",
    "imu_topic": "/imu/data",
    "joint_states_topic": "/joint_states",
    "cameras": {
        "camera:front": {
            "image_topic": "/front_camera/image_raw",
            "info_topic": "/front_camera/camera_info",
        }
    },
    "control_rate_hz": 20.0,
    "max_linear_x_m_s": 0.30,
    "max_linear_y_m_s": 0.30,
    "max_linear_z_m_s": 0.45,
    "max_angular_z_rad_s": 1.50,
    "default_linear_m_s": 0.18,
    "default_angular_rad_s": 0.60,
    "max_move_m": 1.50,
    "max_turn_deg": 180.0,
    "max_altitude_m": 2.20,
    "xy_geofence_m": 2.75,
    "default_takeoff_agl_m": 0.50,
    "min_takeoff_agl_m": 0.20,
    "max_takeoff_agl_m": 1.20,
    "min_duration_s": 0.1,
    "max_duration_s": 10.0,
    "pos_tol_m": 0.025,
    "alt_tol_m": 0.04,
    "yaw_tol_rad": 0.04,
    "lidar_brake_margin_m": 0.22,
    "lidar_brake_cone_deg": 60.0,
    "hold_linear_m_s": 0.03,
    "hold_vertical_m_s": 0.06,
    "hold_angular_rad_s": 0.08,
    "hold_still_s": 0.20,
    "hold_settle_s": 2.0,
    "hold_burst_count": 5,
    "hold_burst_interval_s": 0.02,
    "supervision_timeout_s": 20.0,
    "max_observation_age_s": 20.0,
    "watchdog_poll_s": 0.05,
    "cancel_timeout_s": 5.0,
    "max_sensor_age_s": 2.0,
    "prepare_wait_s": 2.0,
    "jpeg_quality": 85,
    "enable_nav2_skill": True,
    "nav2_action_name": "/navigate_to_pose",
}

_POSITIVE_FLOAT_KEYS = (
    "control_rate_hz",
    "max_linear_x_m_s",
    "max_linear_y_m_s",
    "max_linear_z_m_s",
    "max_angular_z_rad_s",
    "default_linear_m_s",
    "default_angular_rad_s",
    "max_move_m",
    "max_turn_deg",
    "max_altitude_m",
    "xy_geofence_m",
    "default_takeoff_agl_m",
    "min_takeoff_agl_m",
    "max_takeoff_agl_m",
    "min_duration_s",
    "max_duration_s",
    "pos_tol_m",
    "alt_tol_m",
    "yaw_tol_rad",
    "lidar_brake_cone_deg",
    "hold_linear_m_s",
    "hold_vertical_m_s",
    "hold_angular_rad_s",
    "hold_still_s",
    "hold_settle_s",
    "supervision_timeout_s",
    "max_observation_age_s",
    "watchdog_poll_s",
    "cancel_timeout_s",
    "max_sensor_age_s",
)


def _require_positive_finite(name: str, value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"runtime configuration requires a finite positive {name}")
    return float(value)


def _require_non_negative_finite(name: str, value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"runtime configuration requires a finite non-negative {name}")
    return float(value)


class Ros2Runtime:
    """Protocol 3.2 ROS 2 runtime supporting BrainCore, AgentGateway, and ControlSchemes."""

    guarded_dispatch = True
    safe_sensor_jpeg = True

    def __init__(
        self,
        profile: Any,
        binding: Any,
        *,
        transport: Ros2Transport | None = None,
    ) -> None:
        self.profile = profile
        self.binding = binding
        self.name = str(profile.id)
        self.family = str(profile.family)
        self.version = "1.2.0"

        raw_cfg = dict(getattr(binding, "configuration", None) or {})
        self.settings: dict[str, Any] = {**DEFAULT_SETTINGS, **raw_cfg}
        ext_sup = dict(self.settings.get("external_supervision") or {})
        if "timeout_s" in ext_sup:
            self.settings["supervision_timeout_s"] = ext_sup["timeout_s"]
        if "max_observation_age_s" in ext_sup:
            self.settings["max_observation_age_s"] = ext_sup["max_observation_age_s"]
        if "poll_s" in ext_sup:
            self.settings["watchdog_poll_s"] = ext_sup["poll_s"]

        for key in _POSITIVE_FLOAT_KEYS:
            self.settings[key] = _require_positive_finite(key, self.settings.get(key))
        self.settings["lidar_brake_margin_m"] = _require_non_negative_finite(
            "lidar_brake_margin_m", self.settings.get("lidar_brake_margin_m")
        )
        self.settings["prepare_wait_s"] = _require_non_negative_finite(
            "prepare_wait_s", self.settings.get("prepare_wait_s")
        )
        self.settings["hold_burst_interval_s"] = _require_non_negative_finite(
            "hold_burst_interval_s", self.settings.get("hold_burst_interval_s")
        )
        if self.settings["min_duration_s"] > self.settings["max_duration_s"]:
            raise ValueError("min_duration_s cannot exceed max_duration_s")
        burst_count = self.settings.get("hold_burst_count")
        if type(burst_count) is not int or burst_count < 1:
            raise ValueError("hold_burst_count must be a positive integer")
        jpeg_q = self.settings.get("jpeg_quality")
        if type(jpeg_q) is not int or not 1 <= jpeg_q <= 100:
            raise ValueError("jpeg_quality must be an integer between 1 and 100")

        cameras_cfg = self.settings.get("cameras") or {}
        if not isinstance(cameras_cfg, dict):
            raise ValueError("cameras configuration must be a mapping")
        self._camera_names: list[str] = [str(k) for k in cameras_cfg]
        if not self._camera_names:
            self._camera_names = ["camera:front"]
            self.settings["cameras"] = {
                "camera:front": {
                    "image_topic": "/front_camera/image_raw",
                    "info_topic": "/front_camera/camera_info",
                }
            }

        raw_sup_cams = self.settings.get("supervision_cameras")
        if raw_sup_cams:
            self._supervision_cameras = [str(c) for c in raw_sup_cams if str(c) in self._camera_names]
            if not self._supervision_cameras:
                raise ValueError("supervision_cameras must reference configured camera sensors")
        else:
            self._supervision_cameras = list(self._camera_names)

        self._declared_sensors: list[str] = []
        profile_cfg = getattr(profile, "configuration", None) or {}
        for item in profile_cfg.get("sensors") or []:
            sname = item.get("name") if isinstance(item, dict) else str(item)
            if sname:
                self._declared_sensors.append(str(sname))
        self._is_aerial = self.family == "aerial_quadrotor"
        if not self._declared_sensors:
            if self._is_aerial:
                self._declared_sensors = [*self._camera_names, "range:down", "imu:base", "flow:down"]
            else:
                self._declared_sensors = [*self._camera_names, "lidar:scan", "imu:base"]

        self.dispatch = DispatchAuthority()
        self.execution = ManagedExecutions(
            self.dispatch,
            supervision_timeout_s=float(self.settings["supervision_timeout_s"]),
            cancel_timeout_s=float(self.settings["cancel_timeout_s"]),
            poll_s=float(self.settings["watchdog_poll_s"]),
        )
        self.execution.on_stop = self._on_execution_stop

        self._stop_window = QuietBaseWindow(
            linear_limit_m_s=float(self.settings["hold_linear_m_s"]),
            vertical_limit_m_s=float(self.settings["hold_vertical_m_s"]),
            angular_limit_rad_s=float(self.settings["hold_angular_rad_s"]),
            duration_s=float(self.settings["hold_still_s"]),
            max_age_s=max(float(self.settings["max_sensor_age_s"]), float(self.settings["hold_still_s"]) * 2.0),
        )

        safe_node_suffix = "".join(c if c.isalnum() or c == "_" else "_" for c in self.name)[:40]
        self._transport: Ros2Transport = transport or RclpyTransport(
            self.settings, node_name=f"nerv_rt_{safe_node_suffix}_{uuid.uuid4().hex[:6]}"
        )

        self._lifecycle = threading.RLock()
        self._cmd_lock = threading.RLock()
        self._frames = threading.RLock()
        self._instance = uuid.uuid4().hex
        self._prepared = False
        self._preparation: dict[str, Any] = {}
        self._hold_reason = ""
        self._zero_bursts = 0

        self._sequence = 0
        self._last_acknowledged_sequence = 0
        self._observation_generation = 0
        self._observations: deque[tuple[int, float]] = deque(maxlen=128)
        self._supervision_deadline: float | None = None
        self._last_action: dict[str, Any] | None = None

    @property
    def held(self) -> bool:
        return self.dispatch.held

    def _on_odom(self, sample: OdomSample) -> None:
        if self._is_aerial:
            self._stop_window.update(
                sample.stamp_s,
                sample.vx,
                sample.vy,
                sample.wz,
                vz_m_s=sample.vz,
                x_m=sample.x,
                y_m=sample.y,
                z_m=sample.z,
                yaw_rad=sample.yaw,
                wall_mono=sample.wall_mono,
            )
        else:
            self._stop_window.update(
                sample.stamp_s,
                sample.vx,
                sample.vy,
                sample.wz,
                x_m=sample.x,
                y_m=sample.y,
                yaw_rad=sample.yaw,
                wall_mono=sample.wall_mono,
            )

    def _invalidate_observations(self) -> None:
        with self._frames:
            self._observation_generation += 1
            self._observations.clear()
            self._last_acknowledged_sequence = self._sequence
            self._supervision_deadline = None

    def _on_execution_stop(self) -> None:
        if self.execution._state.get("stop_reason"):
            self._invalidate_observations()
        self._zero_velocity_burst()

    def prepare(self) -> dict[str, Any]:
        with self._lifecycle:
            if self.held:
                raise RuntimeError("release the emergency stop before preparing")
            info = self._transport.start(on_odom=self._on_odom)
            deadline = time.monotonic() + float(self.settings["prepare_wait_s"])
            while time.monotonic() < deadline:
                cams_ready = all(
                    self._transport.latest_camera(cam) is not None for cam in self._supervision_cameras
                )
                if cams_ready and self._transport.latest_odom() is not None:
                    break
                time.sleep(0.05)
            odom = self._transport.latest_odom()
            if odom is not None:
                self._on_odom(odom)
            self._prepared = True
            self._preparation = {
                **info,
                "prepared_at": time.time(),
                "cameras_seen": [
                    cam for cam in self._camera_names if self._transport.latest_camera(cam) is not None
                ],
                "odom_seen": odom is not None,
                "scan_seen": self._transport.latest_scan() is not None,
            }
            return {"ok": True, "prepared": True, "preparation": dict(self._preparation)}

    def set_armed(self, enabled: bool) -> None:
        if enabled and not self._prepared:
            raise RuntimeError("prepare the runtime before enabling control")
        self.dispatch.enable(enabled)
        if not enabled and self._transport.is_connected():
            self._zero_velocity_burst()

    def sensor_names(self) -> list[str]:
        return list(self._declared_sensors)

    def supervision_sensors(self) -> list[str]:
        return list(self._supervision_cameras)

    def external_supervision_config(self) -> dict[str, Any]:
        timeout = _require_positive_finite(
            "supervision_timeout_s", self.settings.get("supervision_timeout_s")
        )
        max_age = _require_positive_finite(
            "max_observation_age_s", self.settings.get("max_observation_age_s")
        )
        poll_s = _require_positive_finite("watchdog_poll_s", self.settings.get("watchdog_poll_s"))
        mode = getattr(self.binding, "mode", "real")
        return {
            "validated": True,
            "validation_scope": "simulation_software" if mode == "sim" else "adapter_software",
            "hardware_acceptance": "unverified",
            "timeout_s": timeout,
            "max_observation_age_s": min(max_age, timeout),
            "poll_s": poll_s,
            "source": "registered_runtime_binding",
            "acknowledgement": "fresh_monotonic_sensor_receipt",
            "stop_behavior": "revoke_dispatch_zero_velocity_burst_and_confirm_quiet_window",
        }

    def supervise(self, frame_seq: Any) -> dict[str, Any]:
        cfg = self.external_supervision_config()
        max_age = cfg["max_observation_age_s"]
        timeout = cfg["timeout_s"]
        with self._frames:
            if type(frame_seq) is not int or frame_seq <= self._last_acknowledged_sequence:
                return {"ok": False, "message": "supervision requires a new observation receipt"}
            receipt = next((stamp for seq, stamp in self._observations if seq == frame_seq), None)
            if receipt is None or not (0.0 <= time.monotonic() - receipt <= max_age):
                return {"ok": False, "message": "supervision requires a recent observation receipt"}
            self._last_acknowledged_sequence = frame_seq
            self._supervision_deadline = time.monotonic() + timeout
        # Release _frames before calling execution.supervise() to keep runtime lock order acyclic
        # (never _frames -> execution._lock while _on_execution_stop may acquire _frames).
        self.execution.supervise()
        return {"ok": True, "frame_seq": frame_seq, "meaning": "client_confirmed_processing"}

    def _encode_png(self, rgb: Any) -> bytes:
        buf = io.BytesIO()
        Image.fromarray(rgb, mode="RGB").save(buf, format="PNG")
        return buf.getvalue()

    def _encode_jpeg(self, rgb: Any) -> bytes:
        buf = io.BytesIO()
        Image.fromarray(rgb, mode="RGB").save(
            buf, format="JPEG", quality=int(self.settings["jpeg_quality"])
        )
        return buf.getvalue()

    def observe(self) -> tuple[dict[str, Any], list[tuple[str, bytes]]]:
        with self._frames:
            generation = self._observation_generation

        now_mono = time.monotonic()
        max_age = float(self.settings["max_sensor_age_s"])
        images: list[tuple[str, bytes]] = []
        sensor_errors: dict[str, str] = {}
        sensor_age_s: dict[str, float] = {}
        oldest_sup_cam_mono: float | None = None

        for cam_name in self._camera_names:
            frame = self._transport.latest_camera(cam_name)
            if frame is None:
                sensor_errors[cam_name] = "no frame received"
                continue
            age = max(0.0, now_mono - frame.wall_mono)
            sensor_age_s[cam_name] = round(age, 4)
            if age > max_age:
                sensor_errors[cam_name] = f"stale frame ({age:.3f}s > {max_age:.3f}s)"
                continue
            if cam_name in self._supervision_cameras:
                oldest_sup_cam_mono = (
                    frame.wall_mono
                    if oldest_sup_cam_mono is None
                    else min(oldest_sup_cam_mono, frame.wall_mono)
                )
            images.append((cam_name, self._encode_jpeg(frame.rgb)))

        lidar_summary: dict[str, Any] | None = None
        scan = self._transport.latest_scan()
        if scan is not None:
            age = max(0.0, now_mono - scan.wall_mono)
            sensor_age_s["lidar:scan"] = round(age, 4)
            if age <= max_age:
                lidar_summary = {
                    **summarize_scan(
                        scan.ranges,
                        scan.angle_min,
                        scan.angle_increment,
                        scan.range_min,
                        scan.range_max,
                    ),
                    "stamp_s": round(scan.stamp_s, 4),
                    "age_s": round(age, 4),
                }
            else:
                sensor_errors["lidar:scan"] = f"stale scan ({age:.3f}s > {max_age:.3f}s)"

        odom_state: dict[str, Any] | None = None
        odom = self._transport.latest_odom()
        if odom is not None:
            age = max(0.0, now_mono - odom.wall_mono)
            sensor_age_s["odometry"] = round(age, 4)
            if age <= max_age:
                # Strictly relative onboard odometry; zero world-frame truth keys.
                odom_state = {
                    "delta_x_m": round(odom.x, 4),
                    "delta_y_m": round(odom.y, 4),
                    "delta_yaw_rad": round(odom.yaw, 4),
                    "linear_vx_m_s": round(odom.vx, 4),
                    "linear_vy_m_s": round(odom.vy, 4),
                    "angular_wz_rad_s": round(odom.wz, 4),
                    "stamp_s": round(odom.stamp_s, 4),
                    "age_s": round(age, 4),
                }
                if self._is_aerial or odom.z != 0.0 or odom.vz != 0.0:
                    odom_state["delta_z_m"] = round(odom.z, 4)
                    odom_state["linear_vz_m_s"] = round(odom.vz, 4)
            else:
                sensor_errors["odometry"] = f"stale odometry ({age:.3f}s > {max_age:.3f}s)"

        range_down_state: dict[str, Any] | None = None
        rng = self._transport.latest_range_down()
        if rng is not None:
            age = max(0.0, now_mono - rng.wall_mono)
            sensor_age_s["range:down"] = round(age, 4)
            if age <= max_age:
                finite_rng = math.isfinite(rng.range_m)
                range_down_state = {
                    "range_m": round(rng.range_m, 4) if finite_rng else None,
                    "out_of_range": not finite_rng,
                    "min_range_m": round(rng.min_range_m, 4),
                    "max_range_m": round(rng.max_range_m, 4),
                    "stamp_s": round(rng.stamp_s, 4),
                    "age_s": round(age, 4),
                }
            else:
                sensor_errors["range:down"] = f"stale rangefinder ({age:.3f}s > {max_age:.3f}s)"

        imu_state: dict[str, Any] | None = None
        imu = self._transport.latest_imu()
        if imu is not None:
            age = max(0.0, now_mono - imu.wall_mono)
            sensor_age_s["imu:base"] = round(age, 4)
            if age <= max_age:
                imu_state = {
                    "angular_velocity_rad_s": [round(imu.wx, 4), round(imu.wy, 4), round(imu.wz, 4)],
                    "linear_acceleration_m_s2": [round(imu.ax, 4), round(imu.ay, 4), round(imu.az, 4)],
                    "stamp_s": round(imu.stamp_s, 4),
                    "age_s": round(age, 4),
                }

        joint_state: dict[str, Any] | None = None
        joints = self._transport.latest_joints()
        if joints is not None:
            age = max(0.0, now_mono - joints.wall_mono)
            if age <= max_age:
                joint_state = {
                    "names": list(joints.names),
                    "positions_rad": [round(v, 4) for v in joints.positions],
                    "velocities_rad_s": [round(v, 4) for v in joints.velocities],
                    "stamp_s": round(joints.stamp_s, 4),
                    "age_s": round(age, 4),
                }

        with self._frames:
            if generation != self._observation_generation:
                raise RuntimeError("Observation was superseded by a stop; acquire a new frame")
            self._sequence += 1
            sequence = self._sequence
            captured_names = {name for name, _ in images}
            if set(self._supervision_cameras) <= captured_names and oldest_sup_cam_mono is not None:
                self._observations.append((sequence, oldest_sup_cam_mono))

        state: dict[str, Any] = {
            "prepared": self._prepared,
            "frame_seq": sequence,
            "instance_id": self._instance,
            "observed_at": time.time(),
            "sensor_age_s": sensor_age_s,
            "odometry": odom_state,
            "lidar": lidar_summary,
            "imu": imu_state,
            "joint_states": joint_state,
            "execution": self.execution.status(),
            "stop_evidence": self._stop_window.snapshot(),
        }
        if range_down_state is not None:
            state["range_down"] = range_down_state
        if self._is_aerial and odom_state is not None:
            state["optical_flow"] = {
                "vx_m_s": odom_state["linear_vx_m_s"],
                "vy_m_s": odom_state["linear_vy_m_s"],
                "agl_m": range_down_state["range_m"] if range_down_state is not None else None,
            }
        if sensor_errors:
            state["sensor_errors"] = sensor_errors
        return state, images

    def sensor_jpeg(self, sensor_id: str) -> bytes | None:
        if sensor_id not in self._camera_names:
            return None
        frame = self._transport.latest_camera(sensor_id)
        if frame is None:
            return None
        if time.monotonic() - frame.wall_mono > float(self.settings["max_sensor_age_s"]):
            return None
        return self._encode_jpeg(frame.rgb)

    def stream_jpeg(self) -> bytes | None:
        return self.sensor_jpeg(self._camera_names[0]) if self._camera_names else None

    def actions(self) -> list[dict[str, Any]]:
        max_vx = float(self.settings["max_linear_x_m_s"])
        max_vy = float(self.settings["max_linear_y_m_s"])
        max_vz = float(self.settings["max_linear_z_m_s"])
        max_wz = float(self.settings["max_angular_z_rad_s"])
        min_dur = float(self.settings["min_duration_s"])
        max_dur = float(self.settings["max_duration_s"])
        max_move = float(self.settings["max_move_m"])
        max_turn = float(self.settings["max_turn_deg"])
        max_wait = float(self.settings["supervision_timeout_s"]) / 2.0

        result: list[dict[str, Any]] = [
            {
                "name": "read_state",
                "description": (
                    "Read the latest aerial sensor state summary (3D odometry, downward ToF range, optical flow, IMU, stop evidence)."
                    if self._is_aerial
                    else "Read the latest sensor state summary (odometry, 12-sector LiDAR, IMU, stop evidence)."
                ),
                "kind": "read",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "execution_status",
                "description": "Read the current execution status; stopping does not prove task completion.",
                "kind": "read",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "wait_execution",
                "description": "Wait briefly for an active execution, then reobserve.",
                "kind": "read",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "execution_id": {"type": "string", "minLength": 1},
                        "seconds": {"type": "number", "minimum": 0.0, "maximum": max_wait},
                    },
                    "required": ["execution_id", "seconds"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "cancel_execution",
                "description": "Stop the current execution and publish zero velocity.",
                "kind": "control",
                "parameters": {
                    "type": "object",
                    "properties": {"execution_id": {"type": "string", "minLength": 1}},
                    "required": ["execution_id"],
                    "additionalProperties": False,
                },
            },
        ]

        if self._is_aerial:
            min_agl = float(self.settings["min_takeoff_agl_m"])
            max_agl = float(self.settings["max_takeoff_agl_m"])
            max_alt = float(self.settings["max_altitude_m"])
            result.extend(
                [
                    {
                        "name": "takeoff",
                        "description": "Climb vertically to a bounded height above the pad/surface (AGL) and confirm a quiet 3D hover window.",
                        "kind": "primitive",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "altitude_agl_m": {"type": "number", "minimum": min_agl, "maximum": max_agl},
                                "climb_speed_m_s": {"type": "number", "minimum": 0.10, "maximum": max_vz},
                                "timeout_s": {"type": "number", "minimum": min_dur, "maximum": max_dur},
                            },
                            "required": [],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "land",
                        "description": "Descend smoothly onto the surface below using downward ToF feedback and confirm a 3D quiet stop window.",
                        "kind": "primitive",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "descent_speed_m_s": {"type": "number", "minimum": 0.08, "maximum": max_vz},
                                "timeout_s": {"type": "number", "minimum": min_dur, "maximum": max_dur},
                            },
                            "required": [],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "hover_hold",
                        "description": "Publish a zero 3D velocity burst and confirm a measured 3D quiet hover/stop window.",
                        "kind": "primitive",
                        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                    },
                    {
                        "name": "fly_velocity",
                        "description": "Fly with bounded 3D body-frame velocity (vx, vy, vz, wz) enforcing the altitude ceiling and XY geofence.",
                        "kind": "primitive",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "vx_m_s": {"type": "number", "minimum": -max_vx, "maximum": max_vx},
                                "vy_m_s": {"type": "number", "minimum": -max_vy, "maximum": max_vy},
                                "vz_m_s": {"type": "number", "minimum": -max_vz, "maximum": max_vz},
                                "wz_rad_s": {"type": "number", "minimum": -max_wz, "maximum": max_wz},
                                "duration_s": {"type": "number", "minimum": min_dur, "maximum": max_dur},
                            },
                            "required": ["vx_m_s", "vy_m_s", "vz_m_s", "wz_rad_s", "duration_s"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "fly_relative",
                        "description": "Execute a closed-loop 3D odometry displacement (dx_m, dy_m, dz_m, dyaw_deg) with altitude ceiling and XY geofence.",
                        "kind": "primitive",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "dx_m": {"type": "number", "minimum": -max_move, "maximum": max_move},
                                "dy_m": {"type": "number", "minimum": -max_move, "maximum": max_move},
                                "dz_m": {"type": "number", "minimum": -max_alt, "maximum": max_alt},
                                "dyaw_deg": {"type": "number", "minimum": -max_turn, "maximum": max_turn},
                                "speed_m_s": {
                                    "type": "number",
                                    "minimum": min(0.08, max(max_vx, max_vy)),
                                    "maximum": max(max_vx, max_vy),
                                },
                                "yaw_rate_rad_s": {
                                    "type": "number",
                                    "minimum": min(0.1, max_wz),
                                    "maximum": max_wz,
                                },
                                "timeout_s": {"type": "number", "minimum": min_dur, "maximum": max_dur},
                            },
                            "required": ["dx_m", "dy_m", "dz_m", "dyaw_deg"],
                            "additionalProperties": False,
                        },
                    },
                ]
            )
            return result

        result.extend(
            [
                {
                    "name": "drive_velocity",
                    "description": "Drive with bounded body-frame velocity (vx, vy, wz) for duration_s with live directional LiDAR braking.",
                    "kind": "primitive",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "vx_m_s": {"type": "number", "minimum": -max_vx, "maximum": max_vx},
                            "vy_m_s": {"type": "number", "minimum": -max_vy, "maximum": max_vy},
                            "wz_rad_s": {"type": "number", "minimum": -max_wz, "maximum": max_wz},
                            "duration_s": {"type": "number", "minimum": min_dur, "maximum": max_dur},
                        },
                        "required": ["vx_m_s", "vy_m_s", "wz_rad_s", "duration_s"],
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "move_relative",
                    "description": "Execute a closed-loop odometry displacement (dx_m forward, dy_m left, dyaw_deg CCW) with live LiDAR braking.",
                    "kind": "primitive",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "dx_m": {"type": "number", "minimum": -max_move, "maximum": max_move},
                            "dy_m": {"type": "number", "minimum": -max_move, "maximum": max_move},
                            "dyaw_deg": {"type": "number", "minimum": -max_turn, "maximum": max_turn},
                            "speed_m_s": {
                                "type": "number",
                                "minimum": min(0.04, max(max_vx, max_vy)),
                                "maximum": max(max_vx, max_vy),
                            },
                            "yaw_rate_rad_s": {
                                "type": "number",
                                "minimum": min(0.1, max_wz),
                                "maximum": max_wz,
                            },
                            "timeout_s": {"type": "number", "minimum": min_dur, "maximum": max_dur},
                        },
                        "required": ["dx_m", "dy_m", "dyaw_deg"],
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "stop_base",
                    "description": "Publish a zero-velocity burst and confirm a measured quiet odometry window.",
                    "kind": "primitive",
                    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                },
            ]
        )

        if self.settings.get("enable_nav2_skill", True) and self._transport.has_nav2_server():
            result.append(
                {
                    "name": "navigate_to_pose",
                    "description": "Navigate to a target pose via the active Nav2 action server.",
                    "kind": "skill",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "x_m": {"type": "number"},
                            "y_m": {"type": "number"},
                            "yaw_deg": {"type": "number", "minimum": -180.0, "maximum": 180.0},
                            "timeout_s": {"type": "number", "minimum": 1.0, "maximum": 120.0},
                        },
                        "required": ["x_m", "y_m", "yaw_deg"],
                        "additionalProperties": False,
                    },
                }
            )
        return result

    def _validate_args(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        spec = next((a for a in self.actions() if a["name"] == name), None)
        if spec is None:
            raise ValueError(f"unknown action: {name}")
        jsonschema.validate(args, spec["parameters"])
        for key, value in args.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool) and not math.isfinite(value):
                raise ValueError(f"argument {key} must be finite")
        return spec

    def _check_lidar_brake(self, vx: float, vy: float) -> tuple[bool, float, float]:
        margin = float(self.settings["lidar_brake_margin_m"])
        speed = math.hypot(vx, vy)
        if margin <= 0.0 or speed <= 1e-3:
            return False, math.inf, 0.0
        scan = self._transport.latest_scan()
        if scan is None:
            return False, math.inf, 0.0
        if time.monotonic() - scan.wall_mono > float(self.settings["max_sensor_age_s"]):
            return False, math.inf, 0.0
        direction = math.atan2(vy, vx)
        half_cone = math.radians(float(self.settings["lidar_brake_cone_deg"]) * 0.5)
        clearance = directional_clearance(
            scan.ranges,
            scan.angle_min,
            scan.angle_increment,
            scan.range_min,
            scan.range_max,
            direction,
            half_cone,
        )
        return clearance < margin, clearance, math.degrees(direction)

    def _check_supervision_active(self) -> None:
        with self._frames:
            deadline = self._supervision_deadline
        if deadline is not None and time.monotonic() >= deadline:
            raise InterruptedError("external supervision lease expired")

    def _write_velocity(
        self, token: int, vx: float, vy: float, wz: float, control_guard: Any, vz: float = 0.0
    ) -> None:
        self._check_supervision_active()
        with control_guard():
            def _send() -> None:
                with self._cmd_lock:
                    if vx != 0.0 or vy != 0.0 or vz != 0.0 or wz != 0.0:
                        self._stop_window.mark_motion_dispatched()
                    if vz != 0.0 or self._is_aerial:
                        self._transport.publish_cmd_vel(vx, vy, wz, vz=vz)
                    else:
                        self._transport.publish_cmd_vel(vx, vy, wz)

            self.dispatch.write(token, _send)

    def _apply_aerial_geofence(
        self,
        odom: OdomSample | None,
        vx: float,
        vy: float,
        vz: float,
        *,
        rng: Any = None,
    ) -> tuple[float, float, float, str | None]:
        """Enforce indoor altitude ceiling (relative odom & downward ToF AGL) and XY geofence softly."""
        max_alt = float(self.settings["max_altitude_m"])
        xy_fence = float(self.settings["xy_geofence_m"])
        max_age = float(self.settings["max_sensor_age_s"])
        reason: str | None = None

        if vz > 0.0:
            if odom is not None and odom.z >= max_alt:
                vz = 0.0
                reason = "altitude_ceiling"
            elif (
                rng is not None
                and math.isfinite(rng.range_m)
                and (time.monotonic() - rng.wall_mono) <= max_age
                and rng.range_m >= max_alt
            ):
                vz = 0.0
                reason = "altitude_ceiling"

        if odom is not None:
            r_xy = math.hypot(odom.x, odom.y)
            if r_xy >= xy_fence and math.hypot(vx, vy) > 1e-4:
                c, s = math.cos(odom.yaw), math.sin(odom.yaw)
                vx_w = c * vx - s * vy
                vy_w = s * vx + c * vy
                radial_dot = (odom.x * vx_w + odom.y * vy_w) / max(r_xy, 1e-6)
                if radial_dot > 0.0:
                    vx = 0.0
                    vy = 0.0
                    reason = "xy_geofence"
        return vx, vy, vz, reason

    def _zero_velocity_burst(self) -> None:
        if not self._transport.is_connected():
            return
        count = int(self.settings["hold_burst_count"])
        interval = float(self.settings["hold_burst_interval_s"])
        for idx in range(count):
            with self._cmd_lock:
                try:
                    self._transport.publish_cmd_vel(0.0, 0.0, 0.0)
                except Exception:
                    return
            if idx + 1 < count and interval > 0.0:
                time.sleep(interval)
        self._zero_bursts += 1

    def _confirm_stop(self, timeout_s: float | None = None) -> dict[str, Any]:
        budget = float(self.settings["hold_settle_s"]) if timeout_s is None else float(timeout_s)
        deadline = time.monotonic() + max(0.0, budget)
        poll = min(0.05, max(0.005, float(self.settings["watchdog_poll_s"])))
        while True:
            snap = self._stop_window.snapshot()
            if snap["stop_confirmed"]:
                return snap
            if time.monotonic() >= deadline:
                return snap
            if self._transport.is_connected():
                with self._cmd_lock:
                    try:
                        self._transport.publish_cmd_vel(0.0, 0.0, 0.0)
                    except Exception:
                        pass
            time.sleep(poll)

    def _run_execution_and_wait(
        self,
        name: str,
        operation: Any,
        control_guard: Any,
        progress_cb: Any = None,
    ) -> dict[str, Any]:
        with self._lifecycle:
            if not self._prepared:
                raise RuntimeError("prepare the runtime before commanding motion")
            if self.execution.status()["running"]:
                raise RuntimeError("another execution is still running")
            expected_token = self.dispatch.token()
            with control_guard():
                started_state = self.execution.start(name, operation, expected_token=expected_token)

        exec_id = started_state["execution_id"]
        last_progress = time.monotonic()
        while True:
            st = self.execution.status()
            if not st["running"] or st.get("execution_id") != exec_id:
                break
            worker = self.execution._worker
            if worker is not None:
                worker.join(timeout=0.05)
            else:
                time.sleep(0.02)
            if progress_cb is not None and time.monotonic() - last_progress >= 0.2:
                try:
                    progress_cb(0.5, f"{name} running")
                except Exception:
                    pass
                last_progress = time.monotonic()

        final_state = self.execution.status()
        result = dict(final_state.get("result") or {})
        if "stop_evidence" not in result:
            evidence = self._stop_window.snapshot()
            result.setdefault("stop_evidence", evidence)
            result.setdefault("stop_confirmed", bool(evidence["stop_confirmed"]))
            result.setdefault("stop_state", evidence["stop_state"])
        if final_state.get("stop_reason") and "reason" not in result:
            result["reason"] = final_state["stop_reason"]
        self._last_action = {
            "name": name,
            "execution_id": exec_id,
            "state": final_state.get("state"),
            "result": result,
            "ended_at": final_state.get("ended_at"),
        }
        failed = (
            final_state.get("state") != "finished"
            or result.get("ok") is False
            or result.get("stop_confirmed") is False
        )
        ok = not failed
        message = str(
            result.get("message")
            or result.get("error")
            or f"{name} {final_state.get('state', 'finished')}"
        )
        data = {
            "execution_id": exec_id,
            "execution_state": final_state.get("state"),
            **result,
        }
        return {"ok": ok, "message": message, "data": data}

    def invoke(self, name: str, *, _progress: Any = None, _control_guard: Any = nullcontext, **args: Any) -> dict[str, Any]:
        self._validate_args(name, args)

        if name == "read_state":
            state, _ = self.observe()
            return {"ok": True, "message": "Current ROS 2 sensor observation", "data": state}
        if name == "execution_status":
            return {"ok": True, "message": "Execution state", "data": self.execution.status()}
        if name == "wait_execution":
            value = self.execution.wait(str(args["execution_id"]), float(args["seconds"]))
            return {"ok": True, "message": "Execution wait complete", "data": value}
        if name == "cancel_execution":
            with _control_guard():
                if args["execution_id"] != self.execution.status().get("execution_id"):
                    raise ValueError("unknown execution")
                return self.cancel_current("agent_cancelled")

        if name == "hover_hold":
            def _hover_op(token: int, stop: threading.Event) -> dict[str, Any]:
                self._zero_velocity_burst()
                evidence = self._stop_window.snapshot() if stop.is_set() else self._confirm_stop()
                return {
                    "ok": bool(evidence["stop_confirmed"]) and not stop.is_set(),
                    "reason": "hover_confirmed" if evidence["stop_confirmed"] else "stop_unconfirmed",
                    "stop_confirmed": bool(evidence["stop_confirmed"]),
                    "stop_state": evidence["stop_state"],
                    "stop_evidence": evidence,
                    "message": "Hover hold and 3D quiet window confirmed"
                    if evidence["stop_confirmed"]
                    else "Zero velocity sent; 3D quiet window unconfirmed",
                }

            return self._run_execution_and_wait("hover_hold", _hover_op, _control_guard, _progress)

        if name == "takeoff":
            target_agl = float(args.get("altitude_agl_m", self.settings["default_takeoff_agl_m"]))
            climb_speed = min(
                float(args.get("climb_speed_m_s", min(0.35, float(self.settings["max_linear_z_m_s"])))),
                float(self.settings["max_linear_z_m_s"]),
            )
            timeout_s = min(
                float(args.get("timeout_s", max(3.5, target_agl / max(climb_speed, 0.1) * 2.5 + 1.5))),
                float(self.settings["max_duration_s"]),
            )
            rate_hz = float(self.settings["control_rate_hz"])
            alt_tol = float(self.settings["alt_tol_m"])
            max_alt = float(self.settings["max_altitude_m"])
            max_age = float(self.settings["max_sensor_age_s"])

            def _takeoff_op(token: int, stop: threading.Event) -> dict[str, Any]:
                odom0 = self._transport.latest_odom()
                if odom0 is None or (time.monotonic() - odom0.wall_mono) > max_age:
                    raise RuntimeError("fresh odometry is required for takeoff")
                rng0 = self._transport.latest_range_down()
                rng0_fresh = (
                    rng0 is not None
                    and math.isfinite(rng0.range_m)
                    and (time.monotonic() - rng0.wall_mono) <= max_age
                )
                if rng0_fresh:
                    # Target altitude_agl_m is measured above the surface below; avoid double-climbing if already airborne.
                    current_agl = max(0.0, rng0.range_m - 0.0065)
                    delta_agl = max(0.0, target_agl - current_agl)
                    target_z = min(max_alt, odom0.z + delta_agl)
                else:
                    target_z = min(max_alt, odom0.z + target_agl)
                started = time.monotonic()
                reached = False
                geofence_event: str | None = None
                reason = "timeout"

                while not stop.is_set():
                    if time.monotonic() - started >= timeout_s:
                        break
                    odom = self._transport.latest_odom()
                    if odom is None or (time.monotonic() - odom.wall_mono) > max_age:
                        reason = "odometry_lost"
                        break
                    err_z = target_z - odom.z
                    if err_z <= alt_tol:
                        reached = True
                        reason = "altitude_reached"
                        break
                    vz = max(0.08, min(climb_speed, 1.5 * err_z))
                    rng_now = self._transport.latest_range_down()
                    _, _, cvz, fence = self._apply_aerial_geofence(odom, 0.0, 0.0, vz, rng=rng_now)
                    if fence is not None:
                        geofence_event = fence
                        reason = fence
                        break
                    self._write_velocity(token, 0.0, 0.0, 0.0, _control_guard, vz=cvz)
                    stop.wait(1.0 / rate_hz)

                cancelled = stop.is_set()
                if cancelled and not reached and geofence_event is None:
                    reason = "stopped"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst()
                    evidence = self._confirm_stop()
                odom_end = self._transport.latest_odom()
                rng_end = self._transport.latest_range_down()
                op_ok = (not cancelled) and (reached or geofence_event is not None) and bool(evidence["stop_confirmed"])
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "reached": reached,
                    "geofence_triggered": geofence_event is not None,
                    "geofence_reason": geofence_event,
                    "target_agl_m": round(target_agl, 4),
                    "achieved_delta_z_m": round(odom_end.z - odom0.z, 4) if odom_end is not None else None,
                    "range_down_m": (
                        round(rng_end.range_m, 4)
                        if (rng_end is not None and math.isfinite(rng_end.range_m))
                        else None
                    ),
                    "elapsed_s": round(time.monotonic() - started, 4),
                    "stop_confirmed": bool(evidence["stop_confirmed"]),
                    "stop_state": evidence["stop_state"],
                    "stop_evidence": evidence,
                    "message": f"takeoff ended ({reason})",
                }

            return self._run_execution_and_wait("takeoff", _takeoff_op, _control_guard, _progress)

        if name == "land":
            descent_speed = min(
                float(args.get("descent_speed_m_s", min(0.25, float(self.settings["max_linear_z_m_s"])))),
                float(self.settings["max_linear_z_m_s"]),
            )
            timeout_s = min(float(args.get("timeout_s", 8.0)), float(self.settings["max_duration_s"]))
            rate_hz = float(self.settings["control_rate_hz"])
            max_age = float(self.settings["max_sensor_age_s"])

            def _land_op(token: int, stop: threading.Event) -> dict[str, Any]:
                odom0 = self._transport.latest_odom()
                if odom0 is None or (time.monotonic() - odom0.wall_mono) > max_age:
                    raise RuntimeError("fresh odometry is required for land")
                started = time.monotonic()
                landed = False
                reason = "timeout"
                still_contact_s = 0.0
                last_tick = started

                while not stop.is_set():
                    now = time.monotonic()
                    dt_tick = max(0.0, now - last_tick)
                    last_tick = now
                    if now - started >= timeout_s:
                        break
                    odom = self._transport.latest_odom()
                    if odom is None or (now - odom.wall_mono) > max_age:
                        reason = "odometry_lost"
                        break
                    rng = self._transport.latest_range_down()
                    rng_fresh = rng is not None and math.isfinite(rng.range_m) and (now - rng.wall_mono) <= max_age
                    agl = rng.range_m if rng_fresh else max(0.0, odom.z)
                    if agl <= 0.035 and abs(odom.vz) <= 0.08:
                        still_contact_s += dt_tick
                        if still_contact_s >= 0.20:
                            landed = True
                            reason = "landed"
                            break
                    else:
                        still_contact_s = 0.0
                    vz = -min(descent_speed, max(0.10, 0.8 * agl)) if agl > 0.04 else -0.10
                    self._write_velocity(token, 0.0, 0.0, 0.0, _control_guard, vz=vz)
                    stop.wait(1.0 / rate_hz)

                cancelled = stop.is_set()
                if cancelled and not landed:
                    reason = "stopped"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst()
                    evidence = self._confirm_stop()
                rng_end = self._transport.latest_range_down()
                op_ok = (not cancelled) and landed and bool(evidence["stop_confirmed"])
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "landed": landed,
                    "range_down_m": (
                        round(rng_end.range_m, 4)
                        if (rng_end is not None and math.isfinite(rng_end.range_m))
                        else None
                    ),
                    "elapsed_s": round(time.monotonic() - started, 4),
                    "stop_confirmed": bool(evidence["stop_confirmed"]),
                    "stop_state": evidence["stop_state"],
                    "stop_evidence": evidence,
                    "message": f"land ended ({reason})",
                }

            return self._run_execution_and_wait("land", _land_op, _control_guard, _progress)

        if name == "fly_velocity":
            vx = float(args["vx_m_s"])
            vy = float(args["vy_m_s"])
            vz = float(args["vz_m_s"])
            wz = float(args["wz_rad_s"])
            duration_s = float(args["duration_s"])
            rate_hz = float(self.settings["control_rate_hz"])

            def _fly_vel_op(token: int, stop: threading.Event) -> dict[str, Any]:
                started = time.monotonic()
                commands_sent = 0
                geofence_event: str | None = None
                reason = "duration_completed"

                while not stop.is_set():
                    elapsed = time.monotonic() - started
                    if elapsed >= duration_s:
                        break
                    odom = self._transport.latest_odom()
                    rng_now = self._transport.latest_range_down()
                    cvx, cvy, cvz, fence = self._apply_aerial_geofence(odom, vx, vy, vz, rng=rng_now)
                    if fence is not None:
                        geofence_event = fence
                        reason = fence
                        break
                    self._write_velocity(token, cvx, cvy, wz, _control_guard, vz=cvz)
                    commands_sent += 1
                    remaining = duration_s - (time.monotonic() - started)
                    if remaining <= 0.0:
                        break
                    stop.wait(min(1.0 / rate_hz, remaining))

                cancelled = stop.is_set()
                if cancelled and geofence_event is None:
                    reason = "stopped"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst()
                    evidence = self._confirm_stop()
                op_ok = (
                    (not cancelled)
                    and reason in ("duration_completed", "altitude_ceiling", "xy_geofence")
                    and bool(evidence["stop_confirmed"])
                )
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "geofence_triggered": geofence_event is not None,
                    "geofence_reason": geofence_event,
                    "commands_sent": commands_sent,
                    "elapsed_s": round(time.monotonic() - started, 4),
                    "stop_confirmed": bool(evidence["stop_confirmed"]),
                    "stop_state": evidence["stop_state"],
                    "stop_evidence": evidence,
                    "message": f"fly_velocity ended ({reason})",
                }

            return self._run_execution_and_wait("fly_velocity", _fly_vel_op, _control_guard, _progress)

        if name == "fly_relative":
            dx = float(args["dx_m"])
            dy = float(args["dy_m"])
            dz = float(args["dz_m"])
            dyaw = math.radians(float(args["dyaw_deg"]))
            lin_cap = float(args.get("speed_m_s", self.settings["default_linear_m_s"]))
            yaw_cap = float(args.get("yaw_rate_rad_s", self.settings["default_angular_rad_s"]))
            max_vx = min(lin_cap, float(self.settings["max_linear_x_m_s"]))
            max_vy = min(lin_cap, float(self.settings["max_linear_y_m_s"]))
            max_vz = float(self.settings["max_linear_z_m_s"])
            max_wz = min(yaw_cap, float(self.settings["max_angular_z_rad_s"]))
            max_alt = float(self.settings["max_altitude_m"])
            est_time = max(
                math.hypot(dx, dy) / max(min(max_vx, max_vy), 0.08),
                abs(dz) / max(max_vz, 0.10),
                abs(dyaw) / max(max_wz, 0.10),
            ) * 2.2 + 1.5
            timeout_s = min(
                float(args.get("timeout_s", est_time)),
                float(self.settings["max_duration_s"]),
            )
            rate_hz = float(self.settings["control_rate_hz"])
            pos_tol = float(self.settings["pos_tol_m"])
            alt_tol = float(self.settings["alt_tol_m"])
            yaw_tol = float(self.settings["yaw_tol_rad"])
            max_age = float(self.settings["max_sensor_age_s"])

            def _fly_rel_op(token: int, stop: threading.Event) -> dict[str, Any]:
                odom0 = self._transport.latest_odom()
                if odom0 is None or (time.monotonic() - odom0.wall_mono) > max_age:
                    raise RuntimeError("fresh odometry is required for fly_relative")
                c0, s0 = math.cos(odom0.yaw), math.sin(odom0.yaw)
                target_x = odom0.x + c0 * dx - s0 * dy
                target_y = odom0.y + s0 * dx + c0 * dy
                # odom.z is relative to spawn elevation (e.g. elevated H1 rooftop), so negative target_z is valid over lower surfaces (e.g. H2/street).
                target_z = min(max_alt, odom0.z + dz)
                prev_yaw = odom0.yaw
                accumulated_yaw = 0.0

                started = time.monotonic()
                reached = False
                geofence_event: str | None = None
                reason = "timeout"

                while not stop.is_set():
                    if time.monotonic() - started >= timeout_s:
                        break
                    odom = self._transport.latest_odom()
                    if odom is None or (time.monotonic() - odom.wall_mono) > max_age:
                        reason = "odometry_lost"
                        break
                    accumulated_yaw += wrap_angle(odom.yaw - prev_yaw)
                    prev_yaw = odom.yaw
                    err_x = target_x - odom.x
                    err_y = target_y - odom.y
                    err_z = target_z - odom.z
                    err_yaw = dyaw - accumulated_yaw
                    dist_xy = math.hypot(err_x, err_y)
                    if dist_xy <= pos_tol and abs(err_z) <= alt_tol and abs(err_yaw) <= yaw_tol:
                        reached = True
                        reason = "goal_reached"
                        break

                    c, s = math.cos(odom.yaw), math.sin(odom.yaw)
                    ex_b = c * err_x + s * err_y
                    ey_b = -s * err_x + c * err_y
                    vx = max(-max_vx, min(max_vx, 1.4 * ex_b)) if dist_xy > pos_tol else 0.0
                    vy = max(-max_vy, min(max_vy, 1.4 * ey_b)) if dist_xy > pos_tol else 0.0
                    planar = math.hypot(vx, vy)
                    if planar > lin_cap and planar > 1e-6:
                        sc = lin_cap / planar
                        vx *= sc
                        vy *= sc
                    vz = max(-max_vz, min(max_vz, 1.4 * err_z)) if abs(err_z) > alt_tol else 0.0
                    wz = max(-max_wz, min(max_wz, 1.8 * err_yaw)) if abs(err_yaw) > yaw_tol else 0.0

                    rng_now = self._transport.latest_range_down()
                    rng_fresh = (
                        rng_now is not None
                        and math.isfinite(rng_now.range_m)
                        and (time.monotonic() - rng_now.wall_mono) <= max_age
                    )
                    if vz < 0.0 and rng_fresh and rng_now.range_m <= 0.055:
                        geofence_event = "surface_proximity"
                        reason = "surface_proximity"
                        break

                    vx, vy, vz, fence = self._apply_aerial_geofence(odom, vx, vy, vz, rng=rng_now)
                    if fence is not None:
                        geofence_event = fence
                        reason = fence
                        break

                    self._write_velocity(token, vx, vy, wz, _control_guard, vz=vz)
                    stop.wait(1.0 / rate_hz)

                cancelled = stop.is_set()
                if cancelled and not reached and geofence_event is None:
                    reason = "stopped"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst()
                    evidence = self._confirm_stop()
                odom_end = self._transport.latest_odom()
                achieved = None
                if odom_end is not None:
                    accumulated_yaw += wrap_angle(odom_end.yaw - prev_yaw)
                    ddx = odom_end.x - odom0.x
                    ddy = odom_end.y - odom0.y
                    achieved = {
                        "dx_m": round(c0 * ddx + s0 * ddy, 4),
                        "dy_m": round(-s0 * ddx + c0 * ddy, 4),
                        "dz_m": round(odom_end.z - odom0.z, 4),
                        "dyaw_deg": round(math.degrees(accumulated_yaw), 2),
                    }
                op_ok = (not cancelled) and (reached or geofence_event is not None) and bool(evidence["stop_confirmed"])
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "reached": reached,
                    "geofence_triggered": geofence_event is not None,
                    "geofence_reason": geofence_event,
                    "achieved": achieved,
                    "elapsed_s": round(time.monotonic() - started, 4),
                    "stop_confirmed": bool(evidence["stop_confirmed"]),
                    "stop_state": evidence["stop_state"],
                    "stop_evidence": evidence,
                    "message": f"fly_relative ended ({reason})",
                }

            return self._run_execution_and_wait("fly_relative", _fly_rel_op, _control_guard, _progress)

        if name == "stop_base":
            def _stop_op(token: int, stop: threading.Event) -> dict[str, Any]:
                self._zero_velocity_burst()
                evidence = self._stop_window.snapshot() if stop.is_set() else self._confirm_stop()
                return {
                    "ok": bool(evidence["stop_confirmed"]) and not stop.is_set(),
                    "reason": "stopped" if evidence["stop_confirmed"] else "stop_unconfirmed",
                    "stop_confirmed": bool(evidence["stop_confirmed"]),
                    "stop_state": evidence["stop_state"],
                    "stop_evidence": evidence,
                    "message": "Base stopped and quiet window confirmed"
                    if evidence["stop_confirmed"]
                    else "Zero velocity sent; quiet velocity window unconfirmed",
                }

            return self._run_execution_and_wait("stop_base", _stop_op, _control_guard, _progress)

        if name == "drive_velocity":
            vx = float(args["vx_m_s"])
            vy = float(args["vy_m_s"])
            wz = float(args["wz_rad_s"])
            duration_s = float(args["duration_s"])
            rate_hz = float(self.settings["control_rate_hz"])

            def _drive_op(token: int, stop: threading.Event) -> dict[str, Any]:
                started = time.monotonic()
                brake_triggered = False
                brake_clearance: float | None = None
                brake_dir_deg: float | None = None
                commands_sent = 0
                reason = "duration_completed"

                while not stop.is_set():
                    elapsed = time.monotonic() - started
                    if elapsed >= duration_s:
                        break
                    blocked, clearance, dir_deg = self._check_lidar_brake(vx, vy)
                    if blocked:
                        brake_triggered = True
                        brake_clearance = round(clearance, 4)
                        brake_dir_deg = round(dir_deg, 1)
                        reason = "lidar_obstacle"
                        break
                    self._write_velocity(token, vx, vy, wz, _control_guard)
                    commands_sent += 1
                    remaining = duration_s - (time.monotonic() - started)
                    if remaining <= 0.0:
                        break
                    stop.wait(min(1.0 / rate_hz, remaining))

                cancelled = stop.is_set()
                if cancelled and not brake_triggered:
                    reason = "stopped"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst()
                    evidence = self._confirm_stop()
                op_ok = (
                    (not cancelled)
                    and reason in ("duration_completed", "lidar_obstacle")
                    and bool(evidence["stop_confirmed"])
                )
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "brake_triggered": brake_triggered,
                    "clearance_m": brake_clearance,
                    "brake_direction_deg": brake_dir_deg,
                    "commands_sent": commands_sent,
                    "elapsed_s": round(time.monotonic() - started, 4),
                    "stop_confirmed": bool(evidence["stop_confirmed"]),
                    "stop_state": evidence["stop_state"],
                    "stop_evidence": evidence,
                    "message": (
                        f"LiDAR obstacle brake triggered at {brake_clearance:.3f} m"
                        if brake_triggered and brake_clearance is not None
                        else f"drive_velocity ended ({reason})"
                    ),
                }

            return self._run_execution_and_wait("drive_velocity", _drive_op, _control_guard, _progress)

        if name == "move_relative":
            dx = float(args["dx_m"])
            dy = float(args["dy_m"])
            dyaw = math.radians(float(args["dyaw_deg"]))
            lin_cap = float(args.get("speed_m_s", self.settings["default_linear_m_s"]))
            yaw_cap = float(args.get("yaw_rate_rad_s", self.settings["default_angular_rad_s"]))
            max_vx = min(lin_cap, float(self.settings["max_linear_x_m_s"]))
            max_vy = min(lin_cap, float(self.settings["max_linear_y_m_s"]))
            max_wz = min(yaw_cap, float(self.settings["max_angular_z_rad_s"]))
            est_time = max(
                math.hypot(dx, dy) / max(min(max_vx, max_vy), 0.05),
                abs(dyaw) / max(max_wz, 0.1),
            ) * 2.0 + 1.5
            timeout_s = min(
                float(args.get("timeout_s", est_time)),
                float(self.settings["max_duration_s"]),
            )
            rate_hz = float(self.settings["control_rate_hz"])
            pos_tol = float(self.settings["pos_tol_m"])
            yaw_tol = float(self.settings["yaw_tol_rad"])
            max_age = float(self.settings["max_sensor_age_s"])

            def _move_op(token: int, stop: threading.Event) -> dict[str, Any]:
                odom0 = self._transport.latest_odom()
                if odom0 is None or (time.monotonic() - odom0.wall_mono) > max_age:
                    raise RuntimeError("fresh odometry is required for move_relative")
                c0, s0 = math.cos(odom0.yaw), math.sin(odom0.yaw)
                target_x = odom0.x + c0 * dx - s0 * dy
                target_y = odom0.y + s0 * dx + c0 * dy
                prev_yaw = odom0.yaw
                accumulated_yaw = 0.0

                started = time.monotonic()
                reached = False
                brake_triggered = False
                brake_clearance: float | None = None
                reason = "timeout"

                while not stop.is_set():
                    if time.monotonic() - started >= timeout_s:
                        break
                    odom = self._transport.latest_odom()
                    if odom is None or (time.monotonic() - odom.wall_mono) > max_age:
                        reason = "odometry_lost"
                        break
                    accumulated_yaw += wrap_angle(odom.yaw - prev_yaw)
                    prev_yaw = odom.yaw
                    err_x = target_x - odom.x
                    err_y = target_y - odom.y
                    err_yaw = dyaw - accumulated_yaw
                    dist_rem = math.hypot(err_x, err_y)
                    if dist_rem <= pos_tol and abs(err_yaw) <= yaw_tol:
                        reached = True
                        reason = "goal_reached"
                        break

                    c, s = math.cos(odom.yaw), math.sin(odom.yaw)
                    ex_b = c * err_x + s * err_y
                    ey_b = -s * err_x + c * err_y

                    vx = max(-max_vx, min(max_vx, 1.5 * ex_b)) if dist_rem > pos_tol else 0.0
                    vy = max(-max_vy, min(max_vy, 1.5 * ey_b)) if dist_rem > pos_tol else 0.0
                    # Scale combined planar speed to respect lin_cap cleanly.
                    planar = math.hypot(vx, vy)
                    if planar > lin_cap and planar > 1e-6:
                        scale = lin_cap / planar
                        vx *= scale
                        vy *= scale
                    wz = max(-max_wz, min(max_wz, 2.0 * err_yaw)) if abs(err_yaw) > yaw_tol else 0.0

                    blocked, clearance, _dir_deg = self._check_lidar_brake(vx, vy)
                    if blocked:
                        brake_triggered = True
                        brake_clearance = round(clearance, 4)
                        reason = "lidar_obstacle"
                        break

                    self._write_velocity(token, vx, vy, wz, _control_guard)
                    stop.wait(1.0 / rate_hz)

                cancelled = stop.is_set()
                if cancelled and not reached and not brake_triggered:
                    reason = "stopped"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst()
                    evidence = self._confirm_stop()
                odom_end = self._transport.latest_odom()
                achieved = None
                if odom_end is not None:
                    accumulated_yaw += wrap_angle(odom_end.yaw - prev_yaw)
                    ddx = odom_end.x - odom0.x
                    ddy = odom_end.y - odom0.y
                    achieved = {
                        "dx_m": round(c0 * ddx + s0 * ddy, 4),
                        "dy_m": round(-s0 * ddx + c0 * ddy, 4),
                        "dyaw_deg": round(math.degrees(accumulated_yaw), 2),
                    }
                op_ok = (not cancelled) and (reached or brake_triggered) and bool(evidence["stop_confirmed"])
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "reached": reached,
                    "brake_triggered": brake_triggered,
                    "clearance_m": brake_clearance,
                    "achieved": achieved,
                    "elapsed_s": round(time.monotonic() - started, 4),
                    "stop_confirmed": bool(evidence["stop_confirmed"]),
                    "stop_state": evidence["stop_state"],
                    "stop_evidence": evidence,
                    "message": (
                        f"LiDAR obstacle brake triggered at {brake_clearance:.3f} m"
                        if brake_triggered and brake_clearance is not None
                        else f"move_relative ended ({reason})"
                    ),
                }

            return self._run_execution_and_wait("move_relative", _move_op, _control_guard, _progress)

        if name == "navigate_to_pose":
            tx = float(args["x_m"])
            ty = float(args["y_m"])
            tyaw = math.radians(float(args["yaw_deg"]))
            timeout_s = float(args.get("timeout_s", 60.0))

            def _nav2_op(token: int, stop: threading.Event) -> dict[str, Any]:
                self._check_supervision_active()
                with _control_guard():
                    self.dispatch.write(token, self._stop_window.mark_motion_dispatched)
                nav_res = self._transport.send_nav2_goal(tx, ty, tyaw, stop, timeout_s)
                cancelled = stop.is_set()
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst()
                    evidence = self._confirm_stop()
                op_ok = (not cancelled) and bool(nav_res.get("reached")) and bool(evidence["stop_confirmed"])
                return {
                    **nav_res,
                    "ok": op_ok,
                    "stop_confirmed": bool(evidence["stop_confirmed"]),
                    "stop_state": evidence["stop_state"],
                    "stop_evidence": evidence,
                }

            return self._run_execution_and_wait("navigate_to_pose", _nav2_op, _control_guard, _progress)

        raise ValueError(f"unsupported action: {name}")

    def cancel_current(self, reason: str = "cancelled") -> dict[str, Any]:
        self._invalidate_observations()
        state = self.execution.cancel(reason=reason)
        self._zero_velocity_burst()
        evidence = self._confirm_stop()
        confirmed = bool(evidence["stop_confirmed"])
        return {
            "ok": confirmed,
            "accepted": True,
            "dispatch_revoked": True,
            "stop_confirmed": confirmed,
            "stop_state": evidence["stop_state"],
            "stop_evidence": evidence,
            "message": (
                "Dispatch stopped and quiet velocity window confirmed"
                if confirmed
                else "Dispatch stopped; quiet velocity window unconfirmed"
            ),
            "data": state,
        }

    def hold(self, reason: str = "operator") -> dict[str, Any]:
        self._hold_reason = str(reason or "operator")
        self.dispatch.revoke(hold=True)
        cancel_res = self.cancel_current(self._hold_reason)
        confirmed = bool(cancel_res["stop_confirmed"])
        return {
            "ok": confirmed,
            "held": True,
            "hold_reason": self._hold_reason,
            "stop_confirmed": confirmed,
            "stop_state": cancel_res["stop_state"],
            "stop_evidence": cancel_res["stop_evidence"],
            "message": (
                "Emergency hold latched and base quiet window confirmed"
                if confirmed
                else "Emergency hold latched; quiet velocity window unconfirmed"
            ),
        }

    def release(self) -> dict[str, Any]:
        self.dispatch.release()
        self._hold_reason = ""
        return {
            "ok": True,
            "held": False,
            "message": "Hold released; arm explicitly before commanding motion",
        }

    def execution_status(self) -> dict[str, Any]:
        return self.execution.status()

    def policies(self) -> list[dict[str, Any]]:
        return []

    def config_options(self) -> list[dict[str, Any]]:
        return []

    def set_option(self, key: str, value: str) -> dict[str, Any]:
        return {"ok": False, "message": "runtime settings belong to the registered binding"}

    def status(self) -> dict[str, Any]:
        with self._frames:
            sup = {
                "last_acknowledged_frame": self._last_acknowledged_sequence,
                "active": self._supervision_deadline is not None
                and time.monotonic() < self._supervision_deadline,
                "expired": self._supervision_deadline is not None
                and time.monotonic() >= self._supervision_deadline,
            }
        return {
            "prepared": self._prepared,
            "connected": self._transport.is_connected(),
            "held": self.held,
            "hold_reason": self._hold_reason,
            "zero_velocity_bursts": self._zero_bursts,
            "stop_evidence": self._stop_window.snapshot(),
            "execution": self.execution.status(),
            "external_supervision": sup,
            "last_action": self._last_action,
            "instance_id": self._instance,
            "preparation": dict(self._preparation),
            "policies": self.policies(),
        }

    def close(self) -> None:
        with self._lifecycle:
            try:
                self.dispatch.enable(False)
            except Exception:
                pass
            try:
                self.execution.cancel(reason="runtime_closed")
            except Exception:
                pass
            try:
                self._zero_velocity_burst()
            except Exception:
                pass
            self._transport.close()
            self._prepared = False
