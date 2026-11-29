"""High-FPS single-producer operator viewport streamer and follow/free camera controller.

Mounted by ``shared_node.py`` (outside the SHA-256 locked Unitree G1 core files) to provide:
1. Single-producer MJPEG frame fan-out so multiple browser clients never multiply render load.
2. Responsive third-person operator camera supporting Auto-Follow (track focused robot position
   while allowing free orbit/zoom) and Free-Inspect (pan anywhere, orbit, zoom, snap back).
3. Zero-lag dragging (``instant: true``) plus frame-rate-independent time-based easing for
   presets and camera resets.
4. Lightweight PiP camera streaming that skips unused ``calibration()`` / ``own_camera_geometry``
   computations, downscales thumbnails, throttles to low FPS, and yields during active drag.
"""
from __future__ import annotations

import asyncio
import io
import math
import threading
import time
from typing import Any, Callable

import mujoco
import numpy as np
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse

from .rendering import active_gl_backend

DEFAULT_PRIMARY_FPS = 28.0
DEFAULT_PIP_FPS = 3.0
DEFAULT_JPEG_QUALITY = 72
DEFAULT_PIP_JPEG_QUALITY = 62
IDLE_STOP_S = 1.5
EASE_TAU_S = 0.12
DRAG_WATCHDOG_S = 2.0


def _encode_jpeg(rgb: np.ndarray, quality: int, width: int | None = None, height: int | None = None) -> bytes:
    from PIL import Image

    img = Image.fromarray(rgb)
    if width and height and (img.width != width or img.height != height):
        img = img.resize((int(width), int(height)), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=int(quality), subsampling=2)
    return buf.getvalue()


class OperatorCameraController:
    """Thread-safe Follow/Free orbit camera for one robot in a SharedWorld."""

    def __init__(self, owner: Any, robot_id: str) -> None:
        self._owner = owner
        self._robot_id = robot_id
        self._lock = threading.Lock()
        self._initialized = False

        # Target camera state
        self._follow = True
        self._heading_lock = False
        self._yaw_target = 0.0
        self._pitch_target = -28.0
        self._zoom_target = 1.0
        self._free_lookat = np.zeros(3, dtype=np.float64)

        # Current rendered camera state (time-eased)
        self._yaw_now = 0.0
        self._pitch_now = -28.0
        self._zoom_now = 1.0
        self._lookat_now = np.zeros(3, dtype=np.float64)
        self._last_step_t = time.perf_counter()

        # Drag priority watchdog (pauses PiP streams while user drags main viewport)
        self._dragging_until = 0.0

        # MuJoCo camera object (owned by RenderService thread)
        self._cam = mujoco.MjvCamera()
        self._cam.type = mujoco.mjtCamera.mjCAMERA_FREE

    def _with_view(self, fn: Callable[[Any], Any]) -> Any:
        owner = self._owner
        with owner._access:
            if owner._changing:
                raise RuntimeError("World topology is changing")
            owner._readers += 1
        try:
            return fn(owner.view(self._robot_id))
        finally:
            with owner._access:
                owner._readers -= 1
                owner._access.notify_all()

    def _read_robot_anchor(self, view: Any) -> tuple[np.ndarray, float, float, float]:
        with view._lock:
            body = view.chase_body if view.chase_body >= 0 else 0
            pos = np.array(view.data.xpos[body], dtype=np.float64)
            _xyz, _quat, yaw_rad = view._base_pose()
            back_m = float(view.spawn_extra.get("chase_back_m") or view.phys["chase_back_m"])
            up_m = float(view.spawn_extra.get("chase_up_m") or view.phys["chase_up_m"])
        return pos, float(math.degrees(yaw_rad)), back_m, up_m

    def _ensure_init_locked(self, pos: np.ndarray, robot_yaw_deg: float, back_m: float, up_m: float) -> None:
        if self._initialized:
            return
        default_pitch = -math.degrees(math.atan2(up_m, back_m))
        self._yaw_target = robot_yaw_deg % 360.0
        self._yaw_now = self._yaw_target
        self._pitch_target = max(-85.0, min(20.0, default_pitch))
        self._pitch_now = self._pitch_target
        self._zoom_target = 1.0
        self._zoom_now = 1.0
        self._lookat_now = pos.copy()
        self._free_lookat = pos.copy()
        self._last_step_t = time.perf_counter()
        self._initialized = True

    def set_dragging(self, dragging: bool) -> dict[str, Any]:
        with self._lock:
            self._dragging_until = time.monotonic() + DRAG_WATCHDOG_S if dragging else 0.0
            active = self._dragging_until > time.monotonic()
        return {"ok": True, "dragging": active}

    def is_dragging(self) -> bool:
        with self._lock:
            return time.monotonic() < self._dragging_until

    def snapshot(self, *, measured_fps: float = 0.0, render_ms: float = 0.0) -> dict[str, Any]:
        with self._lock:
            return {
                "follow": self._follow,
                "heading_lock": self._heading_lock,
                "yaw": round(self._yaw_target, 2),
                "pitch": round(self._pitch_target, 2),
                "zoom": round(self._zoom_target, 3),
                "lookat": [round(float(v), 3) for v in self._lookat_now],
                "dragging": time.monotonic() < self._dragging_until,
                "backend": active_gl_backend(),
                "measured_fps": round(measured_fps, 1),
                "render_ms": round(render_ms, 1),
            }

    def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        pos, robot_yaw_deg, back_m, up_m = self._with_view(self._read_robot_anchor)
        default_pitch = -math.degrees(math.atan2(up_m, back_m))
        instant = bool(payload.get("instant", False))

        with self._lock:
            self._ensure_init_locked(pos, robot_yaw_deg, back_m, up_m)

            if payload.get("reset"):
                self._follow = True
                self._heading_lock = False
                self._yaw_target = robot_yaw_deg % 360.0
                self._pitch_target = max(-85.0, min(20.0, default_pitch))
                self._zoom_target = 1.0
                self._free_lookat = pos.copy()
            elif payload.get("preset"):
                preset = str(payload["preset"]).lower()
                if preset == "behind":
                    self._follow = True
                    self._yaw_target = robot_yaw_deg % 360.0
                    self._pitch_target = max(-85.0, min(20.0, default_pitch))
                    self._zoom_target = 1.0
                elif preset == "top":
                    self._follow = True
                    self._yaw_target = robot_yaw_deg % 360.0
                    self._pitch_target = -78.0
                    self._zoom_target = 1.4
                elif preset == "side":
                    self._follow = True
                    self._yaw_target = (robot_yaw_deg + 90.0) % 360.0
                    self._pitch_target = -20.0
                    self._zoom_target = 1.15
                elif preset == "front":
                    self._follow = True
                    self._yaw_target = (robot_yaw_deg + 180.0) % 360.0
                    self._pitch_target = -18.0
                    self._zoom_target = 1.05
            else:
                if "follow" in payload:
                    want_follow = bool(payload["follow"])
                    if not want_follow and self._follow:
                        self._free_lookat = self._lookat_now.copy()
                    self._follow = want_follow
                if "heading_lock" in payload:
                    self._heading_lock = bool(payload["heading_lock"])

                if "delta_yaw" in payload and payload["delta_yaw"] is not None:
                    self._yaw_target = (self._yaw_target + float(payload["delta_yaw"])) % 360.0
                elif "yaw" in payload and payload["yaw"] is not None:
                    self._yaw_target = float(payload["yaw"]) % 360.0

                if "delta_pitch" in payload and payload["delta_pitch"] is not None:
                    self._pitch_target = max(-85.0, min(20.0, self._pitch_target + float(payload["delta_pitch"])))
                elif "pitch" in payload and payload["pitch"] is not None:
                    self._pitch_target = max(-85.0, min(20.0, float(payload["pitch"])))

                if "zoom_factor" in payload and payload["zoom_factor"] is not None:
                    factor = max(0.2, min(5.0, float(payload["zoom_factor"])))
                    self._zoom_target = max(0.35, min(4.5, self._zoom_target * factor))
                elif "zoom" in payload and payload["zoom"] is not None:
                    self._zoom_target = max(0.35, min(4.5, float(payload["zoom"])))

                pan_right = float(payload.get("pan_right_m") or 0.0)
                pan_forward = float(payload.get("pan_forward_m") or 0.0)
                if abs(pan_right) > 1e-6 or abs(pan_forward) > 1e-6:
                    if self._follow:
                        self._follow = False
                        self._free_lookat = self._lookat_now.copy()
                    az = math.radians(self._yaw_now)
                    fwd = np.array([math.cos(az), math.sin(az), 0.0], dtype=np.float64)
                    right = np.array([math.sin(az), -math.cos(az), 0.0], dtype=np.float64)
                    scale = max(0.5, self._zoom_now)
                    self._free_lookat = self._free_lookat + (right * pan_right + fwd * pan_forward) * scale

            if instant:
                self._yaw_now = self._yaw_target
                self._pitch_now = self._pitch_target
                self._zoom_now = self._zoom_target
                if not self._follow:
                    self._lookat_now = self._free_lookat.copy()

            return {
                "follow": self._follow,
                "heading_lock": self._heading_lock,
                "yaw": round(self._yaw_target, 2),
                "pitch": round(self._pitch_target, 2),
                "zoom": round(self._zoom_target, 3),
                "lookat": [round(float(v), 3) for v in (pos if self._follow else self._free_lookat)],
            }

    def render_frame(self, *, quality: int = DEFAULT_JPEG_QUALITY) -> bytes:
        def _capture(view: Any) -> bytes:
            cam = self._cam
            opt = view._chase_opt
            back_m = float(view.spawn_extra.get("chase_back_m") or view.phys["chase_back_m"])
            up_m = float(view.spawn_extra.get("chase_up_m") or view.phys["chase_up_m"])
            base_dist = math.hypot(back_m, up_m)

            def job(renderer: mujoco.Renderer) -> np.ndarray:
                with view._lock:
                    body = view.chase_body if view.chase_body >= 0 else 0
                    robot_pos = np.array(view.data.xpos[body], dtype=np.float64)
                    _xyz, _q, robot_yaw = view._base_pose()
                    robot_yaw_deg = math.degrees(robot_yaw)

                    now_t = time.perf_counter()
                    with self._lock:
                        self._ensure_init_locked(robot_pos, robot_yaw_deg, back_m, up_m)
                        dt = max(0.001, min(0.5, now_t - self._last_step_t))
                        self._last_step_t = now_t
                        alpha = 1.0 - math.exp(-dt / EASE_TAU_S)

                        target_lookat = robot_pos if self._follow else self._free_lookat
                        self._lookat_now = self._lookat_now + alpha * (target_lookat - self._lookat_now)

                        want_yaw = (robot_yaw_deg % 360.0) if (self._follow and self._heading_lock) else self._yaw_target
                        dyaw = (want_yaw - self._yaw_now + 180.0) % 360.0 - 180.0
                        self._yaw_now = (self._yaw_now + alpha * dyaw) % 360.0
                        self._pitch_now = self._pitch_now + alpha * (self._pitch_target - self._pitch_now)
                        self._zoom_now = self._zoom_now + alpha * (self._zoom_target - self._zoom_now)

                        lookat = self._lookat_now.copy()
                        az_deg = self._yaw_now
                        el_deg = self._pitch_now
                        zoom = self._zoom_now
                        follow_active = self._follow

                    cam.lookat[:] = lookat
                    cam.azimuth = az_deg
                    cam.elevation = max(-85.0, min(20.0, el_deg))
                    want_dist = base_dist * zoom
                    if follow_active and view.spawned:
                        el, az = math.radians(cam.elevation), math.radians(cam.azimuth)
                        back = np.array(
                            [-math.cos(el) * math.cos(az), -math.cos(el) * math.sin(az), math.sin(-el)],
                            dtype=np.float64,
                        )
                        hit = view._ray(lookat, back)
                        if hit > 0:
                            cam.distance = max(
                                float(view.phys["chase_min_m"]),
                                min(want_dist, hit - float(view.phys["chase_clear_m"])),
                            )
                        else:
                            cam.distance = want_dist
                    else:
                        cam.distance = max(float(view.phys["chase_min_m"]), want_dist)
                    renderer.update_scene(view.data, camera=cam, scene_option=opt)
                return renderer.render().copy()

            rgb = view.render.run(job)
            return _encode_jpeg(rgb, quality)

        return self._with_view(_capture)


class SharedFrameBroadcaster:
    """Single-producer frame loop fanned out to any number of MJPEG subscribers."""

    def __init__(
        self,
        render_fn: Callable[[], bytes],
        *,
        target_fps: float,
        pause_check: Callable[[], bool] | None = None,
        name: str = "nerv-viewport-stream",
    ) -> None:
        self._render_fn = render_fn
        self._target_fps = max(0.5, float(target_fps))
        self._pause_check = pause_check
        self._name = name
        self._cond = threading.Condition()
        self._subscribers = 0
        self._frame: bytes | None = None
        self._seq = 0
        self._running = False
        self._thread: threading.Thread | None = None
        self.measured_fps = 0.0
        self.render_ms = 0.0

    def _ensure_producer_locked(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name=self._name, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        idle_since: float | None = None
        last_frame_t = time.perf_counter()
        period = 1.0 / self._target_fps
        while True:
            with self._cond:
                if self._subscribers <= 0:
                    if idle_since is None:
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since >= IDLE_STOP_S:
                        self._running = False
                        self._thread = None
                        return
                else:
                    idle_since = None

            if idle_since is not None:
                time.sleep(0.1)
                continue

            if self._pause_check and self._pause_check():
                time.sleep(0.06)
                continue

            started = time.perf_counter()
            try:
                jpeg = self._render_fn()
                done = time.perf_counter()
                dt = max(1e-4, done - last_frame_t)
                last_frame_t = done
                self.render_ms = (done - started) * 1000.0
                inst_fps = 1.0 / dt
                self.measured_fps = inst_fps if self.measured_fps <= 0 else 0.8 * self.measured_fps + 0.2 * inst_fps
                with self._cond:
                    self._frame = jpeg
                    self._seq += 1
                    self._cond.notify_all()
            except Exception:
                time.sleep(0.15)
                continue

            elapsed = time.perf_counter() - started
            # Always yield >= 5ms so physics and ZMQ control bus stay responsive even on slow CPU EGL.
            sleep_s = max(0.005, period - elapsed)
            time.sleep(sleep_s)

    def _wait_next(self, last_seq: int, timeout: float = 1.0) -> tuple[int, bytes | None]:
        with self._cond:
            if self._seq == last_seq:
                self._cond.wait(timeout=timeout)
            return self._seq, self._frame

    async def stream_generator(self):
        with self._cond:
            self._subscribers += 1
            self._ensure_producer_locked()
            last_seq = 0
        try:
            while True:
                seq, frame = await asyncio.to_thread(self._wait_next, last_seq, 1.0)
                if frame is not None and seq != last_seq:
                    last_seq = seq
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"
                else:
                    await asyncio.sleep(0.02)
        finally:
            with self._cond:
                self._subscribers = max(0, self._subscribers - 1)


def _fast_camera_render(owner: Any, robot_id: str, camera: str, *, quality: int, width: int | None, height: int | None) -> bytes:
    """Render a robot camera for operator viewing without running agent geometry/calibration metadata."""
    with owner._access:
        if owner._changing:
            raise RuntimeError("World topology is changing")
        owner._readers += 1
    try:
        view = owner.view(robot_id)
        cam = view._camera_for(camera)

        def job(renderer: mujoco.Renderer) -> np.ndarray:
            with view._lock:
                renderer.update_scene(view.data, camera=cam)
            return renderer.render().copy()

        rgb = view.render.run(job)
        return _encode_jpeg(rgb, quality, width=width, height=height)
    finally:
        with owner._access:
            owner._readers -= 1
            owner._access.notify_all()


def attach_operator_viewport(app: FastAPI, owner: Any, robot_id: str) -> OperatorCameraController:
    """Attach high-FPS operator third-person & lightweight PiP stream routes onto a robot sub-app."""
    controller = OperatorCameraController(owner, robot_id)
    chase_fps = max(12.0, min(30.0, float(owner.physics.get("stream_fps", DEFAULT_PRIMARY_FPS))))
    chase_quality = int(owner.physics.get("jpeg_quality", DEFAULT_JPEG_QUALITY))

    chase_broadcaster = SharedFrameBroadcaster(
        lambda: controller.render_frame(quality=chase_quality),
        target_fps=chase_fps,
        name=f"nerv-op-chase-{robot_id[:8]}",
    )

    cam_broadcasters: dict[tuple[str, bool], SharedFrameBroadcaster] = {}
    cam_lock = threading.Lock()

    def _get_camera_broadcaster(camera: str, pip: bool) -> SharedFrameBroadcaster:
        key = (camera, pip)
        with cam_lock:
            existing = cam_broadcasters.get(key)
            if existing is not None:
                return existing
            if pip:
                bc = SharedFrameBroadcaster(
                    lambda c=camera: _fast_camera_render(
                        owner, robot_id, c, quality=DEFAULT_PIP_JPEG_QUALITY, width=320, height=240
                    ),
                    target_fps=DEFAULT_PIP_FPS,
                    pause_check=controller.is_dragging,
                    name=f"nerv-op-pip-{robot_id[:8]}-{camera[:12]}",
                )
            else:
                bc = SharedFrameBroadcaster(
                    lambda c=camera: _fast_camera_render(
                        owner, robot_id, c, quality=chase_quality, width=None, height=None
                    ),
                    target_fps=min(24.0, chase_fps),
                    name=f"nerv-op-cam-{robot_id[:8]}-{camera[:12]}",
                )
            cam_broadcasters[key] = bc
            return bc

    @app.get("/operator/stream")
    async def operator_stream():
        return StreamingResponse(
            chase_broadcaster.stream_generator(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/operator/view")
    def get_operator_view() -> dict[str, Any]:
        return controller.snapshot(
            measured_fps=chase_broadcaster.measured_fps,
            render_ms=chase_broadcaster.render_ms,
        )

    @app.post("/operator/view")
    def post_operator_view(payload: dict | None = None) -> dict[str, Any]:
        return {"ok": True, "view": controller.update(payload or {})}

    @app.post("/operator/interaction")
    def post_operator_interaction(payload: dict | None = None) -> dict[str, Any]:
        body = payload or {}
        return controller.set_dragging(bool(body.get("dragging", False)))

    @app.get("/operator/camera/{camera}")
    async def operator_camera(camera: str, pip: int = 0):
        try:
            with owner._access:
                if owner._changing:
                    return JSONResponse({"ok": False, "error": "World topology is changing"}, status_code=503)
                owner.view(robot_id)._camera_for(camera)
        except KeyError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        bc = _get_camera_broadcaster(camera, pip=bool(pip))
        return StreamingResponse(
            bc.stream_generator(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store"},
        )

    return controller
