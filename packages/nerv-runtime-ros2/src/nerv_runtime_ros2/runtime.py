"""NERV Protocol 3.1 Runtime for ROS 2 mobile robots (simulation and hardware)."""
from __future__ import annotations

from collections import deque
from contextlib import nullcontext
import io
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Mapping
import uuid

import jsonschema
import numpy as np
from PIL import Image

from nerv_runtime_sdk.control import DispatchAuthority, ManagedExecutions
from nerv_runtime_sdk.kinematics import (
    LeKiwiArmKinematics,
    fk_reachability_mask as sdk_fk_reachability_mask,
    pinhole_deproject_pixel,
    quat_wxyz_to_matrix,
    ros_optical_to_opengl_transform,
    solve_delta_ik,
    solve_ik,
)

from .kinematics import wrap_angle
from .lidar import directional_clearance, summarize_scan
from .stopping import QuietArmWindow, QuietBaseWindow
from .transport import OdomSample, RclpyTransport, Ros2Transport

DEG = math.pi / 180.0
ARM_GRIPPER_NAME = "arm_gripper"
ARM_GRIPPER_LIMITS_RAD = (-0.17453, 1.74533)
_FORBIDDEN_WORLD_KEYS = frozenset(
    {
        "world",
        "world_pose",
        "world_position",
        "T_world_from_camera",
        "T_world_from_base",
        "transform_world_from_camera",
        "transform_world_from_base",
        "table_height_m",
        "cam_xpos",
        "cam_xmat",
    }
)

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
    "arm_command_topic": "/arm_controller/joint_commands",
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
    "max_linear_accel_m_s2": 1.20,
    "max_vertical_accel_m_s2": 1.50,
    "max_angular_accel_rad_s2": 4.00,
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
    "hold_max_sample_gap_s": 0.50,
    "hold_settle_s": 2.0,
    "hold_burst_count": 5,
    "hold_burst_interval_s": 0.02,
    "arm_max_vel_rad_s": 3.0,
    "arm_settle_tol_deg": 3.0,
    "arm_stop_vel_tol_rad_s": 0.10,
    "arm_settle_timeout_s": 2.0,
    "arm_default_duration_s": 1.5,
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
    "max_linear_accel_m_s2",
    "max_vertical_accel_m_s2",
    "max_angular_accel_rad_s2",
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
    "hold_max_sample_gap_s",
    "hold_settle_s",
    "arm_max_vel_rad_s",
    "arm_settle_tol_deg",
    "arm_stop_vel_tol_rad_s",
    "arm_settle_timeout_s",
    "arm_default_duration_s",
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


def _is_real_number(val: Any) -> bool:
    if isinstance(val, (bool, np.bool_)):
        return False
    if not isinstance(val, (int, float, np.integer, np.floating)):
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError, OverflowError):
        return False


def _rpy_deg_to_matrix(rpy_deg: Any) -> np.ndarray:
    if isinstance(rpy_deg, (str, bytes)) or not hasattr(rpy_deg, "__len__") or len(rpy_deg) != 3:
        raise ValueError("rpy_deg must be a 3-element sequence [roll, pitch, yaw]")
    if any(not _is_real_number(v) for v in rpy_deg):
        raise ValueError("rpy_deg values must be finite numbers")
    r, p, y = (float(v) * DEG for v in rpy_deg)
    cr, sr = math.cos(r), math.sin(r)
    cp, sp = math.cos(p), math.sin(p)
    cy, sy = math.cos(y), math.sin(y)
    rx = np.array([[1.0, 0.0, 0.0], [0.0, cr, -sr], [0.0, sr, cr]], dtype=np.float64)
    ry = np.array([[cp, 0.0, sp], [0.0, 1.0, 0.0], [-sp, 0.0, cp]], dtype=np.float64)
    rz = np.array([[cy, -sy, 0.0], [sy, cy, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    return rz @ ry @ rx


def _parse_target_rotation(args: Mapping[str, Any]) -> np.ndarray | None:
    has_q = args.get("quat_wxyz") is not None
    has_rpy = args.get("rpy_deg") is not None
    if has_q and has_rpy:
        raise ValueError("specify either quat_wxyz or rpy_deg, not both")
    if has_q:
        raw_q = args["quat_wxyz"]
        if isinstance(raw_q, (str, bytes)) or not hasattr(raw_q, "__len__") or len(raw_q) != 4:
            raise ValueError("quat_wxyz must be a 4-element sequence [w, x, y, z]")
        if any(not _is_real_number(v) for v in raw_q):
            raise ValueError("quat_wxyz elements must be finite numbers")
        q = np.array([float(v) for v in raw_q], dtype=np.float64)
        if not np.isfinite(q).all() or float(np.linalg.norm(q)) <= 1e-8:
            raise ValueError("quat_wxyz must be a finite non-zero quaternion")
        return quat_wxyz_to_matrix(q)
    if has_rpy:
        return _rpy_deg_to_matrix(args["rpy_deg"])
    return None


def _check_no_world_leakage(obj: Mapping[str, Any], ctx: str) -> None:
    for key in obj:
        if key in _FORBIDDEN_WORLD_KEYS:
            raise ValueError(f"{ctx} contains forbidden world-frame field {key!r}")


def _validate_se3_matrix(matrix: Any, name: str) -> np.ndarray:
    arr = np.asarray(matrix, dtype=np.float64)
    if arr.shape != (4, 4) or not np.isfinite(arr).all():
        raise ValueError(f"{name} must be a finite 4x4 matrix")
    if not np.allclose(arr[3, :], [0.0, 0.0, 0.0, 1.0], atol=1e-5):
        raise ValueError(f"{name} bottom row must be [0, 0, 0, 1]")
    rot = arr[:3, :3]
    if not np.allclose(rot.T @ rot, np.eye(3, dtype=np.float64), atol=1e-4):
        raise ValueError(f"{name} rotation block must be orthonormal")
    if abs(float(np.linalg.det(rot)) - 1.0) >= 1e-4:
        raise ValueError(f"{name} rotation block must have determinant +1")
    return arr


def _load_and_validate_calibration(calibration: Mapping[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(calibration, (str, Path)):
        raw = json.loads(Path(calibration).expanduser().resolve().read_text(encoding="utf-8"))
    else:
        raw = calibration
    if not isinstance(raw, Mapping):
        raise ValueError("calibration payload must be a JSON object")
    _check_no_world_leakage(raw, "calibration")
    schema_version = raw.get("schema_version")
    if isinstance(schema_version, (bool, np.bool_)) or schema_version != 1:
        raise ValueError("calibration schema_version must equal 1")
    if raw.get("frame") != "base":
        raise ValueError(f"calibration frame must be 'base', got {raw.get('frame')!r}")
    cameras_raw = raw.get("cameras")
    if not isinstance(cameras_raw, Mapping) or not cameras_raw:
        raise ValueError("calibration must define a non-empty 'cameras' mapping")
    validated: dict[str, dict[str, Any]] = {}
    for cam_name, entry in cameras_raw.items():
        if not isinstance(cam_name, str) or not cam_name.strip() or not isinstance(entry, Mapping):
            raise ValueError(f"invalid calibration entry for {cam_name!r}")
        _check_no_world_leakage(entry, f"cameras[{cam_name!r}]")
        convention = str(entry.get("convention", "ros_optical"))
        if convention not in ("opengl", "ros_optical"):
            raise ValueError(f"unsupported calibration convention {convention!r}")
        width, height = entry.get("width"), entry.get("height")
        if (
            not isinstance(width, (int, np.integer))
            or isinstance(width, (bool, np.bool_))
            or not isinstance(height, (int, np.integer))
            or isinstance(height, (bool, np.bool_))
            or int(width) <= 0
            or int(height) <= 0
        ):
            raise ValueError(f"camera {cam_name!r} calibration requires positive integer width and height")
        norm: dict[str, Any] = {
            "convention": convention,
            "width": int(width),
            "height": int(height),
        }
        if entry.get("fovy_deg") is not None:
            if not _is_real_number(entry["fovy_deg"]) or not (0.0 < float(entry["fovy_deg"]) < 180.0):
                raise ValueError(f"camera {cam_name!r} invalid fovy_deg")
            norm["fovy_deg"] = float(entry["fovy_deg"])
        if entry.get("fx") is not None and entry.get("fy") is not None:
            if not (_is_real_number(entry["fx"]) and _is_real_number(entry["fy"])):
                raise ValueError(f"camera {cam_name!r} fx/fy must be finite")
            fx_v, fy_v = float(entry["fx"]), float(entry["fy"])
            if fx_v <= 0.0 or fy_v <= 0.0:
                raise ValueError(f"camera {cam_name!r} fx/fy must be positive")
            norm["fx"], norm["fy"] = fx_v, fy_v
            if entry.get("cx") is not None and _is_real_number(entry["cx"]):
                norm["cx"] = float(entry["cx"])
            if entry.get("cy") is not None and _is_real_number(entry["cy"]):
                norm["cy"] = float(entry["cy"])
        if "fovy_deg" not in norm and "fx" not in norm:
            raise ValueError(f"camera {cam_name!r} calibration requires fovy_deg or (fx, fy)")
        mount = entry.get("mount") or ("wrist_link" if "transform_ee_from_camera" in entry else "fixed")
        if mount not in ("fixed", "wrist_link"):
            raise ValueError(f"camera {cam_name!r} invalid mount {mount!r}")
        norm["mount"] = mount
        if mount == "fixed":
            if "transform_base_from_camera" not in entry:
                raise ValueError(f"camera {cam_name!r} requires transform_base_from_camera")
            norm["transform_base_from_camera"] = _validate_se3_matrix(
                entry["transform_base_from_camera"], f"{cam_name}.transform_base_from_camera"
            )
        else:
            if "transform_ee_from_camera" not in entry:
                raise ValueError(f"camera {cam_name!r} requires transform_ee_from_camera")
            norm["transform_ee_from_camera"] = _validate_se3_matrix(
                entry["transform_ee_from_camera"], f"{cam_name}.transform_ee_from_camera"
            )
        validated[cam_name] = norm
    return {"schema_version": 1, "frame": "base", "cameras": validated}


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
        self.version = "1.2.1"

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
        self._is_manipulator = self.family == "mobile_manipulator"
        self._arm_kin = LeKiwiArmKinematics()
        self._arm_joint_names = tuple(self._arm_kin.JOINT_NAMES)
        self._all_arm_joints = (*self._arm_joint_names, ARM_GRIPPER_NAME)
        self._arm_limits: dict[str, tuple[float, float]] = {
            jn: (float(lo), float(hi))
            for jn, (lo, hi) in zip(self._arm_joint_names, self._arm_kin.LIMITS_RAD)
        }
        self._arm_limits[ARM_GRIPPER_NAME] = ARM_GRIPPER_LIMITS_RAD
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

        hold_still_s = float(self.settings["hold_still_s"])
        max_age_s = max(float(self.settings["max_sensor_age_s"]), hold_still_s * 2.0)
        max_sample_gap_s = max(
            hold_still_s,
            min(max_age_s * 0.5, float(self.settings["hold_max_sample_gap_s"])),
        )
        self._stop_window = QuietBaseWindow(
            linear_limit_m_s=float(self.settings["hold_linear_m_s"]),
            vertical_limit_m_s=float(self.settings["hold_vertical_m_s"]),
            angular_limit_rad_s=float(self.settings["hold_angular_rad_s"]),
            duration_s=hold_still_s,
            max_age_s=max_age_s,
            max_sample_gap_s=max_sample_gap_s,
        )
        self._arm_stop_window = QuietArmWindow(
            self._all_arm_joints,
            vel_limit_rad_s=float(self.settings["arm_stop_vel_tol_rad_s"]),
            duration_s=hold_still_s,
            max_age_s=max_age_s,
            max_sample_gap_s=max_sample_gap_s,
        )

        safe_node_suffix = "".join(c if c.isalnum() or c == "_" else "_" for c in self.name)[:40]
        self._transport: Ros2Transport = transport or RclpyTransport(
            self.settings, node_name=f"nerv_rt_{safe_node_suffix}_{uuid.uuid4().hex[:6]}"
        )

        self._lifecycle = threading.RLock()
        self._cmd_lock = threading.RLock()
        self._frames = threading.RLock()
        self._sp_lock = threading.RLock()
        self._stopping_or_preempting: int = 0
        self._sp_wake = threading.Event()
        self._sp_stop = threading.Event()
        self._preempt_requested = threading.Event()
        self._sp_active = False
        self._sp_arm_only = False
        self._last_action_arm_only = False
        self._sp_exec_id = ""
        self._sp_exec_name = ""
        self._sp_seq_by_exec: dict[str, int] = {}
        self._sp_target: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
        self._sp_deadline = 0.0
        self._sp_latest_frame_seq: int | None = None
        self._sp_thread: threading.Thread | None = None
        self._sp_epoch: int = 0
        self._last_cmd_twist: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
        self._last_cmd_mono = 0.0
        self._motion_phase = "idle"
        self._active_progress_cb: Any = None
        self._last_stop_evidence: dict[str, Any] | None = None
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
        if not enabled:
            with self._sp_lock:
                self._stopping_or_preempting += 1
            try:
                self._stop_setpoint_thread()
                self.dispatch.enable(False)
                if self._transport.is_connected():
                    self._zero_velocity_burst()
            finally:
                with self._sp_lock:
                    self._stopping_or_preempting = max(0, self._stopping_or_preempting - 1)
            return
        self.dispatch.enable(True)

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
                    {
                        "name": "stream_velocity",
                        "description": "Run a continuous 20-50 Hz slew-limited 3D velocity setpoint stream bounded by deadman ttl_ms.",
                        "kind": "primitive",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "vx_m_s": {"type": "number", "minimum": -max_vx, "maximum": max_vx},
                                "vy_m_s": {"type": "number", "minimum": -max_vy, "maximum": max_vy},
                                "vz_m_s": {"type": "number", "minimum": -max_vz, "maximum": max_vz},
                                "wz_rad_s": {"type": "number", "minimum": -max_wz, "maximum": max_wz},
                                "vx": {"type": "number", "minimum": -max_vx, "maximum": max_vx},
                                "vy": {"type": "number", "minimum": -max_vy, "maximum": max_vy},
                                "vz": {"type": "number", "minimum": -max_vz, "maximum": max_vz},
                                "wz": {"type": "number", "minimum": -max_wz, "maximum": max_wz},
                                "ttl_ms": {"type": "number", "minimum": 50.0, "maximum": 10000.0, "default": 250.0},
                                "duration_s": {"type": "number", "minimum": min_dur, "maximum": 60.0},
                            },
                            "required": [],
                            "additionalProperties": False,
                        },
                    },
                ]
            )
            return result

        result.extend(
            [
                {
                    "name": "deproject_pixel",
                    "description": "Deproject an image pixel (u, v) using live metric depth into robot base frame coordinates (x_base, y_base, z_base).",
                    "kind": "read",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "camera": {"type": "string", "default": self._camera_names[0]},
                            "u": {"type": "number"},
                            "v": {"type": "number"},
                            "radius_px": {"type": "integer", "minimum": 0, "maximum": 16, "default": 0},
                        },
                        "required": ["camera", "u", "v"],
                        "additionalProperties": False,
                    },
                },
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
                {
                    "name": "stream_velocity",
                    "description": "Run a continuous 20-50 Hz slew-limited velocity setpoint stream bounded by deadman ttl_ms with live LiDAR braking.",
                    "kind": "primitive",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "vx_m_s": {"type": "number", "minimum": -max_vx, "maximum": max_vx},
                            "vy_m_s": {"type": "number", "minimum": -max_vy, "maximum": max_vy},
                            "wz_rad_s": {"type": "number", "minimum": -max_wz, "maximum": max_wz},
                            "vx": {"type": "number", "minimum": -max_vx, "maximum": max_vx},
                            "vy": {"type": "number", "minimum": -max_vy, "maximum": max_vy},
                            "wz": {"type": "number", "minimum": -max_wz, "maximum": max_wz},
                            "ttl_ms": {"type": "number", "minimum": 50.0, "maximum": 10000.0, "default": 250.0},
                            "duration_s": {"type": "number", "minimum": min_dur, "maximum": 60.0},
                        },
                        "required": [],
                        "additionalProperties": False,
                    },
                },
            ]
        )

        if self._is_manipulator:
            arm_default_dur = float(self.settings["arm_default_duration_s"])
            result.extend(
                [
                    {
                        "name": "fk_reachability_mask",
                        "description": "Compute deterministic base-frame workspace envelope and camera-plane reachability mask for the LeKiwi arm.",
                        "kind": "read",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "camera": {"type": "string", "default": self._camera_names[0]},
                                "grid_rows": {"type": "integer", "minimum": 1, "maximum": 64, "default": 16},
                                "grid_cols": {"type": "integer", "minimum": 1, "maximum": 64, "default": 16},
                            },
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "move_joints",
                        "description": f"Move LeKiwi arm joints to target angles in degrees. Joints: {', '.join(self._all_arm_joints)}.",
                        "kind": "primitive",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "targets": {
                                    "type": "object",
                                    "description": "joint name -> degrees",
                                    "additionalProperties": {"type": "number"},
                                },
                                "duration_s": {
                                    "type": "number",
                                    "minimum": min_dur,
                                    "maximum": max_dur,
                                    "default": arm_default_dur,
                                },
                            },
                            "required": ["targets"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "move_pose",
                        "description": "Move the LeKiwi end-effector to a base-frame Cartesian pose (x_m, y_m, z_m) solved via DLS IK.",
                        "kind": "primitive",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "x_m": {"type": "number"},
                                "y_m": {"type": "number"},
                                "z_m": {"type": "number"},
                                "quat_wxyz": {
                                    "type": "array",
                                    "items": {"type": "number"},
                                    "minItems": 4,
                                    "maxItems": 4,
                                },
                                "rpy_deg": {
                                    "type": "array",
                                    "items": {"type": "number"},
                                    "minItems": 3,
                                    "maxItems": 3,
                                },
                                "frame": {"type": "string", "enum": ["base"], "default": "base"},
                                "duration_s": {
                                    "type": "number",
                                    "minimum": min_dur,
                                    "maximum": max_dur,
                                    "default": arm_default_dur,
                                },
                            },
                            "required": ["x_m", "y_m", "z_m"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "move_delta",
                        "description": "Move the LeKiwi end-effector by a base-frame displacement (dx_m, dy_m, dz_m) solved via DLS IK.",
                        "kind": "primitive",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "dx_m": {"type": "number"},
                                "dy_m": {"type": "number"},
                                "dz_m": {"type": "number"},
                                "quat_wxyz": {
                                    "type": "array",
                                    "items": {"type": "number"},
                                    "minItems": 4,
                                    "maxItems": 4,
                                },
                                "rpy_deg": {
                                    "type": "array",
                                    "items": {"type": "number"},
                                    "minItems": 3,
                                    "maxItems": 3,
                                },
                                "frame": {"type": "string", "enum": ["base"], "default": "base"},
                                "duration_s": {
                                    "type": "number",
                                    "minimum": min_dur,
                                    "maximum": max_dur,
                                    "default": arm_default_dur,
                                },
                            },
                            "required": ["dx_m", "dy_m", "dz_m"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "set_gripper",
                        "description": "Open or close the LeKiwi gripper: 0 = fully closed, 100 = fully open.",
                        "kind": "primitive",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "percent": {"type": "number", "minimum": 0.0, "maximum": 100.0},
                                "duration_s": {
                                    "type": "number",
                                    "minimum": min_dur,
                                    "maximum": max_dur,
                                    "default": 0.8,
                                },
                            },
                            "required": ["percent"],
                            "additionalProperties": False,
                        },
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
        self,
        token: int,
        vx: float,
        vy: float,
        wz: float,
        control_guard: Any,
        vz: float = 0.0,
        *,
        expected_epoch: int | None = None,
    ) -> bool:
        self._check_supervision_active()
        wrote = True
        with control_guard():
            def _send() -> None:
                nonlocal wrote
                with self._cmd_lock:
                    if expected_epoch is not None:
                        with self._sp_lock:
                            if (
                                self._sp_epoch != expected_epoch
                                or self._sp_stop.is_set()
                                or self._preempt_requested.is_set()
                                or self._stopping_or_preempting > 0
                            ):
                                wrote = False
                                return
                    if vx != 0.0 or vy != 0.0 or vz != 0.0 or wz != 0.0:
                        self._stop_window.mark_motion_dispatched()
                    if vz != 0.0 or self._is_aerial:
                        self._transport.publish_cmd_vel(vx, vy, wz, vz=vz)
                    else:
                        self._transport.publish_cmd_vel(vx, vy, wz)

            self.dispatch.write(token, _send)
        return wrote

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

    def _zero_velocity_burst(self, abort_event: threading.Event | None = None) -> None:
        if not self._transport.is_connected():
            return
        count = int(self.settings["hold_burst_count"])
        interval = float(self.settings["hold_burst_interval_s"])
        for idx in range(count):
            if abort_event is not None and abort_event.is_set():
                return
            with self._cmd_lock:
                try:
                    self._transport.publish_cmd_vel(0.0, 0.0, 0.0)
                except Exception:
                    return
            if idx + 1 < count and interval > 0.0:
                if abort_event is not None:
                    if abort_event.wait(timeout=interval):
                        return
                else:
                    time.sleep(interval)
        self._zero_bursts += 1

    def _confirm_stop(
        self,
        timeout_s: float | None = None,
        abort_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        budget = float(self.settings["hold_settle_s"]) if timeout_s is None else float(timeout_s)
        deadline = time.monotonic() + max(0.0, budget)
        poll = min(0.05, max(0.005, float(self.settings["watchdog_poll_s"])))
        while True:
            snap = self._stop_window.snapshot()
            if snap["stop_confirmed"]:
                return snap
            if abort_event is not None and abort_event.is_set():
                return snap
            if time.monotonic() >= deadline:
                return snap
            if self._transport.is_connected():
                with self._cmd_lock:
                    try:
                        self._transport.publish_cmd_vel(0.0, 0.0, 0.0)
                    except Exception:
                        pass
            if abort_event is not None:
                if abort_event.wait(timeout=poll):
                    return self._stop_window.snapshot()
            else:
                time.sleep(poll)

    def _emit_decelerating(self, progress_cb: Any = None) -> None:
        with self._sp_lock:
            self._motion_phase = "decelerating"
            cb = progress_cb or self._active_progress_cb
        if cb is not None:
            try:
                cb(1.0, "decelerating")
            except Exception:
                pass

    def _should_abort_or_preempt(self, stop: threading.Event) -> bool:
        return bool(stop.is_set() or self._preempt_requested.is_set())

    def _wait_stop_or_preempt(self, stop: threading.Event, timeout_s: float) -> bool:
        if timeout_s <= 0.0:
            return self._should_abort_or_preempt(stop)
        deadline = time.monotonic() + float(timeout_s)
        while True:
            if self._should_abort_or_preempt(stop):
                return True
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return self._should_abort_or_preempt(stop)
            if self._sp_wake.wait(timeout=min(rem, 0.02)):
                self._sp_wake.clear()
                if self._should_abort_or_preempt(stop):
                    return True

    def _stop_setpoint_thread(self) -> bool:
        with self._sp_lock:
            self._sp_active = False
            self._sp_epoch += 1
            self._sp_stop.set()
            self._sp_wake.set()
            th = self._sp_thread
        if th is not None and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=0.5)
        with self.execution._lock:
            exec_running = bool(self.execution.status().get("running"))
            with self._sp_lock:
                alive = th is not None and th.is_alive() and threading.current_thread() is not th
                if self._sp_thread is th and not alive:
                    self._sp_thread = None
                if self._motion_phase == "moving" and not exec_running:
                    self._motion_phase = "idle"
                return not (self._sp_thread is not None and self._sp_thread.is_alive())

    def _parse_velocity_target(self, target: Mapping[str, Any]) -> tuple[bool, tuple[float, float, float, float] | None, str]:
        if not isinstance(target, Mapping) or not target:
            return False, None, "target must be a non-empty object"
        allowed = {"vx", "vy", "vz", "wz", "vx_m_s", "vy_m_s", "vz_m_s", "wz_rad_s"}
        unknown = set(target) - allowed
        if unknown:
            return False, None, f"unsupported velocity setpoint fields: {', '.join(sorted(unknown))}"

        def _pick(primary: str, alias: str) -> float:
            raw = target.get(primary, target.get(alias, 0.0))
            if raw is None:
                return 0.0
            if not _is_real_number(raw):
                raise ValueError(f"{primary} must be a finite number")
            return float(raw)

        try:
            vx = _pick("vx_m_s", "vx")
            vy = _pick("vy_m_s", "vy")
            vz = _pick("vz_m_s", "vz")
            wz = _pick("wz_rad_s", "wz")
        except ValueError as exc:
            return False, None, str(exc)

        if not self._is_aerial and abs(vz) > 1e-9:
            return False, None, "vz is only supported on aerial_quadrotor"

        max_vx = float(self.settings["max_linear_x_m_s"])
        max_vy = float(self.settings["max_linear_y_m_s"])
        max_vz = float(self.settings["max_linear_z_m_s"])
        max_wz = float(self.settings["max_angular_z_rad_s"])
        vx = max(-max_vx, min(max_vx, vx))
        vy = max(-max_vy, min(max_vy, vy))
        vz = max(-max_vz, min(max_vz, vz)) if self._is_aerial else 0.0
        wz = max(-max_wz, min(max_wz, wz))
        return True, (vx, vy, vz, wz), ""

    def _slew_twist(
        self,
        cur: tuple[float, float, float, float],
        target: tuple[float, float, float, float],
        dt_s: float,
    ) -> tuple[float, float, float, float]:
        dt = min(0.25, max(1e-4, float(dt_s)))
        dv_lin = float(self.settings["max_linear_accel_m_s2"]) * dt
        dv_vert = float(self.settings["max_vertical_accel_m_s2"]) * dt
        dw_ang = float(self.settings["max_angular_accel_rad_s2"]) * dt

        def _step(c: float, t: float, max_d: float) -> float:
            d = t - c
            if abs(d) > max_d:
                return c + math.copysign(max_d, d)
            return t

        return (
            _step(cur[0], target[0], dv_lin),
            _step(cur[1], target[1], dv_lin),
            _step(cur[2], target[2], dv_vert),
            _step(cur[3], target[3], dw_ang),
        )

    def _run_setpoint_loop(
        self,
        token: int,
        stop: threading.Event,
        control_guard: Any,
        *,
        max_end: float | None = None,
        progress_cb: Any = None,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        rate_hz = min(50.0, max(20.0, float(self.settings["control_rate_hz"])))
        period = 1.0 / rate_hz
        next_tick = time.monotonic()
        ticks = 0
        brake_events = 0
        geofence_events = 0
        stop_reason = "stopped"

        with self._sp_lock:
            cur_twist = self._last_cmd_twist
            last_cmd_mono = self._last_cmd_mono or next_tick

        while True:
            with self._sp_lock:
                epoch_lost = expected_epoch is not None and self._sp_epoch != expected_epoch
                stop_req = stop.is_set() or self._sp_stop.is_set() or self._preempt_requested.is_set() or epoch_lost
                preempted = self._preempt_requested.is_set()
                target_twist = self._sp_target
                deadline = self._sp_deadline
                now = time.monotonic()
                if stop_req:
                    stop_reason = "preempt" if preempted else "cancelled"
                    if not epoch_lost:
                        self._sp_active = False
                        self._last_cmd_twist = (0.0, 0.0, 0.0, 0.0)
                        if not self._sp_stop.is_set() and self._stopping_or_preempting == 0:
                            self._motion_phase = "decelerating"
                    break
                if now >= deadline:
                    stop_reason = "deadman_ttl_expired"
                    self._sp_active = False
                    self._last_cmd_twist = (0.0, 0.0, 0.0, 0.0)
                    if not self._sp_stop.is_set() and self._stopping_or_preempting == 0:
                        self._motion_phase = "decelerating"
                    break
                if max_end is not None and now >= max_end:
                    stop_reason = "duration_complete"
                    self._sp_active = False
                    self._last_cmd_twist = (0.0, 0.0, 0.0, 0.0)
                    if not self._sp_stop.is_set() and self._stopping_or_preempting == 0:
                        self._motion_phase = "decelerating"
                    break

            dt_s = max(1e-4, now - last_cmd_mono)
            last_cmd_mono = now
            cmd_vx, cmd_vy, cmd_vz, cmd_wz = self._slew_twist(cur_twist, target_twist, dt_s)

            if self._is_aerial:
                odom = self._transport.latest_odom()
                rng_now = self._transport.latest_range_down()
                cmd_vx, cmd_vy, cmd_vz, fence = self._apply_aerial_geofence(
                    odom, cmd_vx, cmd_vy, cmd_vz, rng=rng_now
                )
                if fence is not None:
                    geofence_events += 1
            else:
                blocked, _clearance, _dir = self._check_lidar_brake(cmd_vx, cmd_vy)
                if blocked:
                    cmd_vx = 0.0
                    cmd_vy = 0.0
                    brake_events += 1

            try:
                wrote = self._write_velocity(
                    token,
                    cmd_vx,
                    cmd_vy,
                    cmd_wz,
                    control_guard,
                    vz=cmd_vz,
                    expected_epoch=expected_epoch,
                )
            except InterruptedError:
                with self._sp_lock:
                    epoch_lost = expected_epoch is not None and self._sp_epoch != expected_epoch
                    if not epoch_lost:
                        self._sp_active = False
                        self._last_cmd_twist = (0.0, 0.0, 0.0, 0.0)
                        if not self._sp_stop.is_set() and self._stopping_or_preempting == 0:
                            self._motion_phase = "decelerating"
                stop_reason = "dispatch_revoked"
                break
            if not wrote:
                with self._sp_lock:
                    epoch_lost = expected_epoch is not None and self._sp_epoch != expected_epoch
                    preempted = self._preempt_requested.is_set()
                    if not epoch_lost:
                        self._sp_active = False
                        self._last_cmd_twist = (0.0, 0.0, 0.0, 0.0)
                        if not self._sp_stop.is_set() and self._stopping_or_preempting == 0:
                            self._motion_phase = "decelerating"
                    stop_reason = "preempt" if preempted else "cancelled"
                break
            cur_twist = (cmd_vx, cmd_vy, cmd_vz, cmd_wz)
            with self._sp_lock:
                if expected_epoch is None or self._sp_epoch == expected_epoch:
                    self._last_cmd_twist = cur_twist
                    self._last_cmd_mono = last_cmd_mono
            ticks += 1

            next_tick += period
            now_after = time.monotonic()
            if next_tick < now_after:
                next_tick = now_after
            while True:
                with self._sp_lock:
                    epoch_lost = expected_epoch is not None and self._sp_epoch != expected_epoch
                    stop_req = stop.is_set() or self._sp_stop.is_set() or self._preempt_requested.is_set() or epoch_lost
                    deadline = self._sp_deadline
                if stop_req:
                    break
                now_w = time.monotonic()
                rem = min(next_tick - now_w, deadline - now_w)
                if max_end is not None:
                    rem = min(rem, max_end - now_w)
                if rem <= 0.0:
                    break
                if self._sp_wake.wait(timeout=rem):
                    self._sp_wake.clear()

        return {
            "stop_reason": stop_reason,
            "ticks": ticks,
            "brake_events": brake_events,
            "geofence_events": geofence_events,
        }

    def _standalone_setpoint_loop(self, token: int, epoch: int) -> None:
        my_thread = threading.current_thread()

        def _owns_transition() -> bool:
            return (
                self._sp_thread is my_thread
                and self._sp_epoch == epoch
                and not self._sp_active
                and self._stopping_or_preempting == 0
                and not self._preempt_requested.is_set()
                and not self._sp_stop.is_set()
            )

        try:
            outcome = self._run_setpoint_loop(
                token,
                self._sp_stop,
                nullcontext,
                expected_epoch=epoch,
            )
            reason = outcome["stop_reason"]
            if reason in ("deadman_ttl_expired", "duration_complete"):
                cb = None
                with self._sp_lock:
                    owns = _owns_transition()
                    if owns:
                        self._motion_phase = "decelerating"
                        cb = self._active_progress_cb
                if owns:
                    if cb is not None:
                        try:
                            cb(1.0, "decelerating")
                        except Exception:
                            pass
                    self._zero_velocity_burst(abort_event=self._sp_stop)
                    with self._sp_lock:
                        owns = _owns_transition()
                    if owns:
                        ev = self._confirm_stop(
                            timeout_s=min(float(self.settings["hold_settle_s"]), 1.5),
                            abort_event=self._sp_stop,
                        )
                        ev = {**ev, "reason": reason}
                        with self._sp_lock:
                            if _owns_transition():
                                self._last_stop_evidence = dict(ev)
                                self._motion_phase = "settled" if ev.get("stop_confirmed") else "idle"
        finally:
            with self.execution._lock:
                exec_running = bool(self.execution.status().get("running"))
                with self._sp_lock:
                    if self._sp_thread is my_thread:
                        self._sp_thread = None
                    if (
                        self._sp_epoch == epoch
                        and not self._sp_active
                        and self._stopping_or_preempting == 0
                        and not self._preempt_requested.is_set()
                        and not self._sp_stop.is_set()
                        and self._motion_phase == "decelerating"
                        and not exec_running
                    ):
                        self._motion_phase = "idle"

    def setpoint(
        self,
        *,
        execution_id: str = "default",
        seq: int = 0,
        ttl_ms: float = 250.0,
        target: dict | None = None,
        latest_frame_seq: int | None = None,
    ) -> dict[str, Any]:
        if self.held:
            return {"ok": False, "held": True, "message": "Runtime is held"}
        if not self._prepared:
            return {"ok": False, "message": "prepare the runtime before commanding motion"}
        if type(seq) is not int or seq < 0:
            return {"ok": False, "message": "seq must be a non-negative integer"}
        if not _is_real_number(ttl_ms) or float(ttl_ms) <= 0.0:
            return {"ok": False, "message": "ttl_ms must be finite and positive"}
        ok_t, parsed_target, err_msg = self._parse_velocity_target(target or {})
        if not ok_t or parsed_target is None:
            return {"ok": False, "message": err_msg}

        exec_id = str(execution_id or "default")
        exec_st = self.execution.status()
        if exec_st.get("running") and exec_st.get("name") != "stream_velocity":
            return {"ok": False, "message": f"another execution ({exec_st.get('name')}) is active"}

        is_stream_exec = bool(exec_st.get("running") and exec_st.get("name") == "stream_velocity")
        token: int | None = None
        if not is_stream_exec:
            try:
                token = self.dispatch.token()
            except RuntimeError as exc:
                return {"ok": False, "message": str(exc)}

        old_th: threading.Thread | None = None
        with self._sp_lock:
            if self.held:
                return {"ok": False, "held": True, "message": "Runtime is held"}
            if self._stopping_or_preempting > 0:
                return {"ok": False, "message": "runtime is stopping/preempting"}
            if self._sp_active and seq <= self._sp_seq_by_exec.get(exec_id, -1):
                return {"ok": False, "message": "stale setpoint seq"}
            if not is_stream_exec and self._sp_thread is not None and self._sp_thread.is_alive() and not self._sp_active:
                old_th = self._sp_thread
                self._sp_epoch += 1
                self._sp_stop.set()
                self._sp_wake.set()
        if old_th is not None and threading.current_thread() is not old_th:
            old_th.join(timeout=0.5)
        with self.execution._lock, self.dispatch._lock:
            if self.held:
                return {"ok": False, "held": True, "message": "Runtime is held"}
            cur_exec_st = self.execution.status()
            if cur_exec_st.get("running") and cur_exec_st.get("name") != "stream_velocity":
                return {"ok": False, "message": f"another execution ({cur_exec_st.get('name')}) is active"}
            cur_is_stream = bool(cur_exec_st.get("running") and cur_exec_st.get("name") == "stream_velocity")
            if not cur_is_stream:
                try:
                    token = self.dispatch.token()
                except RuntimeError as exc:
                    return {"ok": False, "message": str(exc)}
            with self._sp_lock:
                if self._stopping_or_preempting > 0:
                    return {"ok": False, "message": "runtime is stopping/preempting"}
                if cur_is_stream:
                    if not (self._sp_active and self._motion_phase == "moving"):
                        return {"ok": False, "message": "stream_velocity is decelerating and cannot accept new setpoints"}
                if self._sp_active and seq <= self._sp_seq_by_exec.get(exec_id, -1):
                    return {"ok": False, "message": "stale setpoint seq"}
                if not cur_is_stream:
                    if self._sp_thread is old_th and (old_th is None or not old_th.is_alive()):
                        self._sp_thread = None
                    if self._sp_thread is not None and self._sp_thread.is_alive() and not self._sp_active:
                        return {"ok": False, "message": "previous setpoint servo still stopping"}
                self._sp_seq_by_exec[exec_id] = seq
                self._sp_exec_id = exec_id
                if not cur_is_stream:
                    self._sp_exec_name = "setpoint"
                self._sp_arm_only = False
                self._last_action_arm_only = False
                self._last_stop_evidence = None
                if parsed_target != (0.0, 0.0, 0.0, 0.0) or self._last_cmd_twist != (0.0, 0.0, 0.0, 0.0):
                    self._stop_window.mark_motion_dispatched()
                self._sp_target = parsed_target
                self._sp_deadline = time.monotonic() + float(ttl_ms) / 1000.0
                self._sp_latest_frame_seq = latest_frame_seq
                self._sp_active = True
                self._motion_phase = "moving"
                self._preempt_requested.clear()
                self._sp_stop.clear()
                self._sp_wake.set()
                if not cur_is_stream and (self._sp_thread is None or not self._sp_thread.is_alive()):
                    assert token is not None
                    self._sp_epoch += 1
                    ep = self._sp_epoch
                    th = threading.Thread(
                        target=self._standalone_setpoint_loop,
                        args=(token, ep),
                        name="ros2-setpoint-servo",
                        daemon=True,
                    )
                    self._sp_thread = th
                    th.start()

        return {
            "ok": True,
            "execution_id": exec_id,
            "seq": seq,
            "ttl_ms": float(ttl_ms),
            "latest_frame_seq": latest_frame_seq,
        }

    def preempt(self, *, mode: str = "early_stop", reason: str = "preempt") -> dict[str, Any]:
        """Softly stop active motion without execution.cancel() or revoking token/armed."""
        if mode not in ("early_stop", "retarget"):
            return {"ok": False, "message": f"unsupported preempt mode {mode!r}"}
        if self.held:
            ev = self.status().get("stop_evidence") or {"stop_confirmed": False, "stop_state": "stop_unconfirmed"}
            return {
                "ok": False,
                "held": True,
                "mode": mode,
                "reason": reason,
                "stop_confirmed": bool(ev.get("stop_confirmed")),
                "stop_state": str(ev.get("stop_state", "stop_unconfirmed")),
                "stop_evidence": ev,
                "message": "Runtime is held",
            }

        entered = False
        try:
            with self._sp_lock:
                if not self.held:
                    self._stopping_or_preempting += 1
                    entered = True
                    self._motion_phase = "decelerating"
                    progress_cb = self._active_progress_cb
                    arm_only = self._sp_arm_only
                    self._sp_epoch += 1
                    self._preempt_requested.set()
                    self._sp_stop.set()
                    self._sp_wake.set()
                    self._sp_active = False
                    self._sp_target = (0.0, 0.0, 0.0, 0.0)
                    sp_thread = self._sp_thread
                    if mode == "early_stop":
                        self._sp_seq_by_exec.clear()
            if not entered:
                ev = self.status().get("stop_evidence") or {"stop_confirmed": False, "stop_state": "stop_unconfirmed"}
                return {
                    "ok": False,
                    "held": True,
                    "mode": mode,
                    "reason": reason,
                    "stop_confirmed": bool(ev.get("stop_confirmed")),
                    "stop_state": str(ev.get("stop_state", "stop_unconfirmed")),
                    "stop_evidence": ev,
                    "message": "Runtime is held",
                }

            if progress_cb is not None:
                try:
                    progress_cb(1.0, "decelerating")
                except Exception:
                    pass

            if sp_thread is not None and sp_thread.is_alive() and threading.current_thread() is not sp_thread:
                sp_thread.join(timeout=0.5)

            settle_budget = min(float(self.settings["hold_settle_s"]), 1.5)
            with self.execution._lock:
                worker = self.execution._worker
            if worker is not None and worker.is_alive() and threading.current_thread() is not worker:
                worker.join(timeout=settle_budget)

            if arm_only and self._is_manipulator:
                evidence = self._halt_and_verify_arm_stop(reason)
            else:
                self._zero_velocity_burst()
                evidence = self._confirm_stop(timeout_s=settle_budget)
                evidence = {**evidence, "reason": reason}

            with self.execution._lock:
                exec_running = bool(self.execution.status().get("running"))
                with self._sp_lock:
                    self._last_cmd_twist = (0.0, 0.0, 0.0, 0.0)
                    self._last_stop_evidence = dict(evidence)
                    self._last_action_arm_only = bool(arm_only and self._is_manipulator)
                    self._motion_phase = "settled" if evidence.get("stop_confirmed") else "idle"
                    if self._sp_thread is sp_thread and (sp_thread is None or not sp_thread.is_alive()):
                        self._sp_thread = None
                    if self._stopping_or_preempting <= 1 and not exec_running:
                        self._preempt_requested.clear()
                        self._sp_stop.clear()
                        self._sp_arm_only = False
        finally:
            if entered:
                with self._sp_lock:
                    self._stopping_or_preempting = max(0, self._stopping_or_preempting - 1)

        confirmed = bool(evidence.get("stop_confirmed"))
        return {
            "ok": confirmed,
            "mode": mode,
            "reason": reason,
            "held": False,
            "motion_phase": "decelerating",
            "decelerating": True,
            "stop_confirmed": confirmed,
            "stop_state": str(evidence.get("stop_state", "stop_unconfirmed")),
            "stop_evidence": evidence,
            "message": f"preempted ({mode}: {reason})" if confirmed else f"preempt stop unconfirmed ({evidence.get('stop_state')})",
        }

    # -- Depth & Geometry Tools (kind="read") ------------------------------------------------
    def _canonical_camera(self, camera: str) -> str:
        raw = str(camera or "").strip()
        if not raw:
            raise ValueError("camera name is required")
        cand = raw if raw.startswith("camera:") else f"camera:{raw}"
        bare = raw.removeprefix("camera:")
        alias_bare = {
            "front_camera": "front",
            "wrist_camera": "wrist",
        }.get(bare, bare)
        alias_cand = f"camera:{alias_bare}"
        for candidate in (raw, cand, bare, alias_cand, alias_bare):
            if candidate in self._camera_names:
                return candidate
        raise KeyError(f"unknown camera {camera!r}; available: {self._camera_names}")

    def _load_calibration_map(self) -> dict[str, Any] | None:
        raw_cal = self.settings.get("calibration") or self.settings.get("calibration_path")
        if raw_cal is None:
            env_cal = os.environ.get("NERV_CALIBRATION_PATH", "").strip()
            raw_cal = env_cal or None
        if raw_cal is None:
            return None
        return _load_and_validate_calibration(raw_cal)

    def _camera_transform_base_from_ros_optical(
        self, cam_name: str, *, require_joints_for_wrist: bool = True
    ) -> tuple[np.ndarray, dict[str, Any]]:
        bare = cam_name.removeprefix("camera:")
        cal = self._load_calibration_map()
        if cal is not None:
            cams = cal["cameras"]
            key = cam_name if cam_name in cams else (bare if bare in cams else f"camera:{bare}")
            if key not in cams:
                raise KeyError(f"camera {cam_name!r} missing from calibration")
            entry = cams[key]
            if entry["mount"] == "fixed":
                t_bc = np.asarray(entry["transform_base_from_camera"], dtype=np.float64)
            else:
                q_map = self._read_arm_joints()
                q_arr = [float(q_map[jn]) for jn in self._arm_joint_names]
                t_ee_cam = np.asarray(entry["transform_ee_from_camera"], dtype=np.float64)
                t_bc = self._arm_kin.fk(q_arr, frame="base") @ t_ee_cam
            if entry["convention"] == "opengl":
                t_ros_opt = t_bc @ ros_optical_to_opengl_transform()
            else:
                t_ros_opt = t_bc
            optics = {
                k: v
                for k, v in entry.items()
                if k not in ("transform_base_from_camera", "transform_ee_from_camera")
            }
            optics["convention"] = "ros_optical"
            return t_ros_opt, optics

        if bare in ("wrist", "wrist_camera", "wrist_cam"):
            if require_joints_for_wrist:
                q_map = self._read_arm_joints()
                q_arr = [float(q_map[jn]) for jn in self._arm_joint_names]
            else:
                try:
                    q_map = self._read_arm_joints()
                    q_arr = [float(q_map[jn]) for jn in self._arm_joint_names]
                except Exception:
                    q_arr = [0.0] * len(self._arm_joint_names)
            t_opengl = self._arm_kin.wrist_camera_pose(q_arr, frame="base")
            fovy_deg = float(self._arm_kin.WRIST_CAMERA_FOVY_DEG)
        elif bare in ("front", "front_camera"):
            t_opengl = self._arm_kin.front_camera_pose(frame="base")
            fovy_deg = float(self._arm_kin.FRONT_CAMERA_FOVY_DEG)
        else:
            raise KeyError(f"no camera kinematics model for {cam_name!r}")

        t_base_from_ros_optical = t_opengl @ ros_optical_to_opengl_transform()
        return t_base_from_ros_optical, {
            "camera": cam_name,
            "frame": "base",
            "convention": "ros_optical",
            "fovy_deg": fovy_deg,
        }

    def deproject_pixel(
        self,
        camera: str,
        u: Any,
        v: Any,
        *,
        radius_px: Any = 0,
    ) -> dict[str, Any]:
        """Deproject image pixel ``(u, v)`` using live metric depth into ``frame='base'``."""
        try:
            cam_name = self._canonical_camera(camera)
        except (KeyError, ValueError) as exc:
            return {
                "ok": False,
                "camera": str(camera),
                "u": 0.0,
                "v": 0.0,
                "x_base": 0.0,
                "y_base": 0.0,
                "z_base": 0.0,
                "depth_m": 0.0,
                "valid": False,
                "frame": "base",
                "reason": str(exc),
            }

        if isinstance(u, (bool, np.bool_)) or isinstance(v, (bool, np.bool_)):
            return pinhole_deproject_pixel(u, v, 0.0, width=640, height=480, fovy_deg=65.0, camera=cam_name)
        try:
            u_f = float(u)
            v_f = float(v)
        except (TypeError, ValueError, OverflowError):
            return pinhole_deproject_pixel(u, v, 0.0, width=640, height=480, fovy_deg=65.0, camera=cam_name)

        if isinstance(radius_px, (bool, np.bool_)) or not isinstance(radius_px, (int, np.integer)) or int(radius_px) < 0 or int(radius_px) > 16:
            return {
                "ok": False,
                "camera": cam_name,
                "u": u_f if math.isfinite(u_f) else 0.0,
                "v": v_f if math.isfinite(v_f) else 0.0,
                "x_base": 0.0,
                "y_base": 0.0,
                "z_base": 0.0,
                "depth_m": 0.0,
                "valid": False,
                "frame": "base",
                "reason": "radius_px must be an integer in [0, 16]",
            }
        r_px = int(radius_px)

        depth_frame = self._transport.latest_depth(cam_name)
        max_age = float(self.settings["max_sensor_age_s"])
        if depth_frame is None or (time.monotonic() - depth_frame.wall_mono) > max_age:
            return {
                "ok": False,
                "camera": cam_name,
                "u": u_f if math.isfinite(u_f) else 0.0,
                "v": v_f if math.isfinite(v_f) else 0.0,
                "x_base": 0.0,
                "y_base": 0.0,
                "z_base": 0.0,
                "depth_m": 0.0,
                "valid": False,
                "frame": "base",
                "reason": "no fresh depth frame",
            }

        try:
            t_bc, optics = self._camera_transform_base_from_ros_optical(cam_name, require_joints_for_wrist=True)
        except Exception as exc:
            return {
                "ok": False,
                "camera": cam_name,
                "u": u_f if math.isfinite(u_f) else 0.0,
                "v": v_f if math.isfinite(v_f) else 0.0,
                "x_base": 0.0,
                "y_base": 0.0,
                "z_base": 0.0,
                "depth_m": 0.0,
                "valid": False,
                "frame": "base",
                "reason": str(exc),
            }

        depth_arr = np.asarray(depth_frame.depth_m, dtype=np.float32)
        h, w = int(depth_arr.shape[0]), int(depth_arr.shape[1])
        ci = self._transport.latest_camera_info(cam_name)
        ci_fresh = ci is not None and (time.monotonic() - ci.wall_mono) <= max_age and ci.width == w and ci.height == h
        fx = ci.fx if ci_fresh else optics.get("fx")
        fy = ci.fy if ci_fresh else optics.get("fy")
        cx = ci.cx if ci_fresh else optics.get("cx")
        cy = ci.cy if ci_fresh else optics.get("cy")
        fovy_deg = optics.get("fovy_deg", 65.0)

        if math.isfinite(u_f) and math.isfinite(v_f) and 0.0 <= u_f < float(w) and 0.0 <= v_f < float(h):
            ui = min(w - 1, max(0, int(round(u_f))))
            vi = min(h - 1, max(0, int(round(v_f))))
            if r_px == 0:
                depth_m = float(depth_arr[vi, ui])
            else:
                patch = depth_arr[max(0, vi - r_px) : min(h, vi + r_px + 1), max(0, ui - r_px) : min(w, ui + r_px + 1)]
                valid_vals = patch[np.isfinite(patch) & (patch > 0.0)]
                depth_m = float(np.median(valid_vals)) if valid_vals.size > 0 else 0.0
        else:
            depth_m = 0.0

        res = pinhole_deproject_pixel(
            u_f,
            v_f,
            depth_m,
            width=w,
            height=h,
            fovy_deg=fovy_deg,
            fx=fx,
            fy=fy,
            cx=cx,
            cy=cy,
            T_base_from_camera=t_bc,
            convention="ros_optical",
            camera=cam_name,
        )
        _check_no_world_leakage(res, "deproject_pixel")
        return res

    def fk_reachability_mask(
        self,
        camera: str = "camera:front",
        grid_rows: int = 16,
        grid_cols: int = 16,
    ) -> dict[str, Any]:
        """Compute deterministic base-frame FK reachability mask projected into ``camera``."""
        for label, raw_val in (("grid_rows", grid_rows), ("grid_cols", grid_cols)):
            if isinstance(raw_val, (bool, np.bool_)) or not isinstance(raw_val, (int, np.integer)):
                return {
                    "ok": False,
                    "camera": str(camera),
                    "frame": "base",
                    "reason": f"{label} must be an integer in [1, 64]",
                }
            iv = int(raw_val)
            if iv < 1 or iv > 64:
                return {
                    "ok": False,
                    "camera": str(camera),
                    "frame": "base",
                    "reason": f"{label} must be in [1, 64], got {iv}",
                }
        try:
            cam_name = self._canonical_camera(camera)
            t_bc, optics = self._camera_transform_base_from_ros_optical(cam_name, require_joints_for_wrist=True)
        except Exception as exc:
            return {"ok": False, "camera": str(camera), "frame": "base", "reason": str(exc)}

        max_age = float(self.settings["max_sensor_age_s"])
        ci = self._transport.latest_camera_info(cam_name)
        ci_fresh = ci is not None and (time.monotonic() - ci.wall_mono) <= max_age
        depth_frame = self._transport.latest_depth(cam_name)
        cam_frame = self._transport.latest_camera(cam_name)

        if ci_fresh:
            w, h = ci.width, ci.height
            fx, fy, cx, cy = ci.fx, ci.fy, ci.cx, ci.cy
        else:
            fx = optics.get("fx")
            fy = optics.get("fy")
            cx = optics.get("cx")
            cy = optics.get("cy")
            if depth_frame is not None:
                h, w = int(depth_frame.depth_m.shape[0]), int(depth_frame.depth_m.shape[1])
            elif cam_frame is not None:
                h, w = int(cam_frame.rgb.shape[0]), int(cam_frame.rgb.shape[1])
            else:
                w = int(optics.get("width") or 640)
                h = int(optics.get("height") or 480)

        res = sdk_fk_reachability_mask(
            self._arm_kin,
            t_bc,
            width=w,
            height=h,
            fovy_deg=optics.get("fovy_deg", 65.0),
            fx=fx,
            fy=fy,
            cx=cx,
            cy=cy,
            convention="ros_optical",
            camera=cam_name,
            grid_rows=int(grid_rows),
            grid_cols=int(grid_cols),
        )
        _check_no_world_leakage(res, "fk_reachability_mask")
        return res

    # -- LeKiwi 6-Axis Arm Helpers -----------------------------------------------------------
    def _read_arm_joints(self, *, max_age_s: float | None = None) -> dict[str, float]:
        joints = self._transport.latest_joints()
        max_age = float(self.settings["max_sensor_age_s"]) if max_age_s is None else float(max_age_s)
        if joints is None or (time.monotonic() - joints.wall_mono) > max_age:
            raise RuntimeError("fresh /joint_states is required for arm operation")
        if len(joints.names) != len(joints.positions):
            raise RuntimeError("malformed /joint_states message")
        pos_by_name = {str(n): float(p) for n, p in zip(joints.names, joints.positions)}
        missing = [jn for jn in self._all_arm_joints if jn not in pos_by_name]
        if missing:
            raise RuntimeError(f"fresh /joint_states missing arm joints: {missing}")
        out: dict[str, float] = {}
        for jn in self._all_arm_joints:
            val = pos_by_name[jn]
            if not math.isfinite(val):
                raise RuntimeError(f"non-finite /joint_states reading for {jn!r}")
            out[jn] = val
        return out

    def _read_arm_joint_velocities(self) -> tuple[dict[str, float] | None, float]:
        joints = self._transport.latest_joints()
        max_age = float(self.settings["max_sensor_age_s"])
        if joints is None or (time.monotonic() - joints.wall_mono) > max_age:
            return None, 0.0
        if not joints.velocities or len(joints.velocities) != len(joints.names):
            return None, float(joints.stamp_s)
        vel_by_name = {str(n): float(v) for n, v in zip(joints.names, joints.velocities)}
        out: dict[str, float] = {}
        for jn in self._all_arm_joints:
            val = vel_by_name.get(jn)
            if val is None or not math.isfinite(val):
                return None, float(joints.stamp_s)
            out[jn] = val
        return out, float(joints.stamp_s)

    def _clamp_arm_joint(self, joint_name: str, value_rad: float) -> float:
        lo, hi = self._arm_limits[joint_name]
        return min(max(float(value_rad), lo), hi)

    def _gripper_rad_from_percent(self, percent: float) -> float:
        lo, hi = self._arm_limits[ARM_GRIPPER_NAME]
        pct = min(max(float(percent), 0.0), 100.0)
        return lo + (hi - lo) * (pct / 100.0)

    def _gripper_percent_from_rad(self, rad: float) -> float:
        lo, hi = self._arm_limits[ARM_GRIPPER_NAME]
        if hi == lo:
            return 0.0
        return 100.0 * (float(rad) - lo) / (hi - lo)

    def _write_arm_targets(
        self, token: int, goal_map: Mapping[str, float], control_guard: Any
    ) -> None:
        self._check_supervision_active()
        names = list(self._all_arm_joints)
        positions = [self._clamp_arm_joint(jn, goal_map[jn]) for jn in names]
        with control_guard():
            def _send() -> None:
                with self._cmd_lock:
                    self._arm_stop_window.mark_motion_dispatched()
                    self._transport.publish_arm_targets(names, positions)

            self.dispatch.write(token, _send)

    def _measure_arm_stop_evidence(
        self, goal_map: Mapping[str, float] | None, reason: str
    ) -> dict[str, Any]:
        max_age = float(self.settings["max_sensor_age_s"])
        joints = self._transport.latest_joints()
        if (
            joints is None
            or (time.monotonic() - joints.wall_mono) > max_age
            or len(joints.names) != len(joints.positions)
        ):
            return {
                "stop_confirmed": False,
                "stop_state": "stop_unconfirmed",
                "basis": "measured_joint_velocity",
                "reason": reason,
            }
        pos_by_name = {str(n): float(p) for n, p in zip(joints.names, joints.positions)}
        pos_map: dict[str, float] = {}
        for jn in self._all_arm_joints:
            val = pos_by_name.get(jn)
            if val is None or not math.isfinite(val):
                return {
                    "stop_confirmed": False,
                    "stop_state": "stop_unconfirmed",
                    "basis": "measured_joint_velocity",
                    "reason": reason,
                }
            pos_map[jn] = val

        err_deg = 0.0
        pos_ok = True
        if goal_map:
            err_deg = max(abs(pos_map[jn] - goal_map[jn]) / DEG for jn in goal_map if jn in pos_map)
            pos_ok = err_deg <= float(self.settings["arm_settle_tol_deg"]) * 3.0

        if len(joints.velocities) > 0:
            if len(joints.velocities) != len(joints.names):
                return {
                    "stop_confirmed": False,
                    "stop_state": "stop_unconfirmed",
                    "basis": "measured_joint_velocity",
                    "reason": reason,
                }
            vel_by_name = {str(n): float(v) for n, v in zip(joints.names, joints.velocities)}
            vel_vals: list[float] = []
            for jn in self._all_arm_joints:
                v_val = vel_by_name.get(jn)
                if v_val is None or not math.isfinite(v_val):
                    return {
                        "stop_confirmed": False,
                        "stop_state": "stop_unconfirmed",
                        "basis": "measured_joint_velocity",
                        "reason": reason,
                    }
                vel_vals.append(abs(v_val))
            vel_tol = float(self.settings["arm_stop_vel_tol_rad_s"])
            max_vel = max(vel_vals)
            vel_ok = max_vel <= vel_tol
            confirmed = bool(vel_ok and pos_ok)
            return {
                "stop_confirmed": confirmed,
                "stop_state": "stopped" if confirmed else "stop_unconfirmed",
                "basis": "measured_joint_velocity",
                "max_abs_joint_vel_rad_s": round(max_vel, 5),
                "max_error_deg": round(err_deg, 3),
                "observed_stamp_s": float(joints.stamp_s),
                "reason": reason,
            }

        win_snap = self._arm_stop_window.update(
            float(joints.stamp_s),
            pos_map,
            wall_mono=float(joints.wall_mono),
        )
        confirmed = bool(win_snap["stop_confirmed"] and pos_ok)
        return {
            **win_snap,
            "stop_confirmed": confirmed,
            "stop_state": "stopped" if confirmed else "stop_unconfirmed",
            "basis": "measured_joint_position_window",
            "max_error_deg": round(err_deg, 3),
            "reason": reason,
        }

    def _halt_and_verify_arm_stop(self, reason: str) -> dict[str, Any]:
        if self._transport.is_connected():
            try:
                cur = self._read_arm_joints()
                with self._cmd_lock:
                    self._transport.publish_arm_targets(
                        list(self._all_arm_joints),
                        [cur[jn] for jn in self._all_arm_joints],
                    )
            except Exception:
                pass
        self._arm_stop_window.mark_motion_dispatched()
        deadline = time.monotonic() + min(0.35, float(self.settings["arm_settle_timeout_s"]))
        poll = min(0.02, max(0.005, float(self.settings["watchdog_poll_s"])))
        while True:
            ev = self._measure_arm_stop_evidence(None, reason)
            if ev["stop_confirmed"] or time.monotonic() >= deadline:
                return ev
            time.sleep(poll)

    def _execute_arm_trajectory(
        self,
        name: str,
        target_subset: Mapping[str, float],
        duration_s: float,
        token: int,
        stop: threading.Event,
        control_guard: Any,
        progress_cb: Any,
    ) -> dict[str, Any]:
        with self._sp_lock:
            self._sp_arm_only = True
        self._arm_stop_window.mark_motion_dispatched()
        start_map = self._read_arm_joints()
        goal_map = dict(start_map)
        for jn, val in target_subset.items():
            goal_map[jn] = self._clamp_arm_joint(jn, val)

        rate_hz = min(50.0, max(20.0, float(self.settings["control_rate_hz"])))
        dt = 1.0 / rate_hz
        max_step = float(self.settings["arm_max_vel_rad_s"]) * dt
        n_steps = max(1, int(round(float(duration_s) * rate_hz)))
        cur_cmd = dict(start_map)
        started = time.monotonic()

        for step_idx in range(1, n_steps + 1):
            if self._should_abort_or_preempt(stop):
                break
            alpha = step_idx / n_steps
            for jn in self._all_arm_joints:
                desired = start_map[jn] + alpha * (goal_map[jn] - start_map[jn])
                diff = desired - cur_cmd[jn]
                if abs(diff) > max_step:
                    diff = math.copysign(max_step, diff)
                cur_cmd[jn] = self._clamp_arm_joint(jn, cur_cmd[jn] + diff)
            self._write_arm_targets(token, cur_cmd, control_guard)
            if progress_cb is not None and (step_idx % max(1, n_steps // 10) == 0):
                try:
                    progress_cb(alpha * 0.9, f"{name} {int(alpha * 100)}%")
                except Exception:
                    pass
            if self._wait_stop_or_preempt(stop, dt):
                break

        cancelled = stop.is_set()
        preempted = self._preempt_requested.is_set() and not cancelled
        self._emit_decelerating(progress_cb)

        if cancelled or preempted:
            evidence = self._halt_and_verify_arm_stop("preempted" if preempted else "stopped")
            try:
                end_pos = self._read_arm_joints()
            except Exception:
                end_pos = start_map
            reason = "preempted" if preempted else "stopped"
        else:
            # Ensure final target reaches goal cleanly within slew steps.
            slew_deadline = time.monotonic() + max(0.5, float(self.settings["arm_settle_timeout_s"]))
            while any(abs(goal_map[jn] - cur_cmd[jn]) > 1e-4 for jn in self._all_arm_joints):
                if self._should_abort_or_preempt(stop) or time.monotonic() >= slew_deadline:
                    break
                for jn in self._all_arm_joints:
                    diff = goal_map[jn] - cur_cmd[jn]
                    if abs(diff) > max_step:
                        diff = math.copysign(max_step, diff)
                    cur_cmd[jn] = self._clamp_arm_joint(jn, cur_cmd[jn] + diff)
                self._write_arm_targets(token, cur_cmd, control_guard)
                self._wait_stop_or_preempt(stop, dt)

            settle_deadline = time.monotonic() + float(self.settings["arm_settle_timeout_s"])
            poll = min(0.02, max(0.005, float(self.settings["watchdog_poll_s"])))
            evidence = self._measure_arm_stop_evidence(target_subset, "settled")
            while not evidence["stop_confirmed"] and time.monotonic() < settle_deadline:
                if self._should_abort_or_preempt(stop):
                    break
                time.sleep(poll)
                evidence = self._measure_arm_stop_evidence(target_subset, "settled")
            try:
                end_pos = self._read_arm_joints()
            except RuntimeError:
                end_pos = cur_cmd
            reason = "settled" if evidence["stop_confirmed"] else "settle_timeout"

        measured_deg = {jn: round(end_pos[jn] / DEG, 2) for jn in self._arm_joint_names}
        gripper_pct = round(self._gripper_percent_from_rad(end_pos[ARM_GRIPPER_NAME]), 1)
        ee_pos = self._arm_kin.fk([end_pos[jn] for jn in self._arm_joint_names], frame="base")[:3, 3]
        op_ok = (not cancelled) and bool(evidence["stop_confirmed"])
        return {
            "ok": op_ok,
            "reason": reason,
            "measured_deg": measured_deg,
            "gripper_percent": gripper_pct,
            "ee_pos_m": [round(float(c), 5) for c in ee_pos],
            "elapsed_s": round(time.monotonic() - started, 4),
            "stop_confirmed": bool(evidence["stop_confirmed"]),
            "stop_state": evidence["stop_state"],
            "stop_evidence": evidence,
            "message": f"{name} ended ({reason})",
        }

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
            with self._sp_lock:
                if self._stopping_or_preempting > 0:
                    raise RuntimeError("runtime is stopping/preempting")
            expected_token = self.dispatch.token()
            if not self._stop_setpoint_thread():
                raise RuntimeError("previous setpoint servo still stopping")
            with control_guard():
                with self.execution._finalizer_lock, self.execution._lock, self.dispatch._lock:
                    if self.execution.status()["running"]:
                        raise RuntimeError("another execution is still running")
                    is_arm_action = name in ("move_joints", "move_pose", "move_delta", "set_gripper")
                    is_stop_action = name in ("stop_base", "hover_hold")
                    with self._sp_lock:
                        if self._stopping_or_preempting > 0:
                            raise RuntimeError("runtime is stopping/preempting")
                        if self._sp_active or (self._sp_thread is not None and self._sp_thread.is_alive()):
                            raise RuntimeError("previous setpoint servo still stopping")
                        self._preempt_requested.clear()
                        self._sp_stop.clear()
                        self._active_progress_cb = progress_cb
                        self._motion_phase = "decelerating" if is_stop_action else "moving"
                        self._sp_arm_only = is_arm_action
                        self._last_action_arm_only = is_arm_action
                        self._last_stop_evidence = None
                    try:
                        started_state = self.execution.start(name, operation, expected_token=expected_token)
                    except Exception:
                        with self._sp_lock:
                            self._active_progress_cb = None
                            self._sp_arm_only = False
                            if not self._sp_active and self._stopping_or_preempting == 0:
                                self._motion_phase = "idle"
                        raise

        exec_id = started_state["execution_id"]
        last_progress = time.monotonic()
        try:
            while True:
                with self.execution._lock:
                    st = self.execution.status()
                    worker = self.execution._worker
                if not st["running"] or st.get("execution_id") != exec_id:
                    break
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
        finally:
            with self.execution._lock:
                cur_exec_id = self.execution.status().get("execution_id")
                with self._sp_lock:
                    if cur_exec_id == exec_id:
                        self._active_progress_cb = None
                        self._sp_arm_only = False
                        if not self._sp_active and self._stopping_or_preempting == 0:
                            self._preempt_requested.clear()
                            self._sp_stop.clear()
                            self._motion_phase = "settled" if (self._last_action or {}).get("result", {}).get("stop_confirmed") else "idle"
                            if self._last_action and isinstance(self._last_action.get("result", {}).get("stop_evidence"), dict):
                                self._last_stop_evidence = dict(self._last_action["result"]["stop_evidence"])

    def invoke(self, name: str, *, _progress: Any = None, _control_guard: Any = nullcontext, **args: Any) -> dict[str, Any]:
        self._validate_args(name, args)

        if name == "read_state":
            state, _ = self.observe()
            return {"ok": True, "message": "Current ROS 2 sensor observation", "data": state}
        if name == "deproject_pixel":
            try:
                res = self.deproject_pixel(
                    camera=args.get("camera", self._camera_names[0]),
                    u=args.get("u"),
                    v=args.get("v"),
                    radius_px=args.get("radius_px", 0),
                )
            except Exception as exc:
                return {
                    "ok": False,
                    "message": f"deproject_pixel failed: {exc}",
                    "data": {"ok": False, "valid": False, "frame": "base", "reason": str(exc)},
                }
            return {
                "ok": bool(res.get("ok", False)),
                "message": f"deproject {res.get('camera')} ({res.get('u')}, {res.get('v')}) valid={res.get('valid')}",
                "data": res,
            }
        if name == "fk_reachability_mask":
            try:
                res = self.fk_reachability_mask(
                    camera=args.get("camera", self._camera_names[0]),
                    grid_rows=args.get("grid_rows", 16),
                    grid_cols=args.get("grid_cols", 16),
                )
            except Exception as exc:
                return {
                    "ok": False,
                    "message": f"fk_reachability_mask failed: {exc}",
                    "data": {"ok": False, "frame": "base", "reason": str(exc)},
                }
            return {
                "ok": bool(res.get("ok", False)),
                "message": f"reachability mask {res.get('camera')} cells={len(res.get('reachable_cells') or [])}",
                "data": res,
            }
        if name == "execution_status":
            return {"ok": True, "message": "Execution state", "data": self.execution_status()}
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
                self._zero_velocity_burst(abort_event=stop)
                evidence = self._stop_window.snapshot() if stop.is_set() else self._confirm_stop(abort_event=stop)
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

                while not self._should_abort_or_preempt(stop):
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
                    self._wait_stop_or_preempt(stop, 1.0 / rate_hz)

                cancelled = stop.is_set()
                preempted = self._preempt_requested.is_set() and not cancelled
                self._emit_decelerating(_progress)
                if cancelled and not reached and geofence_event is None:
                    reason = "stopped"
                elif preempted and not reached and geofence_event is None:
                    reason = "preempted"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst(abort_event=stop)
                    evidence = self._confirm_stop(
                        timeout_s=min(float(self.settings["hold_settle_s"]), 1.5) if preempted else None,
                        abort_event=stop,
                    )
                odom_end = self._transport.latest_odom()
                rng_end = self._transport.latest_range_down()
                op_ok = (not cancelled) and (reached or geofence_event is not None or preempted) and bool(evidence["stop_confirmed"])
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "motion_phase": "decelerating",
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

                while not self._should_abort_or_preempt(stop):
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
                    self._wait_stop_or_preempt(stop, 1.0 / rate_hz)

                cancelled = stop.is_set()
                preempted = self._preempt_requested.is_set() and not cancelled
                self._emit_decelerating(_progress)
                if cancelled and not landed:
                    reason = "stopped"
                elif preempted and not landed:
                    reason = "preempted"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst(abort_event=stop)
                    evidence = self._confirm_stop(
                        timeout_s=min(float(self.settings["hold_settle_s"]), 1.5) if preempted else None,
                        abort_event=stop,
                    )
                rng_end = self._transport.latest_range_down()
                op_ok = (not cancelled) and (landed or preempted) and bool(evidence["stop_confirmed"])
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "motion_phase": "decelerating",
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

                while not self._should_abort_or_preempt(stop):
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
                    self._wait_stop_or_preempt(stop, min(1.0 / rate_hz, remaining))

                cancelled = stop.is_set()
                preempted = self._preempt_requested.is_set() and not cancelled
                self._emit_decelerating(_progress)
                if cancelled and geofence_event is None:
                    reason = "stopped"
                elif preempted and geofence_event is None:
                    reason = "preempted"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst(abort_event=stop)
                    evidence = self._confirm_stop(
                        timeout_s=min(float(self.settings["hold_settle_s"]), 1.5) if preempted else None,
                        abort_event=stop,
                    )
                op_ok = (
                    (not cancelled)
                    and reason in ("duration_completed", "altitude_ceiling", "xy_geofence", "preempted")
                    and bool(evidence["stop_confirmed"])
                )
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "motion_phase": "decelerating",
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

                while not self._should_abort_or_preempt(stop):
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
                    self._wait_stop_or_preempt(stop, 1.0 / rate_hz)

                cancelled = stop.is_set()
                preempted = self._preempt_requested.is_set() and not cancelled
                self._emit_decelerating(_progress)
                if cancelled and not reached and geofence_event is None:
                    reason = "stopped"
                elif preempted and not reached and geofence_event is None:
                    reason = "preempted"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst(abort_event=stop)
                    evidence = self._confirm_stop(
                        timeout_s=min(float(self.settings["hold_settle_s"]), 1.5) if preempted else None,
                        abort_event=stop,
                    )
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
                op_ok = (not cancelled) and (reached or geofence_event is not None or preempted) and bool(evidence["stop_confirmed"])
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "motion_phase": "decelerating",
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
                self._zero_velocity_burst(abort_event=stop)
                evidence = self._stop_window.snapshot() if stop.is_set() else self._confirm_stop(abort_event=stop)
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

                while not self._should_abort_or_preempt(stop):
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
                    self._wait_stop_or_preempt(stop, min(1.0 / rate_hz, remaining))

                cancelled = stop.is_set()
                preempted = self._preempt_requested.is_set() and not cancelled
                self._emit_decelerating(_progress)
                if cancelled and not brake_triggered:
                    reason = "stopped"
                elif preempted and not brake_triggered:
                    reason = "preempted"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst(abort_event=stop)
                    evidence = self._confirm_stop(
                        timeout_s=min(float(self.settings["hold_settle_s"]), 1.5) if preempted else None,
                        abort_event=stop,
                    )
                op_ok = (
                    (not cancelled)
                    and reason in ("duration_completed", "lidar_obstacle", "preempted")
                    and bool(evidence["stop_confirmed"])
                )
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "motion_phase": "decelerating",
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

                while not self._should_abort_or_preempt(stop):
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
                    self._wait_stop_or_preempt(stop, 1.0 / rate_hz)

                cancelled = stop.is_set()
                preempted = self._preempt_requested.is_set() and not cancelled
                self._emit_decelerating(_progress)
                if cancelled and not reached and not brake_triggered:
                    reason = "stopped"
                elif preempted and not reached and not brake_triggered:
                    reason = "preempted"
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst(abort_event=stop)
                    evidence = self._confirm_stop(
                        timeout_s=min(float(self.settings["hold_settle_s"]), 1.5) if preempted else None,
                        abort_event=stop,
                    )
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
                op_ok = (not cancelled) and (reached or brake_triggered or preempted) and bool(evidence["stop_confirmed"])
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "motion_phase": "decelerating",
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

        if name == "stream_velocity":
            ttl_ms = float(args.get("ttl_ms", 250.0))
            dur_raw = args.get("duration_s")
            max_end = (time.monotonic() + float(dur_raw)) if dur_raw is not None else None
            initial_map = {
                k: args[k]
                for k in ("vx_m_s", "vy_m_s", "vz_m_s", "wz_rad_s", "vx", "vy", "vz", "wz")
                if k in args
            }
            if initial_map:
                ok_t, parsed_target, err_msg = self._parse_velocity_target(initial_map)
                if not ok_t or parsed_target is None:
                    raise ValueError(err_msg)
            else:
                parsed_target = (0.0, 0.0, 0.0, 0.0)

            def _stream_op(token: int, stop: threading.Event) -> dict[str, Any]:
                started = time.monotonic()
                exec_id_cur = self.execution.status().get("execution_id") or f"stream-{int(started * 1000)}"
                early_reason: str | None = None
                ep: int | None = None
                with self._sp_lock:
                    if (
                        stop.is_set()
                        or self._preempt_requested.is_set()
                        or self._sp_stop.is_set()
                        or self._stopping_or_preempting > 0
                    ):
                        early_reason = "cancelled" if stop.is_set() else "preempt"
                    else:
                        self._sp_epoch += 1
                        ep = self._sp_epoch
                        self._sp_exec_id = str(exec_id_cur)
                        self._sp_exec_name = "stream_velocity"
                        self._sp_arm_only = False
                        self._last_action_arm_only = False
                        self._last_stop_evidence = None
                        if parsed_target != (0.0, 0.0, 0.0, 0.0) or self._last_cmd_twist != (0.0, 0.0, 0.0, 0.0):
                            self._stop_window.mark_motion_dispatched()
                        self._sp_target = parsed_target
                        self._sp_deadline = time.monotonic() + ttl_ms / 1000.0
                        self._sp_active = True
                        self._motion_phase = "moving"
                if early_reason is not None:
                    outcome = {
                        "stop_reason": early_reason,
                        "ticks": 0,
                        "brake_events": 0,
                        "geofence_events": 0,
                    }
                else:
                    outcome = self._run_setpoint_loop(
                        token,
                        stop,
                        _control_guard,
                        max_end=max_end,
                        progress_cb=_progress,
                        expected_epoch=ep,
                    )
                reason = outcome["stop_reason"]
                with self._sp_lock:
                    self._sp_active = False
                    self._last_cmd_twist = (0.0, 0.0, 0.0, 0.0)
                self._emit_decelerating(_progress)
                cancelled = stop.is_set()
                preempted = reason == "preempt" and not cancelled
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst(abort_event=stop)
                    evidence = self._confirm_stop(
                        timeout_s=min(float(self.settings["hold_settle_s"]), 1.5) if preempted else None,
                        abort_event=stop,
                    )
                op_ok = (not cancelled) and bool(evidence["stop_confirmed"])
                return {
                    "ok": op_ok,
                    "reason": reason,
                    "motion_phase": "decelerating",
                    "ticks": outcome["ticks"],
                    "brake_events": outcome["brake_events"],
                    "geofence_events": outcome["geofence_events"],
                    "elapsed_s": round(time.monotonic() - started, 4),
                    "stop_confirmed": bool(evidence["stop_confirmed"]),
                    "stop_state": evidence["stop_state"],
                    "stop_evidence": evidence,
                    "message": f"stream_velocity ended ({reason})",
                }

            return self._run_execution_and_wait("stream_velocity", _stream_op, _control_guard, _progress)

        if name in ("move_joints", "move_pose", "move_delta", "set_gripper"):
            if not self._is_manipulator:
                raise ValueError(f"{name} is only supported on mobile_manipulator")
            dur = float(args.get("duration_s", self.settings["arm_default_duration_s"]))
            dur = min(max(dur, float(self.settings["min_duration_s"])), float(self.settings["max_duration_s"]))

            if name == "move_joints":
                raw_targets = args.get("targets")
                if not isinstance(raw_targets, Mapping) or not raw_targets:
                    return {"ok": False, "message": "targets must be a non-empty object", "data": {"ok": False, "reason": "empty_targets"}}
                unknown = [j for j in raw_targets if j not in self._all_arm_joints]
                if unknown:
                    return {
                        "ok": False,
                        "message": f"unknown arm joints {unknown}; expected {list(self._all_arm_joints)}",
                        "data": {"ok": False, "reason": "unknown_joint"},
                    }
                for jn, val in raw_targets.items():
                    if not _is_real_number(val):
                        return {"ok": False, "message": f"joint {jn!r} target must be finite", "data": {"ok": False, "reason": "invalid_target"}}
                try:
                    self._read_arm_joints()
                except RuntimeError as exc:
                    return {
                        "ok": False,
                        "message": str(exc),
                        "data": {"ok": False, "reason": "joint_states_unavailable"},
                    }
                target_subset = {
                    jn: self._clamp_arm_joint(jn, float(val) * DEG)
                    for jn, val in raw_targets.items()
                }
                return self._run_execution_and_wait(
                    "move_joints",
                    lambda token, stop: self._execute_arm_trajectory(
                        "move_joints", target_subset, dur, token, stop, _control_guard, _progress
                    ),
                    _control_guard,
                    _progress,
                )

            if name == "set_gripper":
                pct = float(args["percent"])
                try:
                    self._read_arm_joints()
                except RuntimeError as exc:
                    return {
                        "ok": False,
                        "message": str(exc),
                        "data": {"ok": False, "reason": "joint_states_unavailable"},
                    }
                target_subset = {ARM_GRIPPER_NAME: self._gripper_rad_from_percent(pct)}
                return self._run_execution_and_wait(
                    "set_gripper",
                    lambda token, stop: self._execute_arm_trajectory(
                        "set_gripper", target_subset, dur, token, stop, _control_guard, _progress
                    ),
                    _control_guard,
                    _progress,
                )

            is_delta = name == "move_delta"
            frame = str(args.get("frame", "base"))
            if frame != "base":
                return {
                    "ok": False,
                    "message": f"unsupported frame {frame!r}; only 'base' is supported",
                    "data": {"ok": False, "reason": "unsupported_frame", "frame": frame},
                }
            try:
                target_rot = _parse_target_rotation(args)
            except ValueError as exc:
                return {
                    "ok": False,
                    "message": str(exc),
                    "data": {"ok": False, "reason": "invalid_orientation", "frame": "base"},
                }
            try:
                cur_map = self._read_arm_joints()
            except RuntimeError as exc:
                return {
                    "ok": False,
                    "message": str(exc),
                    "data": {"ok": False, "reason": "joint_states_unavailable", "frame": "base"},
                }
            q_cur = [cur_map[jn] for jn in self._arm_joint_names]
            if is_delta:
                ik = solve_delta_ik(
                    self._arm_kin,
                    [float(args["dx_m"]), float(args["dy_m"]), float(args["dz_m"])],
                    q_cur,
                    target_rot=target_rot,
                    frame="base",
                )
            else:
                ik = solve_ik(
                    self._arm_kin,
                    [float(args["x_m"]), float(args["y_m"]), float(args["z_m"])],
                    q_init_rad=q_cur,
                    target_rot=target_rot,
                    frame="base",
                )
            if not ik.get("ok"):
                return {
                    "ok": False,
                    "message": f"{name} rejected by IK: {ik.get('reason')}",
                    "data": {
                        "ok": False,
                        "reason": str(ik.get("reason", "ik_failed")),
                        "error_m": float(ik.get("error_m", float("inf"))),
                        "sigma_min": float(ik.get("sigma_min", 0.0)),
                        "frame": "base",
                    },
                }
            target_subset = {
                jn: self._clamp_arm_joint(jn, float(ik["joints_rad"][jn]))
                for jn in self._arm_joint_names
            }
            res = self._run_execution_and_wait(
                name,
                lambda token, stop: self._execute_arm_trajectory(
                    name, target_subset, dur, token, stop, _control_guard, _progress
                ),
                _control_guard,
                _progress,
            )
            if isinstance(res.get("data"), dict):
                res["data"]["ik_error_m"] = round(float(ik["error_m"]), 6)
                res["data"]["sigma_min"] = round(float(ik["sigma_min"]), 6)
                res["data"]["frame"] = "base"
            return res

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
                self._emit_decelerating(_progress)
                cancelled = stop.is_set()
                preempted = self._preempt_requested.is_set() and not cancelled
                if cancelled:
                    evidence = self._stop_window.snapshot()
                else:
                    self._zero_velocity_burst(abort_event=stop)
                    evidence = self._confirm_stop(
                        timeout_s=min(float(self.settings["hold_settle_s"]), 1.5) if preempted else None,
                        abort_event=stop,
                    )
                op_ok = (not cancelled) and (bool(nav_res.get("reached")) or preempted) and bool(evidence["stop_confirmed"])
                return {
                    **nav_res,
                    "ok": op_ok,
                    "motion_phase": "decelerating",
                    "stop_confirmed": bool(evidence["stop_confirmed"]),
                    "stop_state": evidence["stop_state"],
                    "stop_evidence": evidence,
                }

            return self._run_execution_and_wait("navigate_to_pose", _nav2_op, _control_guard, _progress)

        raise ValueError(f"unsupported action: {name}")

    def cancel_current(self, reason: str = "cancelled") -> dict[str, Any]:
        entered = False
        try:
            with self._sp_lock:
                self._stopping_or_preempting += 1
                entered = True
                arm_only = self._sp_arm_only
                self._sp_seq_by_exec.clear()
                self._sp_exec_name = ""
                self._sp_target = (0.0, 0.0, 0.0, 0.0)
                self._motion_phase = "decelerating"
            self._stop_setpoint_thread()
            self._invalidate_observations()
            state = self.execution.cancel(reason=reason)
            self._zero_velocity_burst()
            if arm_only and self._is_manipulator:
                evidence = self._halt_and_verify_arm_stop(reason)
            else:
                evidence = self._confirm_stop()
            with self.execution._lock:
                exec_running = bool(self.execution.status().get("running"))
                with self._sp_lock:
                    self._last_cmd_twist = (0.0, 0.0, 0.0, 0.0)
                    self._last_stop_evidence = dict(evidence)
                    self._last_action_arm_only = bool(arm_only and self._is_manipulator)
                    self._motion_phase = "idle"
                    self._sp_arm_only = False
                    if self._stopping_or_preempting <= 1 and not exec_running:
                        self._preempt_requested.clear()
                        self._sp_stop.clear()
        finally:
            if entered:
                with self._sp_lock:
                    self._stopping_or_preempting = max(0, self._stopping_or_preempting - 1)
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

    def _base_actively_moving(self, base_ev: Mapping[str, Any]) -> bool:
        if base_ev.get("stop_confirmed") or base_ev.get("observed_stamp_s") is None:
            return False
        lin = base_ev.get("measured_linear_speed_m_s")
        ang = base_ev.get("measured_angular_speed_rad_s")
        vert = base_ev.get("measured_vertical_speed_m_s")
        return bool(
            (lin is not None and float(lin) > self._stop_window.linear_limit_m_s)
            or (ang is not None and float(ang) > self._stop_window.angular_limit_rad_s)
            or (vert is not None and float(vert) > self._stop_window.vertical_limit_m_s)
        )

    def execution_status(self) -> dict[str, Any]:
        with self.execution._lock:
            st = self.execution.status()
            with self._sp_lock:
                sp_active = bool(self._sp_active)
                sp_exec_id = self._sp_exec_id
                sp_exec_name = self._sp_exec_name
                sp_seq = self._sp_seq_by_exec.get(sp_exec_id) if sp_exec_id else None
                sp_deadline = self._sp_deadline
                sp_latest_frame = self._sp_latest_frame_seq
                motion_phase = self._motion_phase
                arm_only = self._sp_arm_only
                last_arm_only = self._last_action_arm_only
                last_ev = dict(self._last_stop_evidence) if self._last_stop_evidence is not None else None
        if sp_active and not st.get("running"):
            st["running"] = True
            st["state"] = "running"
            st["execution_id"] = sp_exec_id
            st["name"] = sp_exec_name or "setpoint"
        if sp_active:
            st["setpoint_active"] = True
            st["setpoint"] = {
                "execution_id": sp_exec_id,
                "seq": sp_seq,
                "ttl_remaining_ms": round(max(0.0, (sp_deadline - time.monotonic()) * 1000.0), 2),
                "latest_frame_seq": sp_latest_frame,
            }
        else:
            st["setpoint_active"] = False
        running = bool(st.get("running"))
        exec_name = str(st.get("name") or "")
        effective_phase = "moving" if (running and motion_phase == "idle") else motion_phase
        base_ev = self._stop_window.snapshot()

        if running and arm_only:
            if effective_phase == "moving":
                ev: dict[str, Any] = {
                    "stop_confirmed": False,
                    "stop_state": "moving",
                    "basis": "measured_joint_velocity",
                    "reason": "moving",
                }
                vel_map, stamp_s = self._read_arm_joint_velocities()
                if vel_map:
                    ev["max_abs_joint_vel_rad_s"] = round(max(abs(v) for v in vel_map.values()), 5)
                    ev["observed_stamp_s"] = stamp_s
            elif self._base_actively_moving(base_ev):
                ev = base_ev
            else:
                ev = self._measure_arm_stop_evidence(None, effective_phase)
        elif running:
            if (
                effective_phase == "moving"
                and exec_name not in ("stop_base", "hover_hold")
                and base_ev.get("stop_confirmed")
            ):
                ev = {
                    **base_ev,
                    "stop_confirmed": False,
                    "stop_state": "moving",
                    "reason": "moving",
                }
            else:
                ev = base_ev
        elif last_arm_only and self._is_manipulator:
            if self._base_actively_moving(base_ev):
                ev = base_ev
            else:
                arm_reason = str((last_ev or {}).get("reason") or "settled")
                ev = self._measure_arm_stop_evidence(None, arm_reason)
        else:
            ev = base_ev

        st["motion_phase"] = effective_phase
        st["stop_confirmed"] = bool(ev.get("stop_confirmed"))
        st["stop_evidence"] = ev
        return st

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
        exec_st = self.execution_status()
        return {
            "prepared": self._prepared,
            "connected": self._transport.is_connected(),
            "held": self.held,
            "hold_reason": self._hold_reason,
            "zero_velocity_bursts": self._zero_bursts,
            "motion_phase": exec_st["motion_phase"],
            "setpoint_active": exec_st["setpoint_active"],
            "stop_evidence": exec_st["stop_evidence"],
            "execution": self.execution.status(),
            "external_supervision": sup,
            "last_action": self._last_action,
            "instance_id": self._instance,
            "preparation": dict(self._preparation),
            "policies": self.policies(),
        }

    def close(self) -> None:
        with self._lifecycle:
            with self._sp_lock:
                self._stopping_or_preempting += 1
            try:
                try:
                    self._stop_setpoint_thread()
                except Exception:
                    pass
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
            finally:
                with self._sp_lock:
                    self._stopping_or_preempting = max(0, self._stopping_or_preempting - 1)
