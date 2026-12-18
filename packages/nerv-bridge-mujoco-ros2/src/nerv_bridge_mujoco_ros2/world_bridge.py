"""Unified MuJoCo <-> ROS 2 Jazzy world bridge (nerv-world-ros2).

Supports both:
  1. Standalone ROS 2 simulator mode (drop-in Gazebo replacement for RViz2 / Teleop / SLAM / Nav2),
  2. NERV World / SharedWorld managed HTTP mode (/health, /status, /stream, /reset, /control,
     /operator/geometry, /operator/topology, /robots/<rid>/*).
"""
from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import ctypes
import io
import json
import logging
import math
import os
os.environ.setdefault("MUJOCO_GL", "egl")  # Headless rendering; never assume an active display.
from pathlib import Path
import queue
import secrets
import signal
import threading
import time
from typing import Any, Callable, Sequence
import uuid

import numpy as np
from PIL import Image

try:
    from fastapi import Request as FastApiRequest
except ImportError:  # pragma: no cover - optional when running physics without HTTP
    FastApiRequest = Any  # type: ignore[misc,assignment]

from .kinematics import (
    OdomState,
    OmniKinematics,
    WheelOdometry,
    mj_quat_wxyz_to_ros_xyzw,
    wrap_angle,
    yaw_to_quat_xyzw,
)
from .lidar_sim import LidarScan, LidarSimulator
from .traffic_light import RoadSignController, TrafficLightController


def _join_topic(prefix: str, topic: str) -> str:
    clean_prefix = (prefix or "").strip().rstrip("/")
    if not clean_prefix:
        return topic
    if not clean_prefix.startswith("/"):
        clean_prefix = "/" + clean_prefix
    if topic.startswith("/"):
        return clean_prefix + topic
    return clean_prefix + "/" + topic

SOFTWARE_DEVICE_EXTENSION = "EGL_MESA_device_software"
_log = logging.getLogger(__name__)
WHEEL_JOINTS = ("base_left_wheel", "base_back_wheel", "base_right_wheel")
WHEEL_ACTUATORS = ("base_left_wheel_vel", "base_back_wheel_vel", "base_right_wheel_vel")
ROTOR_JOINTS = ("rotor_0_joint", "rotor_1_joint", "rotor_2_joint", "rotor_3_joint")
ROTOR_THRUST_ACTUATORS = ("rotor_0_thrust", "rotor_1_thrust", "rotor_2_thrust", "rotor_3_thrust")
ROTOR_SPIN_ACTUATORS = ("rotor_0_spin", "rotor_1_spin", "rotor_2_spin", "rotor_3_spin")
ARM_JOINTS = (
    "arm_shoulder_pan",
    "arm_shoulder_lift",
    "arm_elbow_flex",
    "arm_wrist_flex",
    "arm_wrist_roll",
    "arm_gripper",
)


def configure_software_egl() -> int | None:
    """Select Mesa software EGL device before Renderer init when running CPU EGL."""
    if os.environ.get("MUJOCO_GL", "egl").lower() != "egl":
        return None
    if os.environ.get("LIBGL_ALWAYS_SOFTWARE", "").lower() not in {"1", "true", "yes"}:
        return None
    from mujoco.egl import egl_ext as egl

    address = egl.eglGetProcAddress("eglQueryDeviceStringEXT")
    if not address:
        raise RuntimeError("EGL device query unavailable for CPU software rendering")
    query = ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_void_p, egl.EGLint)(address)
    devices = egl.eglQueryDevicesEXT()
    extensions = [(query(device, egl.EGL_EXTENSIONS) or b"").decode() for device in devices]
    requested = os.environ.get("MUJOCO_EGL_DEVICE_ID")
    candidates = [
        idx for idx, ext in enumerate(extensions) if SOFTWARE_DEVICE_EXTENSION in ext.split()
    ]
    if requested is not None:
        idx = int(requested)
        if idx not in candidates:
            raise RuntimeError("Configured MUJOCO_EGL_DEVICE_ID is not a software EGL device")
        return idx
    if not candidates:
        raise RuntimeError("CPU software rendering requested, but EGL reports no software device")
    os.environ["MUJOCO_EGL_DEVICE_ID"] = str(candidates[0])
    return candidates[0]


def _jpeg(rgb: np.ndarray, quality: int = 85) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(rgb, mode="RGB").save(buf, format="JPEG", quality=int(quality))
    return buf.getvalue()


def _sim_time_to_ros_stamp(sim_time_s: float) -> tuple[int, int]:
    t = max(0.0, float(sim_time_s))
    sec = int(t)
    nanosec = int(round((t - sec) * 1e9))
    if nanosec >= 1_000_000_000:
        sec += 1
        nanosec -= 1_000_000_000
    return sec, nanosec


def pinhole_camera_info_dict(
    width: int, height: int, fovy_deg: float, frame_id: str
) -> dict[str, Any]:
    """Compute exact pinhole intrinsics matching MuJoCo vertical FOV."""
    fy = (float(height) * 0.5) / math.tan(math.radians(float(fovy_deg)) * 0.5)
    fx = fy
    cx = (float(width) - 1.0) * 0.5
    cy = (float(height) - 1.0) * 0.5
    return {
        "frame_id": frame_id,
        "width": int(width),
        "height": int(height),
        "distortion_model": "plumb_bob",
        "d": [0.0, 0.0, 0.0, 0.0, 0.0],
        "k": [fx, 0.0, cx, 0.0, fy, cy, 0.0, 0.0, 1.0],
        "r": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
        "p": [fx, 0.0, cx, 0.0, 0.0, fy, cy, 0.0, 0.0, 0.0, 1.0, 0.0],
    }


class _RenderThread:
    """Dedicated single thread owning MuJoCo's thread-affine EGL Renderer."""

    def __init__(self, model: Any, width: int, height: int) -> None:
        self._model = model
        self._width = int(width)
        self._height = int(height)
        self._queue: queue.Queue = queue.Queue()
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="nerv-ros2-render", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        import mujoco

        renderer = None
        init_error: Exception | None = None
        try:
            configure_software_egl()
            renderer = mujoco.Renderer(self._model, height=self._height, width=self._width)
        except Exception as err:
            init_error = err

        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                fn, fut = item
                if init_error is not None:
                    fut.set_exception(init_error)
                    continue
                try:
                    fut.set_result(fn(renderer))
                except Exception as err:
                    fut.set_exception(err)
        finally:
            if renderer is not None:
                try:
                    renderer.close()
                except Exception:
                    pass

    def run(self, fn: Callable[[Any], Any], timeout: float = 10.0) -> Any:
        if self._closed:
            raise RuntimeError("Renderer is closed")
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._queue.put((fn, fut))
        return fut.result(timeout=timeout)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._queue.put(None)
        self._thread.join(timeout=3.0)


class MuJoCoRos2Sim:
    """MuJoCo physics + sensor engine for ROS 2 mobile robots (e.g., LeKiwi in city-sandbox)."""

    def __init__(
        self,
        arena_xml: str | Path,
        *,
        world_name: str = "city-sandbox",
        world_instance_id: str = "",
        body_name: str = "mobile-lekiwi",
        physics: dict[str, Any] | None = None,
        spawn: dict[str, Any] | None = None,
        roster: list[dict[str, Any]] | None = None,
        topology_revision: int = 1,
        cmd_timeout_s: float = 0.5,
        traffic_light_mode: str = "auto",
        junction_sign: str = "straight",
        include_arm_occlusion: bool = False,
        lidar_noise_std_m: float = 0.0,
        enable_renderer: bool = True,
        drone_aero_enabled: bool = True,
        drone_ground_effect: bool = True,
        drone_motor_lag_ms: float = 20.0,
        drone_crosswind_n: float = 0.0,
        drone_battery_sag: float = 1.0,
    ) -> None:
        import mujoco

        self.arena_xml = str(Path(arena_xml).resolve())
        if not os.path.isfile(self.arena_xml):
            raise FileNotFoundError(f"Arena XML not found: {self.arena_xml}")

        meta_path = Path(self.arena_xml).with_suffix(".json")
        self.scene_metadata: dict[str, Any] = (
            json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
        )

        self.world_name = str(world_name or self.scene_metadata.get("scene", "city-sandbox"))
        self.world_instance_id = str(world_instance_id or self.world_name)
        self.body_name = str(body_name or self.scene_metadata.get("body_name", "mobile-lekiwi"))
        self.epoch = f"{int(time.time())}-{uuid.uuid4().hex[:8]}"
        self.topology_revision = int(topology_revision)
        self.roster_managed: bool = roster is not None
        self.roster: list[dict[str, Any]] = [dict(r) for r in (roster or [])]
        self._state_listeners: list[Callable[[str, Any], None]] = []

        self.phys: dict[str, Any] = {
            "dt": 0.002,
            "realtime_factor": 1.0,
            "render_width": 640,
            "render_height": 480,
            "stream_fps": 15,
            "jpeg_quality": 85,
            "third_person": True,
            "chase_back_m": 0.95,
            "chase_up_m": 0.55,
            "chase_min_m": 0.30,
            "chase_clear_m": 0.15,
            "chase_pitch_min_deg": -80.0,
            "chase_pitch_max_deg": -5.0,
            "sim_dead_wall_s": 5.0,
            **(physics or {}),
        }
        self.cmd_timeout_s = float(cmd_timeout_s)

        self.model = mujoco.MjModel.from_xml_path(self.arena_xml)
        self.data = mujoco.MjData(self.model)
        self._lock = threading.RLock()

        # Locate robot root body and freejoint.
        self.base_body = self._find_base_body()
        self.free_joint_id = self._find_free_joint()
        self.free_qadr = int(self.model.jnt_qposadr[self.free_joint_id]) if self.free_joint_id >= 0 else -1
        self.free_dadr = int(self.model.jnt_dofadr[self.free_joint_id]) if self.free_joint_id >= 0 else -1

        # Locate driven wheels and optional manipulator arm joints.
        self.wheel_joint_ids = [
            mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_JOINT, name) for name in WHEEL_JOINTS
        ]
        self.has_wheels = all(jid >= 0 for jid in self.wheel_joint_ids)
        self.wheel_qadr = [int(self.model.jnt_qposadr[jid]) for jid in self.wheel_joint_ids] if self.has_wheels else []
        self.wheel_dadr = [int(self.model.jnt_dofadr[jid]) for jid in self.wheel_joint_ids] if self.has_wheels else []
        self.wheel_act_ids = [
            mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_ACTUATOR, name) for name in WHEEL_ACTUATORS
        ]

        self.arm_joint_names: list[str] = []
        self.arm_qadr: list[int] = []
        self.arm_dadr: list[int] = []
        self.arm_act_ids: list[int] = []
        for jname in ARM_JOINTS:
            jid = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_JOINT, jname)
            if jid >= 0:
                self.arm_joint_names.append(jname)
                self.arm_qadr.append(int(self.model.jnt_qposadr[jid]))
                self.arm_dadr.append(int(self.model.jnt_dofadr[jid]))
                aid = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_ACTUATOR, jname)
                self.arm_act_ids.append(int(aid))
        self._arm_lock = threading.Lock()
        self._arm_targets: dict[str, float] = {}
        self._arm_joint_index: dict[str, int] = {name: i for i, name in enumerate(self.arm_joint_names)}
        self._arm_max_vel_rad_s: float = float(self.phys.get("arm_max_vel_rad_s", 3.0))
        if not math.isfinite(self._arm_max_vel_rad_s) or self._arm_max_vel_rad_s <= 0.0:
            raise ValueError("arm_max_vel_rad_s must be finite and positive")

        # Locate optional aerial quadrotor thrust/spin actuators and propeller joints.
        self.rotor_thrust_act_ids = [
            mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_ACTUATOR, name) for name in ROTOR_THRUST_ACTUATORS
        ]
        self.rotor_spin_act_ids = [
            mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_ACTUATOR, name) for name in ROTOR_SPIN_ACTUATORS
        ]
        self.rotor_joint_ids = [
            mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_JOINT, name) for name in ROTOR_JOINTS
        ]
        self.is_quadrotor = all(aid >= 0 for aid in self.rotor_thrust_act_ids)
        self.rotor_qadr = [int(self.model.jnt_qposadr[jid]) for jid in self.rotor_joint_ids if jid >= 0]
        self.rotor_dadr = [int(self.model.jnt_dofadr[jid]) for jid in self.rotor_joint_ids if jid >= 0]
        self.rotor_joint_names = [
            name for name, jid in zip(ROTOR_JOINTS, self.rotor_joint_ids) if jid >= 0
        ]
        self._drone_mass_kg = float(self.model.body_subtreemass[self.base_body]) if self.is_quadrotor else 0.0
        self._rotor_max_thrust_n = (
            float(self.model.actuator_ctrlrange[self.rotor_thrust_act_ids[0], 1]) if self.is_quadrotor else 2.2
        )
        self._quad_arm_xy_m = float(self.phys.get("quad_arm_xy_m", 0.055))
        self._quad_yaw_k_tau = float(self.phys.get("quad_yaw_k_tau", 0.016))
        self._quad_max_altitude_m = float(self.phys.get("max_altitude_m", 2.2))
        self._quad_arena_half_m = float(self.phys.get("quad_arena_half_m", 2.85))

        self.velocity_actuator_ids = self._detect_velocity_actuators()
        self.position_actuator_ids = self._detect_position_actuators()

        # Sensor sites / addresses declared in MJCF.
        self.has_lidar = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_SITE, "lidar_site") >= 0
        self._imu_accel_adr = self._sensor_slice("imu_accel")
        self._imu_gyro_adr = self._sensor_slice("imu_gyro")
        self._tof_down_adr = self._sensor_slice("tof_down_range")
        self.has_tof_down = self._tof_down_adr is not None

        # Resolve default spawn pose (roster[0] -> explicit spawn / by_body -> scene metadata -> model qpos0).
        self.spawn_pose = self._resolve_spawn_pose(spawn)

        self.kinematics = OmniKinematics()
        self.odometry = WheelOdometry(self.kinematics)
        self.lidar = LidarSimulator(
            include_arm_occlusion=include_arm_occlusion,
            noise_std_m=lidar_noise_std_m,
        )
        self.traffic_light = TrafficLightController.from_scene_metadata(
            self.scene_metadata, mode=traffic_light_mode
        )
        self.road_sign = RoadSignController.from_scene_metadata(
            self.scene_metadata, initial_mode=junction_sign
        )

        self._cmd_lock = threading.Lock()
        self._cmd_twist = (0.0, 0.0, 0.0)
        self._cmd_vz = 0.0
        self._cmd_wall_mono = 0.0

        # Quadrotor flight controller & body-only lumped aerodynamics state (never mutates global model.opt.density).
        self._flight_state: str = "landed"
        self._z_hold_m: float = 0.0
        self._z_int_m: float = 0.0
        self._yaw_hold_rad: float = 0.0
        self._xy_hold: tuple[float, float] = (0.0, 0.0)
        self._xy_int: tuple[float, float] = (0.0, 0.0)
        self._touchdown_steps: int = 0
        self._odom_z: float = 0.0
        self._odom_vz: float = 0.0
        self._rotor_actual_thrust: list[float] = [0.0, 0.0, 0.0, 0.0]
        self._aero_air_density: float = float(self.phys.get("aero_air_density_kg_m3", 1.225))
        self._aero_body_cda: tuple[float, float, float] = tuple(
            float(v) for v in self.phys.get("aero_body_cda_xyz_m2", (0.0094, 0.0094, 0.0168))
        )
        self._aero_ang_damping: float = float(self.phys.get("aero_angular_damping", 0.0004))
        self._aero_rotor_drag_xy: float = float(self.phys.get("aero_rotor_drag_xy", 0.12))
        self._aero_drag_z: float = float(self.phys.get("aero_drag_z", 0.08))
        self._aero_prop_radius_m: float = float(self.phys.get("aero_prop_radius_m", 0.0381))
        self._aero_prop_offset_m: float = float(self.phys.get("aero_prop_offset_m", 0.0122))
        self._aero_ge_max_term: float = float(self.phys.get("aero_ge_max_term", 0.20))
        self._aero_enabled: bool = bool(self.phys.get("drone_aero_enabled", drone_aero_enabled))
        self._aero_ground_effect: bool = bool(self.phys.get("drone_ground_effect", drone_ground_effect))
        self._aero_motor_lag_ms: float = self._validate_aero_float(
            "motor_lag_ms", self.phys.get("drone_motor_lag_ms", drone_motor_lag_ms), 0.0, 80.0
        )
        self._aero_crosswind_n: float = self._validate_aero_float(
            "crosswind_n", self.phys.get("drone_crosswind_n", drone_crosswind_n), 0.0, 0.4
        )
        self._aero_battery_sag: float = self._validate_aero_float(
            "battery_sag", self.phys.get("drone_battery_sag", drone_battery_sag), 0.75, 1.0
        )
        self._last_ground_effect_gain: float = 1.0
        self._last_drag_force_n: tuple[float, float, float] = (0.0, 0.0, 0.0)

        self._running = False
        self._stop_event = threading.Event()
        self._sim_thread: threading.Thread | None = None
        self._last_advance_wall = time.perf_counter()
        self.realtime_ratio = 1.0
        self.error = ""
        self._control_revision = 0
        self._control_receipts: dict[str, tuple[dict, dict]] = {}

        # Operator chase camera state.
        self._chase_cam = mujoco.MjvCamera()
        self._chase_cam.type = mujoco.mjtCamera.mjCAMERA_FREE
        self._chase_opt = mujoco.MjvOption()
        self._view_target = {"zoom": 1.0, "yaw": 0.0, "pitch": 0.0}

        self._render: _RenderThread | None = (
            _RenderThread(
                self.model,
                width=int(self.phys["render_width"]),
                height=int(self.phys["render_height"]),
            )
            if enable_renderer
            else None
        )

        self.reset()

    def _find_base_body(self) -> int:
        import mujoco

        for candidate in ("lekiwi_base", "lekiwi_full", "kite1"):
            bid = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_BODY, candidate)
            if bid >= 0:
                return int(bid)
        for jid in range(self.model.njnt):
            if int(self.model.jnt_type[jid]) == int(mujoco.mjtJoint.mjJNT_FREE):
                return int(self.model.jnt_bodyid[jid])
        return 0

    def _find_free_joint(self) -> int:
        import mujoco

        for jid in range(self.model.njnt):
            if (
                int(self.model.jnt_type[jid]) == int(mujoco.mjtJoint.mjJNT_FREE)
                and int(self.model.jnt_bodyid[jid]) == self.base_body
            ):
                return int(jid)
        for jid in range(self.model.njnt):
            if int(self.model.jnt_type[jid]) == int(mujoco.mjtJoint.mjJNT_FREE):
                return int(jid)
        return -1

    def _detect_velocity_actuators(self) -> set[int]:
        """Identify velocity actuators (biastype affine, biasprm[2] == -gainprm[0], biasprm[1] == 0)."""
        import mujoco

        out: set[int] = set()
        for aid in range(self.model.nu):
            if aid in self.wheel_act_ids:
                out.add(aid)
                continue
            gain = float(self.model.actuator_gainprm[aid, 0])
            b1 = float(self.model.actuator_biasprm[aid, 1])
            b2 = float(self.model.actuator_biasprm[aid, 2])
            if (
                int(self.model.actuator_biastype[aid]) == int(mujoco.mjtBias.mjBIAS_AFFINE)
                and gain > 0.0
                and math.isclose(b1, 0.0, abs_tol=1e-9)
                and math.isclose(b2, -gain, rel_tol=1e-5)
            ):
                out.add(aid)
        return out

    def _detect_position_actuators(self) -> dict[int, int]:
        """Map position actuator IDs -> target joint qpos address (never includes velocity actuators)."""
        import mujoco

        out: dict[int, int] = {}
        for aid in range(self.model.nu):
            if aid in self.velocity_actuator_ids:
                continue
            if int(self.model.actuator_trntype[aid]) != int(mujoco.mjtTrn.mjTRN_JOINT):
                continue
            gain = float(self.model.actuator_gainprm[aid, 0])
            b1 = float(self.model.actuator_biasprm[aid, 1])
            if (
                int(self.model.actuator_biastype[aid]) == int(mujoco.mjtBias.mjBIAS_AFFINE)
                and gain > 0.0
                and math.isclose(b1, -gain, rel_tol=1e-5)
            ):
                jid = int(self.model.actuator_trnid[aid, 0])
                out[aid] = int(self.model.jnt_qposadr[jid])
        return out

    def _sensor_slice(self, name: str) -> tuple[int, int] | None:
        import mujoco

        sid = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_SENSOR, name)
        if sid < 0:
            return None
        adr = int(self.model.sensor_adr[sid])
        dim = int(self.model.sensor_dim[sid])
        return (adr, adr + dim)

    def _resolve_spawn_pose(self, spawn: dict[str, Any] | None) -> tuple[float, float, float, float]:
        if self.roster and isinstance(self.roster[0].get("spawn"), dict):
            sp = self.roster[0]["spawn"]
            if {"x", "y", "z", "yaw"} <= set(sp):
                return (float(sp["x"]), float(sp["y"]), float(sp["z"]), float(sp["yaw"]))
        if isinstance(spawn, dict):
            by_body = spawn.get("by_body")
            effective = (
                by_body[self.body_name]
                if isinstance(by_body, dict) and isinstance(by_body.get(self.body_name), dict)
                else spawn
            )
            if "pos" in effective:
                pos = effective["pos"]
                return (float(pos[0]), float(pos[1]), float(pos[2]), float(effective.get("yaw_rad", effective.get("yaw", 0.0))))
            if "x" in effective and "y" in effective:
                return (float(effective["x"]), float(effective["y"]), float(effective.get("z", 0.0)), float(effective.get("yaw", effective.get("yaw_rad", 0.0))))
        meta_spawn = self.scene_metadata.get("spawn") or {}
        if "pos" in meta_spawn:
            pos = meta_spawn["pos"]
            return (float(pos[0]), float(pos[1]), float(pos[2]), float(meta_spawn.get("yaw_rad", 0.0)))
        if self.free_qadr >= 0:
            q = self.model.qpos0[self.free_qadr : self.free_qadr + 7]
            w, x, y, z = float(q[3]), float(q[4]), float(q[5]), float(q[6])
            yaw = math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))
            return (float(q[0]), float(q[1]), float(q[2]), yaw)
        return (0.0, 0.0, 0.0, 0.0)

    def reset(
        self,
        spawn_pose: tuple[float, float, float, float] | None = None,
        *,
        preserve_time: bool = True,
    ) -> None:
        """Reset simulation cleanly: velocity actuators ALWAYS zeroed, position actuators hold initial qpos.

        Preserves monotonic simulation clock by default so ROS 2 ``/clock`` and ``tf2`` never see
        time regressions across resets, while restarting the traffic-light auto cycle at red.
        """
        import mujoco

        with self._lock:
            prev_time = float(self.data.time)
            if spawn_pose is not None:
                self.spawn_pose = (
                    float(spawn_pose[0]),
                    float(spawn_pose[1]),
                    float(spawn_pose[2]),
                    float(spawn_pose[3]),
                )
            mujoco.mj_resetData(self.model, self.data)
            if preserve_time and prev_time > 0.0:
                self.data.time = prev_time
            if self.free_qadr >= 0:
                x, y, z, yaw = self.spawn_pose
                self.data.qpos[self.free_qadr : self.free_qadr + 3] = [x, y, z]
                self.data.qpos[self.free_qadr + 3 : self.free_qadr + 7] = [
                    math.cos(0.5 * yaw),
                    0.0,
                    0.0,
                    math.sin(0.5 * yaw),
                ]
            self.data.qvel[:] = 0.0
            self.data.qfrc_applied[:] = 0.0
            self.data.xfrc_applied[:] = 0.0
            self.data.ctrl[:] = 0.0
            for aid, qadr in self.position_actuator_ids.items():
                self.data.ctrl[aid] = float(self.data.qpos[qadr])
            for aid in self.velocity_actuator_ids:
                self.data.ctrl[aid] = 0.0
            mujoco.mj_forward(self.model, self.data)

            with self._cmd_lock:
                self._cmd_twist = (0.0, 0.0, 0.0)
                self._cmd_vz = 0.0
                self._cmd_wall_mono = 0.0
            with self._arm_lock:
                self._arm_targets.clear()

            self._flight_state = "landed"
            self._z_hold_m = float(self.spawn_pose[2])
            self._z_int_m = 0.0
            self._yaw_hold_rad = float(self.spawn_pose[3])
            self._xy_hold = (float(self.spawn_pose[0]), float(self.spawn_pose[1]))
            self._xy_int = (0.0, 0.0)
            self._touchdown_steps = 0
            self._odom_z = 0.0
            self._odom_vz = 0.0
            self._rotor_actual_thrust = [0.0, 0.0, 0.0, 0.0]
            self._last_ground_effect_gain = 1.0
            self._last_drag_force_n = (0.0, 0.0, 0.0)

            if self.has_wheels:
                wheel_q = [float(self.data.qpos[a]) for a in self.wheel_qadr]
                self.odometry.reset(wheel_q)
            else:
                self.odometry.reset(None)

            self.traffic_light.reset(float(self.data.time))
            self.traffic_light.apply(self.model, float(self.data.time), force=True)
            self.road_sign.apply(self.model, force=True)
            self._last_advance_wall = time.perf_counter()

    def set_cmd_vel(
        self,
        vx: float,
        vy: float,
        wz: float,
        vz: float = 0.0,
        *,
        wall_mono: float | None = None,
    ) -> None:
        if not all(math.isfinite(float(v)) for v in (vx, vy, wz, vz)):
            return
        now = time.monotonic() if wall_mono is None else float(wall_mono)
        with self._cmd_lock:
            self._cmd_twist = (float(vx), float(vy), float(wz))
            self._cmd_vz = float(vz)
            self._cmd_wall_mono = now

    def _clamp_arm_target(self, aid: int, value: float) -> float:
        lo = float(self.model.actuator_ctrlrange[aid, 0])
        hi = float(self.model.actuator_ctrlrange[aid, 1])
        if lo < hi:
            return min(max(float(value), lo), hi)
        return float(value)

    def set_arm_targets(self, names: Sequence[str], positions: Sequence[float]) -> None:
        if len(names) != len(positions):
            raise ValueError(f"arm joint command length mismatch: {len(names)} names vs {len(positions)} positions")
        updates: dict[str, float] = {}
        for raw_name, raw_pos in zip(names, positions):
            name = str(raw_name)
            idx = self._arm_joint_index.get(name)
            if idx is None:
                continue
            aid = self.arm_act_ids[idx]
            if aid < 0:
                continue
            if isinstance(raw_pos, (bool, np.bool_)):
                raise ValueError(f"arm target for {name!r} must be numeric, not bool")
            pos = float(raw_pos)
            if not math.isfinite(pos):
                raise ValueError(f"arm target for {name!r} must be finite")
            updates[name] = self._clamp_arm_target(aid, pos)
        if updates:
            with self._arm_lock:
                self._arm_targets.update(updates)

    def active_cmd_vel(self, *, now_mono: float | None = None) -> tuple[float, float, float]:
        vx, vy, _vz, wz = self.active_cmd_vel_3d(now_mono=now_mono)
        return (vx, vy, wz)

    def active_cmd_vel_3d(self, *, now_mono: float | None = None) -> tuple[float, float, float, float]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._cmd_lock:
            if self._cmd_wall_mono <= 0.0 or (now - self._cmd_wall_mono) > self.cmd_timeout_s:
                return (0.0, 0.0, 0.0, 0.0)
            vx, vy, wz = self._cmd_twist
            return (vx, vy, self._cmd_vz, wz)

    def read_tof_down(self) -> float | None:
        """Read downward ToF rangefinder distance in meters (clamped to [0.01, 2.5])."""
        with self._lock:
            return self._read_tof_down_unlocked()

    def _read_tof_down_unlocked(self) -> float | None:
        if self._tof_down_adr is None:
            return None
        val = float(self.data.sensordata[self._tof_down_adr[0]])
        if not math.isfinite(val) or val < 0.0:
            return None
        return val

    @staticmethod
    def _validate_aero_float(name: str, value: Any, lo: float, hi: float) -> float:
        try:
            fval = float(value)
        except (TypeError, ValueError) as err:
            raise ValueError(f"{name} must be a finite number") from err
        if not math.isfinite(fval) or fval < lo or fval > hi:
            raise ValueError(f"{name} must be within [{lo}, {hi}], got {fval}")
        return fval

    def drone_aero_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": bool(self._aero_enabled),
                "ground_effect": bool(self._aero_ground_effect),
                "motor_lag_ms": round(float(self._aero_motor_lag_ms), 2),
                "crosswind_n": round(float(self._aero_crosswind_n), 4),
                "battery_sag": round(float(self._aero_battery_sag), 4),
                "last_ground_effect_gain": round(float(self._last_ground_effect_gain), 4),
                "last_drag_force_n": [round(float(v), 5) for v in self._last_drag_force_n],
            }

    def set_drone_aero(
        self,
        *,
        enabled: bool | None = None,
        ground_effect: bool | None = None,
        motor_lag_ms: float | None = None,
        crosswind_n: float | None = None,
        battery_sag: float | None = None,
        _notify: bool = True,
    ) -> dict[str, Any]:
        if not self.is_quadrotor:
            raise ValueError("Drone aero parameters are only available for quadrotor bodies")
        updates: list[tuple[str, Any]] = []
        with self._lock:
            new_enabled = self._aero_enabled if enabled is None else bool(enabled)
            new_ge = self._aero_ground_effect if ground_effect is None else bool(ground_effect)
            new_lag = (
                self._aero_motor_lag_ms
                if motor_lag_ms is None
                else self._validate_aero_float("motor_lag_ms", motor_lag_ms, 0.0, 80.0)
            )
            new_wind = (
                self._aero_crosswind_n
                if crosswind_n is None
                else self._validate_aero_float("crosswind_n", crosswind_n, 0.0, 0.4)
            )
            new_sag = (
                self._aero_battery_sag
                if battery_sag is None
                else self._validate_aero_float("battery_sag", battery_sag, 0.75, 1.0)
            )
            if new_enabled != self._aero_enabled:
                self._aero_enabled = new_enabled
                updates.append(("drone_aero_enabled", new_enabled))
            if new_ge != self._aero_ground_effect:
                self._aero_ground_effect = new_ge
                updates.append(("drone_ground_effect", new_ge))
            if not math.isclose(new_lag, self._aero_motor_lag_ms, abs_tol=1e-9):
                self._aero_motor_lag_ms = new_lag
                updates.append(("drone_motor_lag_ms", new_lag))
            if not math.isclose(new_wind, self._aero_crosswind_n, abs_tol=1e-9):
                self._aero_crosswind_n = new_wind
                updates.append(("drone_crosswind_n", new_wind))
            if not math.isclose(new_sag, self._aero_battery_sag, abs_tol=1e-9):
                self._aero_battery_sag = new_sag
                updates.append(("drone_battery_sag", new_sag))
            if not self._aero_enabled:
                self.data.xfrc_applied[self.base_body, :] = 0.0
                self._last_ground_effect_gain = 1.0
                self._last_drag_force_n = (0.0, 0.0, 0.0)
            snapshot = self.drone_aero_state()
        if _notify:
            for key, val in updates:
                self._notify_state_listeners(key, val)
        return snapshot

    def _step_quadrotor_controller_unlocked(
        self, vx_cmd: float, vy_cmd: float, vz_cmd: float, wz_cmd: float
    ) -> None:
        """500 Hz cascaded velocity -> attitude -> PX4 Quad-X 4-rotor thrust controller with body-only aero."""
        dt = float(self.model.opt.timestep)
        xyz, quat, yaw_cur = self._base_pose_unlocked()
        x_cur, y_cur, z_cur = float(xyz[0]), float(xyz[1]), float(xyz[2])
        w, qx, qy, qz = float(quat[0]), float(quat[1]), float(quat[2]), float(quat[3])
        roll = math.atan2(2.0 * (w * qx + qy * qz), 1.0 - 2.0 * (qx * qx + qy * qy))
        pitch = math.asin(max(-1.0, min(1.0, 2.0 * (w * qy - qz * qx))))

        if self.free_dadr >= 0:
            vx_w = float(self.data.qvel[self.free_dadr + 0])
            vy_w = float(self.data.qvel[self.free_dadr + 1])
            vz_w = float(self.data.qvel[self.free_dadr + 2])
            wx_b = float(self.data.qvel[self.free_dadr + 3])
            wy_b = float(self.data.qvel[self.free_dadr + 4])
            wz_b = float(self.data.qvel[self.free_dadr + 5])
        else:
            vx_w = vy_w = vz_w = wx_b = wy_b = wz_b = 0.0

        tof = self._read_tof_down_unlocked()

        # State transitions: landed <-> flying
        if self._flight_state == "landed":
            if vz_cmd > 0.02:
                self._flight_state = "flying"
                self._z_hold_m = z_cur
                self._z_int_m = 0.0
                self._yaw_hold_rad = yaw_cur
                self._xy_hold = (x_cur, y_cur)
                self._xy_int = (0.0, 0.0)
                self._touchdown_steps = 0
            else:
                self.data.xfrc_applied[self.base_body, :] = 0.0
                self._rotor_actual_thrust = [0.0, 0.0, 0.0, 0.0]
                self._last_ground_effect_gain = 1.0
                self._last_drag_force_n = (0.0, 0.0, 0.0)
                for aid in self.rotor_thrust_act_ids:
                    if aid >= 0:
                        self.data.ctrl[aid] = 0.0
                for aid in self.rotor_spin_act_ids:
                    if aid >= 0:
                        self.data.ctrl[aid] = 0.0
                return

        # Touchdown detection while flying & actively descending onto surface
        # Threshold (0.040 m) >= runtime land threshold (0.035 m) so rotors always cut off on confirmed landing.
        if vz_cmd < -0.02 and (tof is not None and tof <= 0.040) and abs(vz_w) < 0.08:
            self._touchdown_steps += 1
            if self._touchdown_steps >= max(1, round(0.15 / dt)):
                self._flight_state = "landed"
                self._touchdown_steps = 0
                self._z_int_m = 0.0
                self._xy_int = (0.0, 0.0)
                self._rotor_actual_thrust = [0.0, 0.0, 0.0, 0.0]
                self._last_ground_effect_gain = 1.0
                self._last_drag_force_n = (0.0, 0.0, 0.0)
                self.data.xfrc_applied[self.base_body, :] = 0.0
                for aid in self.rotor_thrust_act_ids:
                    if aid >= 0:
                        self.data.ctrl[aid] = 0.0
                for aid in self.rotor_spin_act_ids:
                    if aid >= 0:
                        self.data.ctrl[aid] = 0.0
                return
        else:
            self._touchdown_steps = 0

        # Altitude hold / climb-descent tracking (capped at max_altitude_m ceiling)
        if abs(vz_cmd) > 1e-3:
            self._z_hold_m += vz_cmd * dt
            # Keep setpoint near actual altitude so ground contact cannot wind up integrator
            self._z_hold_m = max(z_cur - 0.35, min(z_cur + 0.35, self._z_hold_m))
        self._z_hold_m = max(-0.05, min(self._quad_max_altitude_m, self._z_hold_m))
        if z_cur >= self._quad_max_altitude_m and vz_cmd > 0.0:
            vz_cmd = 0.0

        z_err = self._z_hold_m - z_cur
        if vz_cmd < -0.02 and tof is not None and tof <= 0.06:
            self._z_int_m = min(0.0, self._z_int_m)
        else:
            self._z_int_m = max(-0.55, min(0.55, self._z_int_m + z_err * dt))

        g = 9.81
        az_cmd = 12.0 * z_err + 4.5 * self._z_int_m + 6.5 * (vz_cmd - vz_w)
        tilt_cos = max(0.55, math.cos(roll) * math.cos(pitch))
        total_thrust = max(
            0.0,
            min(0.92 * 4.0 * self._rotor_max_thrust_n, self._drone_mass_kg * (g + az_cmd) / tilt_cos),
        )

        # Horizontal velocity tracking or hover position hold (with smooth CBF arena XY containment)
        cy, sy = math.cos(yaw_cur), math.sin(yaw_cur)
        bound = self._quad_arena_half_m
        if math.hypot(vx_cmd, vy_cmd) > 1e-3:
            vx_w_cmd = cy * vx_cmd - sy * vy_cmd
            vy_w_cmd = sy * vx_cmd + cy * vy_cmd
            # Control-barrier velocity envelope smoothly brakes before +-bound and restores if pushed past
            vx_w_cmd = max(2.5 * (-bound - x_cur), min(2.5 * (bound - x_cur), vx_w_cmd))
            vy_w_cmd = max(2.5 * (-bound - y_cur), min(2.5 * (bound - y_cur), vy_w_cmd))
            self._xy_hold = (
                max(-bound, min(bound, x_cur)),
                max(-bound, min(bound, y_cur)),
            )
            ix = max(-1.5, min(1.5, self._xy_int[0] + 0.8 * (vx_w_cmd - vx_w) * dt))
            iy = max(-1.5, min(1.5, self._xy_int[1] + 0.8 * (vy_w_cmd - vy_w) * dt))
            self._xy_int = (ix, iy)
            ax_w = 3.5 * (vx_w_cmd - vx_w) + ix
            ay_w = 3.5 * (vy_w_cmd - vy_w) + iy
        else:
            hx = max(-bound, min(bound, self._xy_hold[0]))
            hy = max(-bound, min(bound, self._xy_hold[1]))
            self._xy_hold = (hx, hy)
            ix = max(-1.8, min(1.8, self._xy_int[0] + 1.5 * (hx - x_cur) * dt))
            iy = max(-1.8, min(1.8, self._xy_int[1] + 1.5 * (hy - y_cur) * dt))
            self._xy_int = (ix, iy)
            ax_w = 2.6 * (hx - x_cur) + ix - 3.2 * vx_w
            ay_w = 2.6 * (hy - y_cur) + iy - 3.2 * vy_w

        # Heading-frame desired acceleration -> roll / pitch angles
        ax_h = cy * ax_w + sy * ay_w
        ay_h = -sy * ax_w + cy * ay_w
        pitch_des = max(-0.32, min(0.32, ax_h / g))
        roll_des = max(-0.32, min(0.32, -ay_h / g))

        # Yaw setpoint & attitude inner loop
        if abs(wz_cmd) > 1e-3:
            self._yaw_hold_rad = wrap_angle(self._yaw_hold_rad + wz_cmd * dt)
        yaw_err = wrap_angle(self._yaw_hold_rad - yaw_cur)

        mx = max(-0.12, min(0.12, 0.14 * (roll_des - roll) - 0.022 * wx_b))
        my = max(-0.12, min(0.12, 0.14 * (pitch_des - pitch) - 0.022 * wy_b))
        mz = max(-0.04, min(0.04, 0.045 * yaw_err + 0.015 * (wz_cmd - wz_b)))

        L = self._quad_arm_xy_m
        k_tau = self._quad_yaw_k_tau
        forces = (
            0.25 * (total_thrust - mx / L - my / L - mz / k_tau),
            0.25 * (total_thrust + mx / L + my / L - mz / k_tau),
            0.25 * (total_thrust + mx / L - my / L + mz / k_tau),
            0.25 * (total_thrust - mx / L + my / L + mz / k_tau),
        )

        # Cheeseman-Bennett near-ground lift boost (applied strictly to quadrotor thrust actuators).
        if self._aero_enabled and self._aero_ground_effect and tof is not None:
            h_rotor = max(0.015, float(tof) + self._aero_prop_offset_m)
            ratio_sq = (self._aero_prop_radius_m / (4.0 * h_rotor)) ** 2
            k_ge = 1.0 / (1.0 - min(self._aero_ge_max_term, ratio_sq))
        else:
            k_ge = 1.0
        self._last_ground_effect_gain = k_ge

        hover_f = max(0.1, self._drone_mass_kg * g * 0.25)
        total_eff_thrust = 0.0
        tau_s = self._aero_motor_lag_ms * 1e-3
        alpha = (dt / (tau_s + dt)) if tau_s > 1e-6 else 1.0
        for idx, fi in enumerate(forces):
            fi_cmd = max(0.0, min(self._rotor_max_thrust_n, fi))
            if self._aero_enabled:
                fi_target = max(0.0, min(self._rotor_max_thrust_n, self._aero_battery_sag * fi_cmd))
                fi_act = self._rotor_actual_thrust[idx] + alpha * (fi_target - self._rotor_actual_thrust[idx])
                self._rotor_actual_thrust[idx] = fi_act
                fi_eff = max(0.0, min(self._rotor_max_thrust_n, k_ge * fi_act))
            else:
                self._rotor_actual_thrust[idx] = fi_cmd
                fi_act = fi_cmd
                fi_eff = fi_cmd
            total_eff_thrust += fi_eff
            self.data.ctrl[self.rotor_thrust_act_ids[idx]] = fi_eff
            spin_aid = self.rotor_spin_act_ids[idx]
            if spin_aid >= 0:
                sign = 1.0 if idx in (0, 1) else -1.0
                self.data.ctrl[spin_aid] = sign * 260.0 * math.sqrt(max(0.0, fi_act) / hover_f)

        # Body-isolated lumped aerodynamics via data.xfrc_applied[base_body] (zero effect on ground robots).
        if self._aero_enabled:
            rot_wb = np.asarray(self.data.xmat[self.base_body], dtype=np.float64).reshape(3, 3)
            v_w_vec = np.array([vx_w, vy_w, vz_w], dtype=np.float64)
            v_b_vec = rot_wb.T @ v_w_vec
            cda_x, cda_y, cda_z = self._aero_body_cda
            f_body_b = -0.5 * self._aero_air_density * np.array(
                [
                    cda_x * abs(v_b_vec[0]) * v_b_vec[0],
                    cda_y * abs(v_b_vec[1]) * v_b_vec[1],
                    cda_z * abs(v_b_vec[2]) * v_b_vec[2],
                ],
                dtype=np.float64,
            )
            thrust_ratio = total_eff_thrust / max(0.1, self._drone_mass_kg * g)
            f_rotor_b = np.array(
                [
                    -self._aero_rotor_drag_xy * thrust_ratio * v_b_vec[0],
                    -self._aero_rotor_drag_xy * thrust_ratio * v_b_vec[1],
                    -self._aero_drag_z * v_b_vec[2],
                ],
                dtype=np.float64,
            )
            f_drag_w = rot_wb @ (f_body_b + f_rotor_b)
            f_ext_w = f_drag_w + np.array([0.0, self._aero_crosswind_n, 0.0], dtype=np.float64)
            tau_ext_w = rot_wb @ (-self._aero_ang_damping * np.array([wx_b, wy_b, wz_b], dtype=np.float64))
            self.data.xfrc_applied[self.base_body, 0:3] = f_ext_w
            self.data.xfrc_applied[self.base_body, 3:6] = tau_ext_w
            self._last_drag_force_n = (float(f_drag_w[0]), float(f_drag_w[1]), float(f_drag_w[2]))
        else:
            self.data.xfrc_applied[self.base_body, :] = 0.0
            self._last_drag_force_n = (0.0, 0.0, 0.0)

    def _update_aerial_odom_unlocked(self) -> None:
        """Compute relative 3D odometry (zero world-frame truth leakage) for non-wheeled robots."""
        xyz, _quat, yaw = self._base_pose_unlocked()
        sx, sy, sz, syaw = self.spawn_pose
        dx_w = float(xyz[0]) - sx
        dy_w = float(xyz[1]) - sy
        dz_w = float(xyz[2]) - sz
        c0, s0 = math.cos(syaw), math.sin(syaw)
        rel_x = c0 * dx_w + s0 * dy_w
        rel_y = -s0 * dx_w + c0 * dy_w
        rel_yaw = wrap_angle(yaw - syaw)

        if self.free_dadr >= 0:
            vx_w = float(self.data.qvel[self.free_dadr + 0])
            vy_w = float(self.data.qvel[self.free_dadr + 1])
            vz_w = float(self.data.qvel[self.free_dadr + 2])
            wz_b = float(self.data.qvel[self.free_dadr + 5])
        else:
            vx_w = vy_w = vz_w = wz_b = 0.0
        c, s = math.cos(yaw), math.sin(yaw)
        vx_b = c * vx_w + s * vy_w
        vy_b = -s * vx_w + c * vy_w

        self.odometry._last = OdomState(
            x=rel_x,
            y=rel_y,
            yaw=rel_yaw,
            vx=vx_b,
            vy=vy_b,
            wz=wz_b,
        )
        self._odom_z = dz_w
        self._odom_vz = vz_w

    def step_once(self, *, now_mono: float | None = None) -> float:
        """Advance physics by one timestep, updating wheel/rotor actuators, odometry, and traffic light."""
        import mujoco

        vx, vy, vz, wz = self.active_cmd_vel_3d(now_mono=now_mono)
        wheel_targets = self.kinematics.inverse(vx, vy, wz) if self.has_wheels else None
        with self._arm_lock:
            arm_targets = dict(self._arm_targets)
        with self._lock:
            if wheel_targets is not None:
                for idx, aid in enumerate(self.wheel_act_ids):
                    if aid >= 0:
                        self.data.ctrl[aid] = float(wheel_targets[idx])
            elif self.is_quadrotor:
                self._step_quadrotor_controller_unlocked(vx, vy, vz, wz)
            if arm_targets:
                max_step = self._arm_max_vel_rad_s * float(self.model.opt.timestep)
                for jname, target in arm_targets.items():
                    idx = self._arm_joint_index.get(jname)
                    if idx is None:
                        continue
                    aid = self.arm_act_ids[idx]
                    if aid < 0:
                        continue
                    cur_ctrl = float(self.data.ctrl[aid])
                    diff = target - cur_ctrl
                    if abs(diff) > max_step:
                        diff = math.copysign(max_step, diff)
                    self.data.ctrl[aid] = self._clamp_arm_target(aid, cur_ctrl + diff)
            mujoco.mj_step(self.model, self.data)
            if self.has_wheels:
                wq = [float(self.data.qpos[a]) for a in self.wheel_qadr]
                wqd = [float(self.data.qvel[a]) for a in self.wheel_dadr]
                self.odometry.update(wq, wqd)
            elif self.is_quadrotor:
                self._update_aerial_odom_unlocked()
            sim_t = float(self.data.time)
            self.traffic_light.apply(self.model, sim_t)
            self.road_sign.apply(self.model)
            self._last_advance_wall = time.perf_counter()
            return sim_t

    def start(self) -> None:
        if self._running:
            return
        self._stop_event.clear()
        self._running = True
        self._last_advance_wall = time.perf_counter()

        def _loop() -> None:
            dt = float(self.model.opt.timestep)
            rtf = max(1e-3, float(self.phys["realtime_factor"]))
            wall_step = dt / rtf
            next_wall = time.perf_counter()
            ratio_window_sim = 0.0
            ratio_window_wall = time.perf_counter()
            try:
                while not self._stop_event.is_set():
                    self.step_once()
                    ratio_window_sim += dt
                    now = time.perf_counter()
                    elapsed_w = now - ratio_window_wall
                    if elapsed_w >= 0.5:
                        self.realtime_ratio = ratio_window_sim / max(elapsed_w, 1e-6)
                        ratio_window_sim = 0.0
                        ratio_window_wall = now
                    next_wall += wall_step
                    sleep_s = next_wall - now
                    if sleep_s > 0.0005:
                        self._stop_event.wait(min(sleep_s, 0.02))
                    elif sleep_s < -0.1:
                        next_wall = now
            except Exception as err:
                self.error = f"{type(err).__name__}: {err}"
            finally:
                self._running = False

        self._sim_thread = threading.Thread(target=_loop, name="nerv-ros2-sim", daemon=True)
        self._sim_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._sim_thread is not None:
            self._sim_thread.join(timeout=3.0)
            self._sim_thread = None
        self._running = False
        if self._render is not None:
            self._render.close()
            self._render = None

    def physics_alive(self) -> bool:
        return self._running and (time.perf_counter() - self._last_advance_wall) < float(
            self.phys["sim_dead_wall_s"]
        )

    def model_cameras(self) -> list[str]:
        import mujoco

        out: list[str] = []
        for cid in range(self.model.ncam):
            name = mujoco.mj_id2name(self.model, mujoco.mjtObj.mjOBJ_CAMERA, cid)
            if name:
                out.append(str(name))
        return out

    def camera_info(self, camera_name: str, frame_id: str) -> dict[str, Any]:
        import mujoco

        cid = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_CAMERA, camera_name)
        if cid < 0:
            raise KeyError(f"Camera {camera_name!r} not found in model")
        fovy = float(self.model.cam_fovy[cid])
        return pinhole_camera_info_dict(
            int(self.phys["render_width"]),
            int(self.phys["render_height"]),
            fovy,
            frame_id,
        )

    def render_camera(self, camera_name: str) -> tuple[np.ndarray, float]:
        import mujoco

        if self._render is None:
            raise RuntimeError("Renderer is disabled")
        cid = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_CAMERA, camera_name)
        if cid < 0:
            raise KeyError(f"Camera {camera_name!r} not found")

        def _job(renderer: Any) -> tuple[np.ndarray, float]:
            with self._lock:
                renderer.update_scene(self.data, camera=camera_name)
                t = float(self.data.time)
            return renderer.render().copy(), t

        return self._render.run(_job)

    def render_camera_rgbd(self, camera_name: str) -> tuple[np.ndarray, np.ndarray, float]:
        import mujoco

        if self._render is None:
            raise RuntimeError("Renderer is disabled")
        cid = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_CAMERA, camera_name)
        if cid < 0:
            raise KeyError(f"Camera {camera_name!r} not found")

        def _job(renderer: Any) -> tuple[np.ndarray, np.ndarray, float]:
            with self._lock:
                renderer.update_scene(self.data, camera=camera_name)
                t = float(self.data.time)
            rgb = renderer.render().copy()
            renderer.enable_depth_rendering()
            try:
                depth = np.ascontiguousarray(renderer.render(), dtype="<f4").copy()
            finally:
                renderer.disable_depth_rendering()
            return rgb, depth, t

        return self._render.run(_job)

    def render_chase(self) -> tuple[np.ndarray, float]:
        if self._render is None:
            raise RuntimeError("Renderer is disabled")
        back_m = float(self.phys["chase_back_m"])
        up_m = float(self.phys["chase_up_m"])

        def _job(renderer: Any) -> tuple[np.ndarray, float]:
            with self._lock:
                pos = np.array(self.data.xpos[self.base_body], dtype=np.float64)
                _xyz, _quat, yaw = self._base_pose_unlocked()
                cam = self._chase_cam
                cam.lookat[:] = pos
                cam.azimuth = math.degrees(yaw) + float(self._view_target["yaw"])
                cam.elevation = max(
                    float(self.phys["chase_pitch_min_deg"]),
                    min(
                        float(self.phys["chase_pitch_max_deg"]),
                        -math.degrees(math.atan2(up_m, back_m)) + float(self._view_target["pitch"]),
                    ),
                )
                cam.distance = max(
                    float(self.phys["chase_min_m"]),
                    math.hypot(back_m, up_m) * float(self._view_target["zoom"]),
                )
                renderer.update_scene(self.data, camera=cam, scene_option=self._chase_opt)
                t = float(self.data.time)
            return renderer.render().copy(), t

        return self._render.run(_job)

    def set_view(self, zoom: float | None = None, yaw: float | None = None, pitch: float | None = None) -> dict:
        with self._lock:
            if zoom is not None and math.isfinite(float(zoom)):
                self._view_target["zoom"] = max(0.3, min(4.0, float(zoom)))
            if yaw is not None and math.isfinite(float(yaw)):
                self._view_target["yaw"] = float(yaw)
            if pitch is not None and math.isfinite(float(pitch)):
                self._view_target["pitch"] = float(pitch)
            return dict(self._view_target)

    def capture_lidar(self) -> LidarScan:
        with self._lock:
            return self.lidar.scan(self.model, self.data)

    def read_sensor_snapshot(self) -> dict[str, Any]:
        """Atomic snapshot of simulation time, wheel odometry, joints, and IMU."""
        with self._lock:
            sim_t = float(self.data.time)
            odom = self.odometry.state
            joint_names: list[str] = []
            joint_pos: list[float] = []
            joint_vel: list[float] = []
            if self.has_wheels:
                for name, qadr, dadr in zip(WHEEL_JOINTS, self.wheel_qadr, self.wheel_dadr):
                    joint_names.append(name)
                    joint_pos.append(float(self.data.qpos[qadr]))
                    joint_vel.append(float(self.data.qvel[dadr]))
            for name, qadr, dadr in zip(self.arm_joint_names, self.arm_qadr, self.arm_dadr):
                joint_names.append(name)
                joint_pos.append(float(self.data.qpos[qadr]))
                joint_vel.append(float(self.data.qvel[dadr]))
            for name, qadr, dadr in zip(self.rotor_joint_names, self.rotor_qadr, self.rotor_dadr):
                joint_names.append(name)
                joint_pos.append(float(self.data.qpos[qadr]))
                joint_vel.append(float(self.data.qvel[dadr]))

            _xyz, quat_wxyz, _yaw = self._base_pose_unlocked()
            quat_xyzw = mj_quat_wxyz_to_ros_xyzw(quat_wxyz)
            if self._imu_gyro_adr is not None:
                a0, a1 = self._imu_gyro_adr
                gyro = tuple(float(v) for v in self.data.sensordata[a0:a1])
            elif self.free_dadr >= 0:
                gyro = tuple(float(v) for v in self.data.qvel[self.free_dadr + 3 : self.free_dadr + 6])
            else:
                gyro = (0.0, 0.0, 0.0)
            if self._imu_accel_adr is not None:
                a0, a1 = self._imu_accel_adr
                accel = tuple(float(v) for v in self.data.sensordata[a0:a1])
            else:
                accel = (0.0, 0.0, 9.81)
            tof_down = self._read_tof_down_unlocked()

            return {
                "sim_time": sim_t,
                "odom": odom,
                "odom_z": self._odom_z,
                "odom_vz": self._odom_vz,
                "tof_down_m": tof_down,
                "flight_state": self._flight_state if self.is_quadrotor else None,
                "joint_names": joint_names,
                "joint_pos": joint_pos,
                "joint_vel": joint_vel,
                "imu_quat_xyzw": quat_xyzw,
                "imu_gyro": gyro,
                "imu_accel": accel,
            }

    def _base_pose_unlocked(self) -> tuple[np.ndarray, np.ndarray, float]:
        if self.free_qadr >= 0:
            xyz = np.array(self.data.qpos[self.free_qadr : self.free_qadr + 3], dtype=np.float64)
            quat = np.array(self.data.qpos[self.free_qadr + 3 : self.free_qadr + 7], dtype=np.float64)
        else:
            xyz = np.array(self.data.xpos[self.base_body], dtype=np.float64)
            quat = np.array(self.data.xquat[self.base_body], dtype=np.float64)
        w, x, y, z = float(quat[0]), float(quat[1]), float(quat[2]), float(quat[3])
        yaw = math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))
        return xyz, quat, yaw

    def add_state_listener(self, listener: Callable[[str, Any], None]) -> None:
        with self._lock:
            self._state_listeners.append(listener)

    def remove_state_listener(self, listener: Callable[[str, Any], None]) -> None:
        with self._lock:
            self._state_listeners = [fn for fn in self._state_listeners if fn is not listener]

    def _notify_state_listeners(self, key: str, value: Any) -> None:
        with self._lock:
            listeners = list(self._state_listeners)
        for listener in listeners:
            try:
                listener(key, value)
            except Exception as err:
                _log.warning("World state listener failed for %s=%s: %s", key, value, err)

    def set_traffic_light_mode(self, mode: str, *, _notify: bool = True) -> str:
        with self._lock:
            resolved = self.traffic_light.set_mode(mode)
            self.traffic_light.apply(self.model, float(self.data.time), force=True)
        if _notify:
            self._notify_state_listeners("traffic_light_mode", resolved)
        return resolved

    def set_junction_sign(self, mode: str, *, _notify: bool = True) -> str:
        with self._lock:
            resolved = self.road_sign.set_mode(mode, self.model)
        if _notify:
            self._notify_state_listeners("junction_sign", resolved)
        return resolved

    def active_robot_ids(self) -> list[str]:
        with self._lock:
            if self.roster_managed:
                return [str(r["robot_instance_id"]) for r in self.roster]
            return [self.body_name]

    def status(self) -> dict[str, Any]:
        with self._lock:
            xyz, _quat, yaw = self._base_pose_unlocked()
            t = float(self.data.time)
            odom = self.odometry.state
            return {
                "world_instance_id": self.world_instance_id,
                "world": self.world_name,
                "body": self.body_name,
                "epoch": self.epoch,
                "sim_time": round(t, 4),
                "spawned": True,
                "realtime_ratio": round(self.realtime_ratio, 2),
                "base": {
                    "x": round(float(xyz[0]), 4),
                    "y": round(float(xyz[1]), 4),
                    "z": round(float(xyz[2]), 4),
                    "yaw_deg": round(math.degrees(yaw) % 360.0, 2),
                },
                "odometry": {
                    "x": round(odom.x, 4),
                    "y": round(odom.y, 4),
                    "z": round(self._odom_z, 4),
                    "yaw_rad": round(odom.yaw, 4),
                    "vx": round(odom.vx, 4),
                    "vy": round(odom.vy, 4),
                    "vz": round(self._odom_vz, 4),
                    "wz": round(odom.wz, 4),
                },
                **(
                    {
                        "flight_state": self._flight_state,
                        "tof_down_m": round(tof, 4) if (tof := self._read_tof_down_unlocked()) is not None else None,
                        "drone_aero": self.drone_aero_state(),
                    }
                    if self.is_quadrotor
                    else {}
                ),
                "traffic_light": {
                    "mode": self.traffic_light.mode,
                    "state": self.traffic_light.current_state,
                },
                "junction_sign": self.road_sign.mode,
            }

    def operator_geometry(self) -> dict[str, Any]:
        """Operator-only bounding boxes (never sent to agent observations)."""
        import mujoco

        with self._lock:
            lo = np.array([math.inf, math.inf, math.inf], dtype=np.float64)
            hi = np.array([-math.inf, -math.inf, -math.inf], dtype=np.float64)
            for gid in range(self.model.ngeom):
                if int(self.model.body_rootid[self.model.geom_bodyid[gid]]) != self.base_body:
                    continue
                pos = self.data.geom_xpos[gid]
                rad = float(self.model.geom_rbound[gid])
                lo = np.minimum(lo, pos - rad)
                hi = np.maximum(hi, pos + rad)
            if not np.isfinite(lo).all():
                lo = np.zeros(3)
                hi = np.zeros(3)
            scene_boxes: list[dict[str, Any]] = []
            for gid in range(self.model.ngeom):
                if int(self.model.geom_group[gid]) != 4:
                    continue
                if int(self.model.geom_type[gid]) == int(mujoco.mjtGeom.mjGEOM_PLANE):
                    continue
                pos = self.data.geom_xpos[gid]
                rad = float(self.model.geom_rbound[gid])
                gname = mujoco.mj_id2name(self.model, mujoco.mjtObj.mjOBJ_GEOM, gid) or f"geom_{gid}"
                scene_boxes.append(
                    {
                        "name": gname,
                        "bounds": [(pos - rad).round(4).tolist(), (pos + rad).round(4).tolist()],
                    }
                )
            robot_ids = self.active_robot_ids()
            robots_map = {
                rid: {
                    "robot_instance_id": rid,
                    "bounds": [lo.round(4).tolist(), hi.round(4).tolist()],
                }
                for rid in robot_ids
            }
            return {
                "world_instance_id": self.world_instance_id,
                "epoch": self.epoch,
                "robots": robots_map,
                "collision_geometry": scene_boxes,
            }

    def configuration_receipt(self) -> dict[str, Any]:
        robot_ids = self.active_robot_ids()
        return {
            "world_instance_id": self.world_instance_id,
            "world": self.world_name,
            "topology_revision": self.topology_revision,
            "roster": [dict(r) for r in self.roster],
            "rendering_readiness": {
                rid: {
                    "state": "ready" if self._render is not None else "disabled"
                }
                for rid in robot_ids
            },
        }

    def control_describe(self) -> dict[str, Any]:
        with self._lock:
            sign_modes = sorted(self.road_sign.materials) or ["straight", "right_turn"]
            state: dict[str, Any] = {
                **self.configuration_receipt(),
                "traffic_light": {
                    "mode": self.traffic_light.mode,
                    "state": self.traffic_light.current_state,
                },
                "junction_sign": self.road_sign.mode,
            }
            aero = self.drone_aero_state() if self.is_quadrotor else None
            if aero is not None:
                state["drone_aero"] = aero
            revision = self._control_revision
        commands: list[dict[str, Any]] = [
            {
                "name": "reset",
                "description": "Reset robot pose, zero velocity actuators, and restore scene state.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                "effect": "invalidate_observations",
            },
            {
                "name": "set_traffic_light",
                "description": "Set traffic light controller mode (auto cycle or forced color).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "mode": {
                            "type": "string",
                            "enum": ["auto", "red", "yellow", "green"],
                            "default": state["traffic_light"]["mode"],
                            "description": "Traffic light mode.",
                        }
                    },
                    "required": ["mode"],
                    "additionalProperties": False,
                },
                "effect": "update_scene",
            },
            {
                "name": "set_junction_sign",
                "description": "Switch the junction road sign display.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "mode": {
                            "type": "string",
                            "enum": sign_modes,
                            "default": state["junction_sign"],
                            "description": "Junction sign mode.",
                        }
                    },
                    "required": ["mode"],
                    "additionalProperties": False,
                },
                "effect": "update_scene",
            },
        ]
        if aero is not None:
            commands.append(
                {
                    "name": "set_drone_aero",
                    "description": "Toggle quadrotor lumped aerodynamics (drag, ground effect, motor lag, crosswind, battery sag).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "enabled": {
                                "type": "boolean",
                                "title": "Enable Drone Aero",
                                "description": "Enable aerodynamic drag, ground effect, motor lag, and disturbances.",
                                "default": aero["enabled"],
                            },
                            "ground_effect": {
                                "type": "boolean",
                                "title": "Ground Effect (Cheeseman-Bennett)",
                                "description": "Enable near-helipad lift boost below 15 cm AGL.",
                                "default": aero["ground_effect"],
                            },
                            "motor_lag_ms": {
                                "type": "number",
                                "title": "Motor Lag (ms)",
                                "minimum": 0.0,
                                "maximum": 80.0,
                                "default": aero["motor_lag_ms"],
                            },
                            "crosswind_n": {
                                "type": "number",
                                "title": "Crosswind Gust (N)",
                                "minimum": 0.0,
                                "maximum": 0.4,
                                "default": aero["crosswind_n"],
                            },
                            "battery_sag": {
                                "type": "number",
                                "title": "Battery Thrust Scale",
                                "minimum": 0.75,
                                "maximum": 1.0,
                                "default": aero["battery_sag"],
                            },
                        },
                        "required": ["enabled"],
                        "additionalProperties": False,
                    },
                    "effect": "update_scene",
                }
            )
        return {
            "domain": "world_control",
            "mode": "sim",
            "instance_id": self.epoch,
            "revision": revision,
            "commands": commands,
            "state": state,
        }

    def control_invoke(self, request: dict[str, Any]) -> dict[str, Any]:
        notifications: list[tuple[str, Any]] = []
        with self._lock:
            if request.get("instance_id") != self.epoch:
                raise ValueError("World instance changed")
            req_id = request.get("request_id")
            if not isinstance(req_id, str) or not req_id:
                raise ValueError("A request ID is required")
            if req_id in self._control_receipts:
                prev, receipt = self._control_receipts[req_id]
                if prev != request:
                    raise ValueError("Request ID was reused with different contents")
                return receipt
            if request.get("revision") != self._control_revision:
                raise ValueError("World revision changed; refresh before applying")
            command = request.get("command")
            arguments = request.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                raise ValueError("Command arguments must be an object")
            if command == "reset":
                if arguments:
                    raise ValueError("reset takes no arguments")
                self.reset()
                message = "World reset applied; prior observations invalidated"
            elif command == "set_traffic_light":
                if set(arguments) != {"mode"}:
                    raise ValueError("set_traffic_light requires exactly mode")
                mode = self.set_traffic_light_mode(str(arguments["mode"]), _notify=False)
                notifications.append(("traffic_light_mode", mode))
                message = f"Traffic light set to {mode} ({self.traffic_light.current_state})"
            elif command == "set_junction_sign":
                if set(arguments) != {"mode"}:
                    raise ValueError("set_junction_sign requires exactly mode")
                mode = self.set_junction_sign(str(arguments["mode"]), _notify=False)
                notifications.append(("junction_sign", mode))
                message = f"Junction sign set to {mode}"
            elif command == "set_drone_aero" and self.is_quadrotor:
                allowed = {"enabled", "ground_effect", "motor_lag_ms", "crosswind_n", "battery_sag"}
                unknown = set(arguments) - allowed
                if unknown:
                    raise ValueError(f"Unknown set_drone_aero arguments: {sorted(unknown)}")
                if "enabled" not in arguments or not isinstance(arguments["enabled"], bool):
                    raise ValueError("set_drone_aero requires boolean enabled")
                if "ground_effect" in arguments and not isinstance(arguments["ground_effect"], bool):
                    raise ValueError("ground_effect must be a boolean")
                prev_aero = self.drone_aero_state()
                updated = self.set_drone_aero(
                    enabled=arguments["enabled"],
                    ground_effect=arguments.get("ground_effect"),
                    motor_lag_ms=arguments.get("motor_lag_ms"),
                    crosswind_n=arguments.get("crosswind_n"),
                    battery_sag=arguments.get("battery_sag"),
                    _notify=False,
                )
                for field, param_key in (
                    ("enabled", "drone_aero_enabled"),
                    ("ground_effect", "drone_ground_effect"),
                    ("motor_lag_ms", "drone_motor_lag_ms"),
                    ("crosswind_n", "drone_crosswind_n"),
                    ("battery_sag", "drone_battery_sag"),
                ):
                    if updated[field] != prev_aero[field]:
                        notifications.append((param_key, updated[field]))
                state_txt = "ON" if updated["enabled"] else "OFF (Ideal Rigid-Body)"
                message = (
                    f"Drone aero set to {state_txt} "
                    f"(GE={'on' if updated['ground_effect'] else 'off'}, "
                    f"lag={updated['motor_lag_ms']:.0f}ms, "
                    f"wind={updated['crosswind_n']:.2f}N, sag={updated['battery_sag']:.2f})"
                )
            else:
                raise ValueError("World does not declare this command")
            self._control_revision += 1
            receipt = {
                "ok": True,
                "instance_id": self.epoch,
                "revision": self._control_revision,
                "message": message,
            }
            self._control_receipts[req_id] = (dict(request), receipt)
        for key, val in notifications:
            self._notify_state_listeners(key, val)
        return receipt

    def transact_topology(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if payload.get("expected_revision") != self.topology_revision:
                return {
                    "ok": False,
                    "message": "World topology revision mismatch",
                    "topology_revision": self.topology_revision,
                }
            if "add" in payload:
                slot = dict(payload["add"])
                rid = str(slot.get("robot_instance_id", ""))
                if not rid:
                    return {
                        "ok": False,
                        "message": "Missing robot_instance_id",
                        "topology_revision": self.topology_revision,
                    }
                if any(r.get("robot_instance_id") == rid for r in self.roster):
                    return {
                        "ok": False,
                        "message": "Robot identity already exists",
                        "topology_revision": self.topology_revision,
                    }
                if len(self.roster) >= 1:
                    return {
                        "ok": False,
                        "message": "ROS 2 city world supports one active robot entity per instance",
                        "topology_revision": self.topology_revision,
                    }
                self.roster.append(slot)
                spawn = slot.get("spawn")
                if isinstance(spawn, dict) and {"x", "y", "z", "yaw"} <= set(spawn):
                    self.reset((spawn["x"], spawn["y"], spawn["z"], spawn["yaw"]))
            elif "remove" in payload:
                rid = str(payload["remove"])
                if not any(r.get("robot_instance_id") == rid for r in self.roster):
                    return {
                        "ok": False,
                        "message": f"Unknown robot {rid!r}",
                        "topology_revision": self.topology_revision,
                    }
                self.roster = [r for r in self.roster if r.get("robot_instance_id") != rid]
                self.set_cmd_vel(0.0, 0.0, 0.0)
            else:
                return {
                    "ok": False,
                    "message": "Provide add or remove",
                    "topology_revision": self.topology_revision,
                }
            self.topology_revision += 1
            return {
                "ok": True,
                "topology_revision": self.topology_revision,
                "configuration": self.configuration_receipt(),
            }


class Ros2WorldPublisher:
    """ROS 2 Jazzy bridge node wrapping MuJoCoRos2Sim."""

    def __init__(
        self,
        sim: MuJoCoRos2Sim,
        *,
        node_name: str = "nerv_world_ros2",
        topic_prefix: str = "",
        odom_hz: float = 50.0,
        lidar_hz: float = 10.0,
        camera_fps: float = 15.0,
        enable_cmd_vel_compat: bool = True,
        enable_odom_compat: bool = True,
    ) -> None:
        self.sim = sim
        self.node_name = node_name
        self.topic_prefix = str(topic_prefix or "").strip()
        self.odom_hz = max(1.0, float(odom_hz))
        self.lidar_hz = max(1.0, float(lidar_hz))
        self.camera_fps = max(1.0, float(camera_fps))
        self.enable_cmd_vel_compat = bool(enable_cmd_vel_compat)
        self.enable_odom_compat = bool(enable_odom_compat)

        self._ctx: Any = None
        self._node: Any = None
        self._executor: Any = None
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._param_sync_guard = threading.local()
        self._state_listener: Callable[[str, str], None] | None = None

    def _topic(self, path: str) -> str:
        return _join_topic(self.topic_prefix, path)

    def start(self) -> None:
        import rclpy
        from geometry_msgs.msg import TransformStamped, Twist, TwistStamped
        from nav_msgs.msg import Odometry
        from rcl_interfaces.msg import SetParametersResult
        from rclpy.context import Context
        from rclpy.executors import SingleThreadedExecutor
        from rclpy.parameter import Parameter
        from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
        from rosgraph_msgs.msg import Clock
        from sensor_msgs.msg import CameraInfo, Image as RosImage, Imu, JointState, LaserScan, Range
        from std_srvs.srv import SetBool, Trigger
        from tf2_msgs.msg import TFMessage

        self._stop_event.clear()
        ctx = Context()
        rclpy.init(args=None, context=ctx)
        node = None
        executor = None
        try:
            node = rclpy.create_node(self.node_name, context=ctx)

            reliable_qos = QoSProfile(
                history=HistoryPolicy.KEEP_LAST,
                depth=10,
                reliability=ReliabilityPolicy.RELIABLE,
                durability=DurabilityPolicy.VOLATILE,
            )
            cam_qos = QoSProfile(
                history=HistoryPolicy.KEEP_LAST,
                depth=2,
                reliability=ReliabilityPolicy.RELIABLE,
                durability=DurabilityPolicy.VOLATILE,
            )

            # Publishers (all RELIABLE so both RELIABLE and BEST_EFFORT subscribers connect seamlessly).
            clock_pub = node.create_publisher(Clock, "/clock", reliable_qos)
            odom_pub = node.create_publisher(Odometry, self._topic("/base_controller/odom"), reliable_qos)
            odom_compat_pub = (
                node.create_publisher(Odometry, self._topic("/odom"), reliable_qos) if self.enable_odom_compat else None
            )
            tf_pub = node.create_publisher(TFMessage, "/tf", reliable_qos)
            joint_pub = node.create_publisher(JointState, self._topic("/joint_states"), reliable_qos)
            imu_pub = node.create_publisher(Imu, self._topic("/imu/data"), reliable_qos)
            scan_pub = (
                node.create_publisher(LaserScan, self._topic("/scan"), reliable_qos)
                if self.sim.has_lidar
                else None
            )
            range_down_pub = (
                node.create_publisher(Range, self._topic("/range/down"), reliable_qos)
                if self.sim.has_tof_down
                else None
            )

            cam_pubs: list[tuple[str, str, Any, Any, Any, dict[str, Any]]] = []
            avail_cams = set(self.sim.model_cameras())
            if "front_camera" in avail_cams:
                cam_pubs.append(
                    (
                        "front_camera",
                        "front_camera_optical_frame",
                        node.create_publisher(RosImage, self._topic("/front_camera/image_raw"), cam_qos),
                        node.create_publisher(RosImage, self._topic("/front_camera/depth/image_raw"), cam_qos),
                        node.create_publisher(CameraInfo, self._topic("/front_camera/camera_info"), cam_qos),
                        self.sim.camera_info("front_camera", "front_camera_optical_frame"),
                    )
                )
            if "wrist_camera" in avail_cams:
                cam_pubs.append(
                    (
                        "wrist_camera",
                        "wrist_camera_optical_frame",
                        node.create_publisher(RosImage, self._topic("/wrist_camera/image_raw"), cam_qos),
                        node.create_publisher(RosImage, self._topic("/wrist_camera/depth/image_raw"), cam_qos),
                        node.create_publisher(CameraInfo, self._topic("/wrist_camera/camera_info"), cam_qos),
                        self.sim.camera_info("wrist_camera", "wrist_camera_optical_frame"),
                    )
                )

            # Subscribers.
            def _on_twist_stamped(msg: Any) -> None:
                self.sim.set_cmd_vel(
                    msg.twist.linear.x,
                    msg.twist.linear.y,
                    msg.twist.angular.z,
                    vz=msg.twist.linear.z,
                )

            def _on_twist(msg: Any) -> None:
                self.sim.set_cmd_vel(
                    msg.linear.x,
                    msg.linear.y,
                    msg.angular.z,
                    vz=msg.linear.z,
                )

            def _on_arm_joint_commands(msg: Any) -> None:
                try:
                    self.sim.set_arm_targets(msg.name, msg.position)
                except Exception as err:
                    _log.warning("Ignored invalid arm joint command: %s", err)

            node.create_subscription(
                TwistStamped, self._topic("/base_controller/cmd_vel"), _on_twist_stamped, reliable_qos
            )
            if self.enable_cmd_vel_compat:
                node.create_subscription(Twist, self._topic("/cmd_vel"), _on_twist, reliable_qos)
            if self.sim.arm_joint_names:
                node.create_subscription(
                    JointState,
                    self._topic("/arm_controller/joint_commands"),
                    _on_arm_joint_commands,
                    reliable_qos,
                )

            # Dynamic parameters for traffic light & junction sign control (atomic validation + sync).
            node.declare_parameter("traffic_light_mode", self.sim.traffic_light.mode)
            node.declare_parameter("junction_sign", self.sim.road_sign.mode)
            if self.sim.is_quadrotor:
                aero0 = self.sim.drone_aero_state()
                node.declare_parameter("drone_aero_enabled", bool(aero0["enabled"]))
                node.declare_parameter("drone_ground_effect", bool(aero0["ground_effect"]))
                node.declare_parameter("drone_motor_lag_ms", float(aero0["motor_lag_ms"]))
                node.declare_parameter("drone_crosswind_n", float(aero0["crosswind_n"]))
                node.declare_parameter("drone_battery_sag", float(aero0["battery_sag"]))

            def _on_params(params: list[Any]) -> SetParametersResult:
                if getattr(self._param_sync_guard, "active", False):
                    return SetParametersResult(successful=True)
                validated: list[tuple[str, Any]] = []
                aero_kwargs: dict[str, Any] = {}
                for p in params:
                    try:
                        if p.name == "traffic_light_mode":
                            validated.append((p.name, self.sim.traffic_light.validate_mode(str(p.value))))
                        elif p.name == "junction_sign":
                            validated.append((p.name, self.sim.road_sign.validate_mode(str(p.value))))
                        elif self.sim.is_quadrotor and p.name == "drone_aero_enabled":
                            aero_kwargs["enabled"] = bool(p.value)
                        elif self.sim.is_quadrotor and p.name == "drone_ground_effect":
                            aero_kwargs["ground_effect"] = bool(p.value)
                        elif self.sim.is_quadrotor and p.name == "drone_motor_lag_ms":
                            aero_kwargs["motor_lag_ms"] = self.sim._validate_aero_float(
                                "motor_lag_ms", p.value, 0.0, 80.0
                            )
                        elif self.sim.is_quadrotor and p.name == "drone_crosswind_n":
                            aero_kwargs["crosswind_n"] = self.sim._validate_aero_float(
                                "crosswind_n", p.value, 0.0, 0.4
                            )
                        elif self.sim.is_quadrotor and p.name == "drone_battery_sag":
                            aero_kwargs["battery_sag"] = self.sim._validate_aero_float(
                                "battery_sag", p.value, 0.75, 1.0
                            )
                    except ValueError as err:
                        return SetParametersResult(successful=False, reason=str(err))
                for pname, pval in validated:
                    if pname == "traffic_light_mode":
                        self.sim.set_traffic_light_mode(pval, _notify=False)
                    elif pname == "junction_sign":
                        self.sim.set_junction_sign(pval, _notify=False)
                if aero_kwargs:
                    self.sim.set_drone_aero(**aero_kwargs, _notify=False)
                return SetParametersResult(successful=True)

            node.add_on_set_parameters_callback(_on_params)

            def _sync_param_from_sim(key: str, value: Any) -> None:
                if self._stop_event.is_set() or self._node is None or not ctx.ok():
                    return
                if key.startswith("drone_") and not self.sim.is_quadrotor:
                    return
                self._param_sync_guard.active = True
                try:
                    node.set_parameters([Parameter(key, value=value)])
                except Exception as err:
                    if not self._stop_event.is_set():
                        _log.warning("Failed to sync ROS parameter %s=%s: %s", key, value, err)
                finally:
                    self._param_sync_guard.active = False

            self._state_listener = _sync_param_from_sim
            self.sim.add_state_listener(_sync_param_from_sim)

            # Convenience services for operator / test scripts.
            def _srv_reset(_req: Any, resp: Any) -> Any:
                self.sim.reset()
                resp.success = True
                resp.message = "Simulation reset to spawn pose"
                return resp

            def _srv_junction_sign(req: Any, resp: Any) -> Any:
                mode = "right_turn" if req.data else "straight"
                self.sim.set_junction_sign(mode)
                resp.success = True
                resp.message = f"West junction sign set to {mode}"
                return resp

            def _srv_tl_green(req: Any, resp: Any) -> Any:
                mode = "green" if req.data else "red"
                self.sim.set_traffic_light_mode(mode)
                resp.success = True
                resp.message = f"Traffic light set to {mode}"
                return resp

            def _srv_tl_auto(_req: Any, resp: Any) -> Any:
                self.sim.set_traffic_light_mode("auto")
                resp.success = True
                resp.message = "Traffic light restored to auto cycle"
                return resp

            node.create_service(Trigger, "/city/reset", _srv_reset)
            node.create_service(SetBool, "/city/set_junction_sign_right", _srv_junction_sign)
            node.create_service(SetBool, "/city/set_traffic_light_green", _srv_tl_green)
            node.create_service(Trigger, "/city/set_traffic_light_auto", _srv_tl_auto)
            if self.sim.is_quadrotor:

                def _srv_drone_aero(req: Any, resp: Any) -> Any:
                    state = self.sim.set_drone_aero(enabled=bool(req.data))
                    resp.success = True
                    resp.message = (
                        f"Drone aero {'enabled' if state['enabled'] else 'disabled (ideal rigid-body)'}"
                    )
                    return resp

                aero_srv_name = (
                    f"{self.topic_prefix}/set_drone_aero" if self.topic_prefix else "/kite1/set_drone_aero"
                )
                node.create_service(SetBool, aero_srv_name, _srv_drone_aero)

            executor = SingleThreadedExecutor(context=ctx)
            executor.add_node(node)
            self._ctx = ctx
            self._node = node
            self._executor = executor
        except BaseException:
            if self._state_listener is not None:
                self.sim.remove_state_listener(self._state_listener)
                self._state_listener = None
            if executor is not None:
                try:
                    executor.shutdown()
                except Exception:
                    pass
            if node is not None:
                try:
                    node.destroy_node()
                except Exception:
                    pass
            try:
                if ctx.ok():
                    rclpy.shutdown(context=ctx)
            except Exception:
                pass
            self._executor = None
            self._node = None
            self._ctx = None
            raise

        def _spin_worker() -> None:
            while not self._stop_event.is_set() and ctx.ok():
                try:
                    executor.spin_once(timeout_sec=0.02)
                except Exception:
                    if self._stop_event.is_set():
                        break
                    time.sleep(0.02)

        def _state_pub_worker() -> None:
            period = 1.0 / self.odom_hz
            while not self._stop_event.is_set() and ctx.ok():
                t0 = time.perf_counter()
                try:
                    snap = self.sim.read_sensor_snapshot()
                    sec, nsec = _sim_time_to_ros_stamp(snap["sim_time"])

                    clk = Clock()
                    clk.clock.sec = sec
                    clk.clock.nanosec = nsec
                    clock_pub.publish(clk)

                    odom_s = snap["odom"]
                    odom_z = float(snap.get("odom_z", 0.0))
                    odom_vz = float(snap.get("odom_vz", 0.0))
                    qx, qy, qz, qw = yaw_to_quat_xyzw(odom_s.yaw)

                    odom_msg = Odometry()
                    odom_msg.header.stamp.sec = sec
                    odom_msg.header.stamp.nanosec = nsec
                    odom_msg.header.frame_id = "odom"
                    odom_msg.child_frame_id = "base_footprint"
                    odom_msg.pose.pose.position.x = odom_s.x
                    odom_msg.pose.pose.position.y = odom_s.y
                    odom_msg.pose.pose.position.z = odom_z
                    odom_msg.pose.pose.orientation.x = qx
                    odom_msg.pose.pose.orientation.y = qy
                    odom_msg.pose.pose.orientation.z = qz
                    odom_msg.pose.pose.orientation.w = qw
                    odom_msg.twist.twist.linear.x = odom_s.vx
                    odom_msg.twist.twist.linear.y = odom_s.vy
                    odom_msg.twist.twist.linear.z = odom_vz
                    odom_msg.twist.twist.angular.z = odom_s.wz
                    odom_pub.publish(odom_msg)
                    if odom_compat_pub is not None:
                        odom_compat_pub.publish(odom_msg)

                    tf_msg = TFMessage()
                    tr = TransformStamped()
                    tr.header.stamp.sec = sec
                    tr.header.stamp.nanosec = nsec
                    tr.header.frame_id = "odom"
                    tr.child_frame_id = "base_footprint"
                    tr.transform.translation.x = odom_s.x
                    tr.transform.translation.y = odom_s.y
                    tr.transform.translation.z = odom_z
                    tr.transform.rotation.x = qx
                    tr.transform.rotation.y = qy
                    tr.transform.rotation.z = qz
                    tr.transform.rotation.w = qw
                    tf_msg.transforms.append(tr)
                    tf_pub.publish(tf_msg)

                    js = JointState()
                    js.header.stamp.sec = sec
                    js.header.stamp.nanosec = nsec
                    js.name = list(snap["joint_names"])
                    js.position = list(snap["joint_pos"])
                    js.velocity = list(snap["joint_vel"])
                    joint_pub.publish(js)

                    imu = Imu()
                    imu.header.stamp.sec = sec
                    imu.header.stamp.nanosec = nsec
                    imu.header.frame_id = "imu_link"
                    iqx, iqy, iqz, iqw = snap["imu_quat_xyzw"]
                    imu.orientation.x = iqx
                    imu.orientation.y = iqy
                    imu.orientation.z = iqz
                    imu.orientation.w = iqw
                    imu.angular_velocity.x, imu.angular_velocity.y, imu.angular_velocity.z = snap["imu_gyro"]
                    imu.linear_acceleration.x, imu.linear_acceleration.y, imu.linear_acceleration.z = snap["imu_accel"]
                    imu_pub.publish(imu)

                    if range_down_pub is not None:
                        rng = Range()
                        rng.header.stamp.sec = sec
                        rng.header.stamp.nanosec = nsec
                        rng.header.frame_id = "tof_down_link"
                        rng.radiation_type = Range.INFRARED
                        rng.field_of_view = 0.08
                        rng.min_range = 0.005
                        rng.max_range = 2.5
                        tof_val = snap.get("tof_down_m")
                        rng.range = float(tof_val) if tof_val is not None else float("inf")
                        range_down_pub.publish(rng)
                except Exception as err:
                    if self._stop_event.is_set():
                        break
                    _log.warning("ROS 2 state publish tick failed: %s: %s", type(err).__name__, err)
                self._stop_event.wait(max(0.0, period - (time.perf_counter() - t0)))

        def _lidar_pub_worker() -> None:
            if scan_pub is None or not self.sim.has_lidar:
                return
            period = 1.0 / self.lidar_hz
            while not self._stop_event.is_set() and ctx.ok():
                t0 = time.perf_counter()
                try:
                    scan = self.sim.capture_lidar()
                    sec, nsec = _sim_time_to_ros_stamp(scan.stamp_s)
                    msg = LaserScan()
                    msg.header.stamp.sec = sec
                    msg.header.stamp.nanosec = nsec
                    msg.header.frame_id = scan.frame_id
                    msg.angle_min = scan.angle_min
                    msg.angle_max = scan.angle_max
                    msg.angle_increment = scan.angle_increment
                    msg.time_increment = 0.0
                    msg.scan_time = period
                    msg.range_min = scan.range_min
                    msg.range_max = scan.range_max
                    msg.ranges = [float(v) for v in scan.ranges]
                    scan_pub.publish(msg)
                except Exception as err:
                    if self._stop_event.is_set():
                        break
                    _log.warning("ROS 2 LiDAR publish tick failed: %s: %s", type(err).__name__, err)
                self._stop_event.wait(max(0.0, period - (time.perf_counter() - t0)))

        def _camera_pub_worker() -> None:
            if not cam_pubs or self.sim._render is None:
                return
            period = 1.0 / self.camera_fps
            while not self._stop_event.is_set() and ctx.ok():
                t0 = time.perf_counter()
                for cam_name, frame_id, img_pub, depth_pub, info_pub, info_dict in cam_pubs:
                    if self._stop_event.is_set():
                        break
                    try:
                        rgb, depth, sim_t = self.sim.render_camera_rgbd(cam_name)
                        sec, nsec = _sim_time_to_ros_stamp(sim_t)
                        img_msg = RosImage()
                        img_msg.header.stamp.sec = sec
                        img_msg.header.stamp.nanosec = nsec
                        img_msg.header.frame_id = frame_id
                        img_msg.height = int(rgb.shape[0])
                        img_msg.width = int(rgb.shape[1])
                        img_msg.encoding = "rgb8"
                        img_msg.is_bigendian = 0
                        img_msg.step = int(rgb.shape[1]) * 3
                        img_msg.data = rgb.tobytes()

                        depth_msg = RosImage()
                        depth_msg.header.stamp.sec = sec
                        depth_msg.header.stamp.nanosec = nsec
                        depth_msg.header.frame_id = frame_id
                        depth_msg.height = int(depth.shape[0])
                        depth_msg.width = int(depth.shape[1])
                        depth_msg.encoding = "32FC1"
                        depth_msg.is_bigendian = 0
                        depth_msg.step = int(depth.shape[1]) * 4
                        depth_msg.data = depth.tobytes()

                        ci = CameraInfo()
                        ci.header.stamp.sec = sec
                        ci.header.stamp.nanosec = nsec
                        ci.header.frame_id = info_dict["frame_id"]
                        ci.width = info_dict["width"]
                        ci.height = info_dict["height"]
                        ci.distortion_model = info_dict["distortion_model"]
                        ci.d = list(info_dict["d"])
                        ci.k = list(info_dict["k"])
                        ci.r = list(info_dict["r"])
                        ci.p = list(info_dict["p"])

                        img_pub.publish(img_msg)
                        depth_pub.publish(depth_msg)
                        info_pub.publish(ci)
                    except Exception as err:
                        if self._stop_event.is_set():
                            break
                        _log.warning(
                            "ROS 2 camera %s publish tick failed: %s: %s",
                            cam_name,
                            type(err).__name__,
                            err,
                        )
                self._stop_event.wait(max(0.0, period - (time.perf_counter() - t0)))

        for name, target in (
            ("ros2-world-spin", _spin_worker),
            ("ros2-world-state", _state_pub_worker),
            ("ros2-world-lidar", _lidar_pub_worker),
            ("ros2-world-camera", _camera_pub_worker),
        ):
            th = threading.Thread(target=target, name=name, daemon=True)
            th.start()
            self._threads.append(th)

    def stop(self) -> None:
        self._stop_event.set()
        if self._state_listener is not None:
            self.sim.remove_state_listener(self._state_listener)
            self._state_listener = None
        for th in self._threads:
            th.join(timeout=3.0)
        self._threads.clear()
        if self._executor is not None:
            try:
                self._executor.shutdown()
            except Exception:
                pass
            self._executor = None
        if self._node is not None:
            try:
                self._node.destroy_node()
            except Exception:
                pass
            self._node = None
        if self._ctx is not None:
            try:
                import rclpy

                if self._ctx.ok():
                    rclpy.shutdown(context=self._ctx)
            except Exception:
                pass
            self._ctx = None


def build_world_app(
    sim: MuJoCoRos2Sim,
    cors_origins: list[str],
    body_sensors: list[dict[str, Any]] | None = None,
) -> Any:
    """Build the NERV World / SharedWorld HTTP control plane."""
    import anyio.to_thread
    from fastapi import FastAPI, HTTPException
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

    app = FastAPI(title=f"NERV ROS 2 world · {sim.world_name}")
    app.add_middleware(
        CORSMiddleware, allow_origins=cors_origins, allow_methods=["*"], allow_headers=["*"]
    )
    fps = max(1, int(sim.phys["stream_fps"]))
    quality = int(sim.phys["jpeg_quality"])
    declared_sensors = list(body_sensors or [])

    def _camera_alias_map() -> dict[str, str]:
        cams = set(sim.model_cameras())
        aliases: dict[str, str] = {}
        if "front_camera" in cams:
            aliases["camera:front"] = "front_camera"
            aliases["front"] = "front_camera"
        if "wrist_camera" in cams:
            aliases["camera:wrist"] = "wrist_camera"
            aliases["wrist"] = "wrist_camera"
        for spec in declared_sensors:
            if not isinstance(spec, dict):
                continue
            sname = str(spec.get("name") or "").strip()
            scam = str(spec.get("camera") or "").strip()
            if sname and scam and scam in cams:
                aliases[sname] = scam
                aliases[sname.removeprefix("camera:")] = scam
        for cam in cams:
            aliases[f"camera:{cam}"] = cam
            aliases[cam] = cam
        return aliases

    def _resolve_camera(name: str) -> str:
        aliases = _camera_alias_map()
        if name in aliases:
            return aliases[name]
        stripped = name.removeprefix("camera:")
        return aliases.get(stripped, stripped)

    def _offered_sensors() -> list[str]:
        cams = list(sim.model_cameras())
        cam_set = set(cams)
        offered: list[str] = []
        seen: set[str] = set()
        aliased_cams: set[str] = set()

        def _add(item: str) -> None:
            if item and item not in seen:
                seen.add(item)
                offered.append(item)

        for spec in declared_sensors:
            if not isinstance(spec, dict):
                continue
            sname = str(spec.get("name") or "").strip()
            scam = str(spec.get("camera") or "").strip()
            if not sname:
                continue
            if scam:
                if scam in cam_set:
                    _add(sname)
                    aliased_cams.add(scam)
            elif sname.startswith("lidar:"):
                if sim.has_lidar:
                    _add(sname)
            elif sname.startswith(("range:", "flow:")):
                if sim.has_tof_down:
                    _add(sname)
            elif sname.startswith("imu:"):
                _add(sname)
        if "front_camera" in cam_set and "front_camera" not in aliased_cams:
            _add("camera:front")
            aliased_cams.add("front_camera")
        if "wrist_camera" in cam_set and "wrist_camera" not in aliased_cams:
            _add("camera:wrist")
            aliased_cams.add("wrist_camera")
        if sim.has_lidar:
            _add("lidar:scan")
        if sim.has_tof_down:
            _add("range:down")
            _add("flow:down")
        _add("imu:base")
        for cam in cams:
            if cam not in aliased_cams:
                _add(f"camera:{cam}")
        return offered

    def _mjpeg(render_fn: Callable[[], tuple[np.ndarray, float]]) -> StreamingResponse:
        async def _gen():
            while True:
                t0 = time.perf_counter()
                try:
                    rgb, _t = await anyio.to_thread.run_sync(render_fn)
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + _jpeg(rgb, quality) + b"\r\n"
                except Exception:
                    pass
                await asyncio.sleep(max(0.0, 1.0 / fps - (time.perf_counter() - t0)))

        return StreamingResponse(_gen(), media_type="multipart/x-mixed-replace; boundary=frame")

    def _health_payload() -> dict[str, Any]:
        alive = sim.physics_alive() if sim._sim_thread is not None else (not sim.error)
        return {
            "ok": alive,
            "node": "world",
            "world": sim.world_instance_id,
            "body": sim.body_name,
            "epoch": sim.epoch,
            "error": sim.error,
            "launch_token": os.environ.get("NERV_LAUNCH_TOKEN", ""),
            "sim_time": round(float(sim.data.time), 3),
            "realtime_factor": float(sim.phys["realtime_factor"]),
            "realtime_ratio": round(sim.realtime_ratio, 2),
            "spawned": True,
            "configuration": sim.configuration_receipt(),
        }

    def _authorize_world_token(request: FastApiRequest) -> None:
        expected = os.environ.get("NERV_LAUNCH_TOKEN", "")
        supplied = request.headers.get("x-nerv-world-token", "")
        if not expected or not secrets.compare_digest(expected, supplied):
            raise HTTPException(403, "Host World authorization required")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return _health_payload()

    @app.get("/status")
    def status() -> dict[str, Any]:
        st = sim.status()
        robot_ids = sim.active_robot_ids()
        st["robots"] = {rid: dict(st) for rid in robot_ids}
        return st

    @app.get("/sensors")
    def sensors() -> dict[str, Any]:
        return {"sensors": _offered_sensors()}

    @app.get("/sensors/{name}")
    async def sensor(name: str):
        cam = _resolve_camera(name)
        try:
            rgb, t = await anyio.to_thread.run_sync(sim.render_camera, cam)
        except KeyError as err:
            return JSONResponse({"ok": False, "error": str(err)}, status_code=404)
        except Exception as err:
            return JSONResponse({"ok": False, "error": f"{type(err).__name__}: {err}"}, status_code=503)
        return Response(content=_jpeg(rgb, quality), media_type="image/jpeg", headers={"X-Sim-Time": f"{t:.3f}"})

    @app.get("/stream")
    async def stream():
        if not sim.phys.get("third_person", True):
            return JSONResponse({"ok": False, "error": "third_person disabled"}, status_code=404)
        return _mjpeg(sim.render_chase)

    @app.get("/stream/{camera}")
    async def stream_camera(camera: str):
        cam = _resolve_camera(camera)
        if cam not in sim.model_cameras():
            return JSONResponse({"ok": False, "error": f"Unknown camera {camera!r}"}, status_code=404)
        return _mjpeg(lambda: sim.render_camera(cam))

    @app.get("/view")
    def get_view() -> dict[str, Any]:
        with sim._lock:
            return dict(sim._view_target)

    @app.post("/view")
    def set_view(body: dict | None = None) -> dict[str, Any]:
        b = {} if body is None else body
        if not isinstance(b, dict):
            raise HTTPException(400, "View payload must be a JSON object")
        try:
            view = sim.set_view(b.get("zoom"), b.get("yaw"), b.get("pitch"))
        except (TypeError, ValueError) as err:
            raise HTTPException(400, f"Invalid view parameter: {err}") from err
        return {"ok": True, "view": view}

    @app.get("/control")
    def control_describe() -> dict[str, Any]:
        return sim.control_describe()

    @app.post("/control")
    def control_command(payload: dict) -> dict[str, Any]:
        try:
            return sim.control_invoke(payload)
        except Exception as err:
            raise HTTPException(409, str(err)) from err

    @app.post("/reset")
    def reset() -> dict[str, Any]:
        return sim.control_invoke(
            {
                "instance_id": sim.epoch,
                "revision": sim._control_revision,
                "request_id": uuid.uuid4().hex,
                "command": "reset",
                "arguments": {},
            }
        )

    @app.get("/operator/geometry")
    def operator_geometry() -> dict[str, Any]:
        return sim.operator_geometry()

    @app.post("/operator/topology")
    def operator_topology(request: FastApiRequest, payload: dict) -> dict[str, Any]:
        _authorize_world_token(request)
        if set(payload) not in ({"expected_revision", "add"}, {"expected_revision", "remove"}):
            raise HTTPException(400, "Provide one topology change and expected_revision")
        return sim.transact_topology(payload)

    @app.post("/operator/traffic_light")
    def operator_traffic_light(payload: dict) -> dict[str, Any]:
        try:
            mode = sim.set_traffic_light_mode(str(payload.get("mode", "")))
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        return {"ok": True, "mode": mode, "state": sim.traffic_light.current_state}

    @app.post("/operator/junction_sign")
    def operator_junction_sign(payload: dict) -> dict[str, Any]:
        try:
            mode = sim.set_junction_sign(str(payload.get("mode", "")))
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        return {"ok": True, "mode": mode}

    @app.post("/operator/drone_aero")
    def operator_drone_aero(payload: dict) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise HTTPException(400, "Payload must be a JSON object")
        allowed = {"enabled", "ground_effect", "motor_lag_ms", "crosswind_n", "battery_sag"}
        unknown = set(payload) - allowed
        if unknown:
            raise HTTPException(400, f"Unknown drone_aero fields: {sorted(unknown)}")
        try:
            if "enabled" in payload and not isinstance(payload["enabled"], bool):
                raise ValueError("enabled must be a boolean")
            if "ground_effect" in payload and not isinstance(payload["ground_effect"], bool):
                raise ValueError("ground_effect must be a boolean")
            state = sim.set_drone_aero(
                enabled=payload.get("enabled"),
                ground_effect=payload.get("ground_effect"),
                motor_lag_ms=payload.get("motor_lag_ms"),
                crosswind_n=payload.get("crosswind_n"),
                battery_sag=payload.get("battery_sag"),
            )
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        return {"ok": True, "drone_aero": state}

    # SharedWorld per-robot alias routes (/robots/<rid>/*).
    def _ensure_robot(rid: str) -> None:
        if sim.roster_managed and not any(r.get("robot_instance_id") == rid for r in sim.roster):
            raise HTTPException(404, f"Robot {rid!r} not in active roster")

    @app.get("/robots/{rid}/health")
    def robot_health(rid: str) -> dict[str, Any]:
        _ensure_robot(rid)
        return _health_payload()

    @app.get("/robots/{rid}/status")
    def robot_status(rid: str) -> dict[str, Any]:
        _ensure_robot(rid)
        return sim.status()

    @app.get("/robots/{rid}/sensors")
    def robot_sensors(rid: str) -> dict[str, Any]:
        _ensure_robot(rid)
        return sensors()

    @app.get("/robots/{rid}/sensors/{name}")
    async def robot_sensor(rid: str, name: str):
        _ensure_robot(rid)
        return await sensor(name)

    @app.get("/robots/{rid}/stream")
    async def robot_stream(rid: str):
        _ensure_robot(rid)
        return await stream()

    @app.get("/robots/{rid}/stream/{camera}")
    async def robot_stream_camera(rid: str, camera: str):
        _ensure_robot(rid)
        return await stream_camera(camera)

    @app.get("/robots/{rid}/view")
    def robot_get_view(rid: str) -> dict[str, Any]:
        _ensure_robot(rid)
        return get_view()

    @app.post("/robots/{rid}/view")
    def robot_set_view(rid: str, body: dict | None = None) -> dict[str, Any]:
        _ensure_robot(rid)
        return set_view(body)

    @app.get("/robots/{rid}/control")
    def robot_control_get(rid: str) -> dict[str, Any]:
        _ensure_robot(rid)
        return sim.control_describe()

    @app.post("/robots/{rid}/control")
    def robot_control_post(rid: str, payload: dict) -> dict[str, Any]:
        _ensure_robot(rid)
        return control_command(payload)

    @app.post("/robots/{rid}/reset")
    def robot_reset(rid: str) -> dict[str, Any]:
        _ensure_robot(rid)
        return reset()

    @app.get("/", response_class=HTMLResponse)
    def home() -> str:
        return (
            f"<html><body style='font-family:system-ui;margin:2rem'>"
            f"<h2>NERV ROS 2 World · {sim.world_name}</h2>"
            f"<p>body {sim.body_name} · epoch {sim.epoch[:8]} · "
            f"<a href='/health'>/health</a> · <a href='/status'>/status</a> · "
            f"<a href='/sensors'>/sensors</a> · "
            f"<button onclick=\"fetch('/reset',{{method:'POST'}})\">Reset</button></p>"
            f"<img src='/stream' style='max-width:640px;border:1px solid #ccc'>"
            f"</body></html>"
        )

    return app


def _resolve_arena_from_world(world_name: str, body_name: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Locate arena XML, physics, and spawn metadata from NERV Registry or sibling nerv-assets."""
    try:
        from nerv.platform.registry import Registry

        reg = Registry()
        w = reg.world(world_name)
        target_body = body_name or next(iter(w.supports), "")
        if target_body not in w.supports:
            raise ValueError(f"World {world_name!r} does not support body {target_body!r}")
        arena = str(Path(w.assets_root) / w.supports[target_body])
        return arena, dict(w.physics or {}), dict(w.spawn or {})
    except Exception:
        # Fallback: locate nerv-assets relative to this package inside the NERV repo.
        repo_root = Path(__file__).resolve().parents[4]
        world_yaml = repo_root / "nerv-assets" / world_name / "world.yaml"
        if not world_yaml.is_file():
            raise FileNotFoundError(f"Could not locate world descriptor for {world_name!r}")
        import yaml

        raw = yaml.safe_load(world_yaml.read_text(encoding="utf-8")) or {}
        supports = raw.get("supports") or {}
        target_body = body_name or next(iter(supports), "")
        if target_body not in supports:
            raise ValueError(f"World {world_name!r} has no arena for {target_body!r}")
        assets_root = raw.get("assets_root") or "nerv-assets"
        root_path = Path(assets_root) if os.path.isabs(assets_root) else (repo_root / assets_root)
        return str(root_path / supports[target_body]), dict(raw.get("physics") or {}), dict(raw.get("spawn") or {})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="nerv-world-ros2",
        description="Unified MuJoCo <-> ROS 2 Jazzy world bridge (standalone or NERV SharedWorld).",
    )
    parser.add_argument("--arena", default="", help="Direct path to compiled MJCF scene XML.")
    parser.add_argument("--world", default="city-sandbox", help="Registered NERV world name.")
    parser.add_argument("--body", default="", help="Body variant name (default: mobile-lekiwi).")
    parser.add_argument("--configuration", default="", help="Path to NERV instance/shared-world JSON.")
    parser.add_argument("--host", default=os.environ.get("NERV_NODE_BIND_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=0, help="HTTP control plane port (0 disables HTTP unless managed).")
    parser.add_argument("--no-http", action="store_true", help="Run standalone ROS 2 bridge without HTTP server.")
    parser.add_argument("--no-ros", action="store_true", help="Disable ROS 2 node (HTTP/physics only).")
    parser.add_argument("--camera-fps", type=float, default=15.0)
    parser.add_argument("--lidar-hz", type=float, default=10.0)
    parser.add_argument("--odom-hz", type=float, default=50.0)
    parser.add_argument("--cmd-timeout-s", type=float, default=0.5)
    parser.add_argument("--realtime-factor", type=float, default=None)
    parser.add_argument("--traffic-light-mode", default="auto", choices=("auto", "red", "yellow", "green"))
    parser.add_argument("--junction-sign", default="straight", choices=("straight", "right_turn"))
    parser.add_argument(
        "--drone-aero",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable body-isolated quadrotor lumped aerodynamics (ignored for ground robots).",
    )
    parser.add_argument(
        "--drone-ground-effect",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable Cheeseman-Bennett near-helipad ground effect for quadrotors.",
    )
    parser.add_argument("--drone-motor-lag-ms", type=float, default=20.0)
    parser.add_argument("--drone-crosswind-n", type=float, default=0.0)
    parser.add_argument("--drone-battery-sag", type=float, default=1.0)
    parser.add_argument("--include-arm-occlusion", action="store_true")
    parser.add_argument("--no-cmd-vel-compat", action="store_true")
    parser.add_argument("--no-odom-compat", action="store_true")
    parser.add_argument("--topic-prefix", default="", help="Optional ROS 2 topic prefix (e.g. /robot_1).")
    parser.add_argument("--cors", default=os.environ.get("NERV_CORS_ORIGINS", "http://localhost:8100"))
    args = parser.parse_args(argv)

    cfg: dict[str, Any] = {}
    if args.configuration and os.path.isfile(args.configuration):
        cfg = json.loads(Path(args.configuration).read_text(encoding="utf-8"))

    arena = args.arena or str(cfg.get("arena", ""))
    physics: dict[str, Any] = dict(cfg.get("physics") or {})
    spawn: dict[str, Any] = dict(cfg.get("spawn") or {})
    body_name = args.body or str(cfg.get("body", ""))
    topic_prefix = args.topic_prefix or str(cfg.get("topic_prefix", ""))
    world_name = args.world or str(cfg.get("world", "")) or "city-sandbox"
    world_instance_id = str(cfg.get("world_instance_id", "")) or world_name
    roster = list(cfg["roster"]) if "roster" in cfg else None
    topology_revision = int(cfg.get("topology_revision", 1))

    if not arena:
        arena, w_phys, w_spawn = _resolve_arena_from_world(world_name, body_name or "mobile-lekiwi")
        physics = {**w_phys, **physics}
        spawn = {**w_spawn, **spawn}
    if args.realtime_factor is not None:
        physics["realtime_factor"] = float(args.realtime_factor)

    sim = MuJoCoRos2Sim(
        arena,
        world_name=world_name,
        world_instance_id=world_instance_id,
        body_name=body_name,
        physics=physics,
        spawn=spawn,
        roster=roster,
        topology_revision=topology_revision,
        cmd_timeout_s=args.cmd_timeout_s,
        traffic_light_mode=args.traffic_light_mode,
        junction_sign=args.junction_sign,
        include_arm_occlusion=args.include_arm_occlusion,
        drone_aero_enabled=args.drone_aero,
        drone_ground_effect=args.drone_ground_effect,
        drone_motor_lag_ms=args.drone_motor_lag_ms,
        drone_crosswind_n=args.drone_crosswind_n,
        drone_battery_sag=args.drone_battery_sag,
    )
    sim.start()

    ros_bridge: Ros2WorldPublisher | None = None
    if not args.no_ros:
        ros_bridge = Ros2WorldPublisher(
            sim,
            topic_prefix=topic_prefix,
            odom_hz=args.odom_hz,
            lidar_hz=args.lidar_hz,
            camera_fps=args.camera_fps,
            enable_cmd_vel_compat=not args.no_cmd_vel_compat,
            enable_odom_compat=not args.no_odom_compat,
        )
        ros_bridge.start()

    try:
        if args.port > 0 and not args.no_http:
            import uvicorn

            origins = [o.strip() for o in str(args.cors).split(",") if o.strip()]
            body_sensors = (cfg.get("body_profile") or {}).get("sensors")
            app = build_world_app(sim, origins, body_sensors=body_sensors)
            print(
                f"[nerv-world-ros2] world={world_name} body={body_name} arena={os.path.basename(arena)} "
                f"http://{args.host}:{args.port} ros={'on' if ros_bridge else 'off'}",
                flush=True,
            )
            uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
        else:
            print(
                f"[nerv-world-ros2] standalone world={world_name} body={body_name} "
                f"arena={os.path.basename(arena)} ros={'on' if ros_bridge else 'off'}",
                flush=True,
            )
            stop_sig = threading.Event()

            def _on_signal(_signum: int, _frame: Any) -> None:
                stop_sig.set()

            signal.signal(signal.SIGINT, _on_signal)
            signal.signal(signal.SIGTERM, _on_signal)
            while not stop_sig.wait(0.2):
                pass
    finally:
        if ros_bridge is not None:
            ros_bridge.stop()
        sim.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
