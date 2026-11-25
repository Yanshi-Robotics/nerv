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
from typing import Any, Callable
import uuid

import numpy as np
from PIL import Image

try:
    from fastapi import Request as FastApiRequest
except ImportError:  # pragma: no cover - optional when running physics without HTTP
    FastApiRequest = Any  # type: ignore[misc,assignment]

from .kinematics import (
    OmniKinematics,
    WheelOdometry,
    mj_quat_wxyz_to_ros_xyzw,
    yaw_to_quat_xyzw,
)
from .lidar import LidarScan, LidarSimulator
from .traffic_light import RoadSignController, TrafficLightController

SOFTWARE_DEVICE_EXTENSION = "EGL_MESA_device_software"
_log = logging.getLogger(__name__)
WHEEL_JOINTS = ("base_left_wheel", "base_back_wheel", "base_right_wheel")
WHEEL_ACTUATORS = ("base_left_wheel_vel", "base_back_wheel_vel", "base_right_wheel_vel")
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
    cx = float(width) * 0.5
    cy = float(height) * 0.5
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
        self._state_listeners: list[Callable[[str, str], None]] = []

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

        self.velocity_actuator_ids = self._detect_velocity_actuators()
        self.position_actuator_ids = self._detect_position_actuators()

        # IMU sensor addresses if declared in MJCF.
        self._imu_accel_adr = self._sensor_slice("imu_accel")
        self._imu_gyro_adr = self._sensor_slice("imu_gyro")

        # Resolve default spawn pose (roster[0] -> explicit spawn -> scene metadata -> model qpos0).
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
        self._cmd_wall_mono = 0.0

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

        for candidate in ("lekiwi_base", "lekiwi_full"):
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
        if spawn:
            if "pos" in spawn:
                pos = spawn["pos"]
                return (float(pos[0]), float(pos[1]), float(pos[2]), float(spawn.get("yaw_rad", spawn.get("yaw", 0.0))))
            if "x" in spawn and "y" in spawn:
                return (float(spawn["x"]), float(spawn["y"]), float(spawn.get("z", 0.0)), float(spawn.get("yaw", spawn.get("yaw_rad", 0.0))))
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
            self.data.ctrl[:] = 0.0
            for aid, qadr in self.position_actuator_ids.items():
                self.data.ctrl[aid] = float(self.data.qpos[qadr])
            for aid in self.velocity_actuator_ids:
                self.data.ctrl[aid] = 0.0
            mujoco.mj_forward(self.model, self.data)

            with self._cmd_lock:
                self._cmd_twist = (0.0, 0.0, 0.0)
                self._cmd_wall_mono = 0.0

            if self.has_wheels:
                wheel_q = [float(self.data.qpos[a]) for a in self.wheel_qadr]
                self.odometry.reset(wheel_q)
            else:
                self.odometry.reset(None)

            self.traffic_light.reset(float(self.data.time))
            self.traffic_light.apply(self.model, float(self.data.time), force=True)
            self.road_sign.apply(self.model, force=True)
            self._last_advance_wall = time.perf_counter()

    def set_cmd_vel(self, vx: float, vy: float, wz: float, *, wall_mono: float | None = None) -> None:
        if not all(math.isfinite(float(v)) for v in (vx, vy, wz)):
            return
        now = time.monotonic() if wall_mono is None else float(wall_mono)
        with self._cmd_lock:
            self._cmd_twist = (float(vx), float(vy), float(wz))
            self._cmd_wall_mono = now

    def active_cmd_vel(self, *, now_mono: float | None = None) -> tuple[float, float, float]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._cmd_lock:
            if self._cmd_wall_mono <= 0.0 or (now - self._cmd_wall_mono) > self.cmd_timeout_s:
                return (0.0, 0.0, 0.0)
            return self._cmd_twist

    def step_once(self, *, now_mono: float | None = None) -> float:
        """Advance physics by one timestep, updating wheel actuators, odometry, and traffic light."""
        import mujoco

        vx, vy, wz = self.active_cmd_vel(now_mono=now_mono)
        wheel_targets = self.kinematics.inverse(vx, vy, wz) if self.has_wheels else None
        with self._lock:
            if wheel_targets is not None:
                for idx, aid in enumerate(self.wheel_act_ids):
                    if aid >= 0:
                        self.data.ctrl[aid] = float(wheel_targets[idx])
            mujoco.mj_step(self.model, self.data)
            if self.has_wheels:
                wq = [float(self.data.qpos[a]) for a in self.wheel_qadr]
                wqd = [float(self.data.qvel[a]) for a in self.wheel_dadr]
                self.odometry.update(wq, wqd)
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

            return {
                "sim_time": sim_t,
                "odom": odom,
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

    def add_state_listener(self, listener: Callable[[str, str], None]) -> None:
        with self._lock:
            self._state_listeners.append(listener)

    def remove_state_listener(self, listener: Callable[[str, str], None]) -> None:
        with self._lock:
            self._state_listeners = [fn for fn in self._state_listeners if fn is not listener]

    def _notify_state_listeners(self, key: str, value: str) -> None:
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
                    "yaw_rad": round(odom.yaw, 4),
                    "vx": round(odom.vx, 4),
                    "vy": round(odom.vy, 4),
                    "wz": round(odom.wz, 4),
                },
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
            state = {
                **self.configuration_receipt(),
                "traffic_light": {
                    "mode": self.traffic_light.mode,
                    "state": self.traffic_light.current_state,
                },
                "junction_sign": self.road_sign.mode,
            }
            revision = self._control_revision
        return {
            "domain": "world_control",
            "mode": "sim",
            "instance_id": self.epoch,
            "revision": revision,
            "commands": [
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
                                "description": "Junction sign mode.",
                            }
                        },
                        "required": ["mode"],
                        "additionalProperties": False,
                    },
                    "effect": "update_scene",
                },
            ],
            "state": state,
        }

    def control_invoke(self, request: dict[str, Any]) -> dict[str, Any]:
        notify: tuple[str, str] | None = None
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
                notify = ("traffic_light_mode", mode)
                message = f"Traffic light set to {mode} ({self.traffic_light.current_state})"
            elif command == "set_junction_sign":
                if set(arguments) != {"mode"}:
                    raise ValueError("set_junction_sign requires exactly mode")
                mode = self.set_junction_sign(str(arguments["mode"]), _notify=False)
                notify = ("junction_sign", mode)
                message = f"Junction sign set to {mode}"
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
        if notify is not None:
            self._notify_state_listeners(notify[0], notify[1])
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
        odom_hz: float = 50.0,
        lidar_hz: float = 10.0,
        camera_fps: float = 15.0,
        enable_cmd_vel_compat: bool = True,
        enable_odom_compat: bool = True,
    ) -> None:
        self.sim = sim
        self.node_name = node_name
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
        from sensor_msgs.msg import CameraInfo, Image as RosImage, Imu, JointState, LaserScan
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
            odom_pub = node.create_publisher(Odometry, "/base_controller/odom", reliable_qos)
            odom_compat_pub = (
                node.create_publisher(Odometry, "/odom", reliable_qos) if self.enable_odom_compat else None
            )
            tf_pub = node.create_publisher(TFMessage, "/tf", reliable_qos)
            joint_pub = node.create_publisher(JointState, "/joint_states", reliable_qos)
            imu_pub = node.create_publisher(Imu, "/imu/data", reliable_qos)
            scan_pub = node.create_publisher(LaserScan, "/scan", reliable_qos)

            cam_pubs: list[tuple[str, str, Any, Any, dict[str, Any]]] = []
            avail_cams = set(self.sim.model_cameras())
            if "front_camera" in avail_cams:
                cam_pubs.append(
                    (
                        "front_camera",
                        "front_camera_optical_frame",
                        node.create_publisher(RosImage, "/front_camera/image_raw", cam_qos),
                        node.create_publisher(CameraInfo, "/front_camera/camera_info", cam_qos),
                        self.sim.camera_info("front_camera", "front_camera_optical_frame"),
                    )
                )
            if "wrist_camera" in avail_cams:
                cam_pubs.append(
                    (
                        "wrist_camera",
                        "wrist_camera_optical_frame",
                        node.create_publisher(RosImage, "/wrist_camera/image_raw", cam_qos),
                        node.create_publisher(CameraInfo, "/wrist_camera/camera_info", cam_qos),
                        self.sim.camera_info("wrist_camera", "wrist_camera_optical_frame"),
                    )
                )

            # Subscribers.
            def _on_twist_stamped(msg: Any) -> None:
                self.sim.set_cmd_vel(msg.twist.linear.x, msg.twist.linear.y, msg.twist.angular.z)

            def _on_twist(msg: Any) -> None:
                self.sim.set_cmd_vel(msg.linear.x, msg.linear.y, msg.angular.z)

            node.create_subscription(TwistStamped, "/base_controller/cmd_vel", _on_twist_stamped, reliable_qos)
            if self.enable_cmd_vel_compat:
                node.create_subscription(Twist, "/cmd_vel", _on_twist, reliable_qos)

            # Dynamic parameters for traffic light & junction sign control (atomic validation + sync).
            node.declare_parameter("traffic_light_mode", self.sim.traffic_light.mode)
            node.declare_parameter("junction_sign", self.sim.road_sign.mode)

            def _on_params(params: list[Any]) -> SetParametersResult:
                if getattr(self._param_sync_guard, "active", False):
                    return SetParametersResult(successful=True)
                validated: list[tuple[str, str]] = []
                for p in params:
                    try:
                        if p.name == "traffic_light_mode":
                            validated.append((p.name, self.sim.traffic_light.validate_mode(str(p.value))))
                        elif p.name == "junction_sign":
                            validated.append((p.name, self.sim.road_sign.validate_mode(str(p.value))))
                    except ValueError as err:
                        return SetParametersResult(successful=False, reason=str(err))
                for pname, pval in validated:
                    if pname == "traffic_light_mode":
                        self.sim.set_traffic_light_mode(pval, _notify=False)
                    elif pname == "junction_sign":
                        self.sim.set_junction_sign(pval, _notify=False)
                return SetParametersResult(successful=True)

            node.add_on_set_parameters_callback(_on_params)

            def _sync_param_from_sim(key: str, value: str) -> None:
                if self._stop_event.is_set() or self._node is None or not ctx.ok():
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
                    qx, qy, qz, qw = yaw_to_quat_xyzw(odom_s.yaw)

                    odom_msg = Odometry()
                    odom_msg.header.stamp.sec = sec
                    odom_msg.header.stamp.nanosec = nsec
                    odom_msg.header.frame_id = "odom"
                    odom_msg.child_frame_id = "base_footprint"
                    odom_msg.pose.pose.position.x = odom_s.x
                    odom_msg.pose.pose.position.y = odom_s.y
                    odom_msg.pose.pose.position.z = 0.0
                    odom_msg.pose.pose.orientation.x = qx
                    odom_msg.pose.pose.orientation.y = qy
                    odom_msg.pose.pose.orientation.z = qz
                    odom_msg.pose.pose.orientation.w = qw
                    odom_msg.twist.twist.linear.x = odom_s.vx
                    odom_msg.twist.twist.linear.y = odom_s.vy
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
                    tr.transform.translation.z = 0.0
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
                except Exception as err:
                    if self._stop_event.is_set():
                        break
                    _log.warning("ROS 2 state publish tick failed: %s: %s", type(err).__name__, err)
                self._stop_event.wait(max(0.0, period - (time.perf_counter() - t0)))

        def _lidar_pub_worker() -> None:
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
                for cam_name, frame_id, img_pub, info_pub, info_dict in cam_pubs:
                    if self._stop_event.is_set():
                        break
                    try:
                        rgb, sim_t = self.sim.render_camera(cam_name)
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
            elif sname.startswith(("lidar:", "imu:")):
                _add(sname)
        if "front_camera" in cam_set and "front_camera" not in aliased_cams:
            _add("camera:front")
            aliased_cams.add("front_camera")
        if "wrist_camera" in cam_set and "wrist_camera" not in aliased_cams:
            _add("camera:wrist")
            aliased_cams.add("wrist_camera")
        _add("lidar:scan")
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
    parser.add_argument("--include-arm-occlusion", action="store_true")
    parser.add_argument("--no-cmd-vel-compat", action="store_true")
    parser.add_argument("--no-odom-compat", action="store_true")
    parser.add_argument("--cors", default=os.environ.get("NERV_CORS_ORIGINS", "http://localhost:8100"))
    args = parser.parse_args(argv)

    cfg: dict[str, Any] = {}
    if args.configuration and os.path.isfile(args.configuration):
        cfg = json.loads(Path(args.configuration).read_text(encoding="utf-8"))

    arena = args.arena or str(cfg.get("arena", ""))
    physics: dict[str, Any] = dict(cfg.get("physics") or {})
    spawn: dict[str, Any] = dict(cfg.get("spawn") or {})
    body_name = args.body or str(cfg.get("body", ""))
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
    )
    sim.start()

    ros_bridge: Ros2WorldPublisher | None = None
    if not args.no_ros:
        ros_bridge = Ros2WorldPublisher(
            sim,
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
