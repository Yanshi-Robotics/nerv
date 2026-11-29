"""High-FPS HD single-producer operator viewport streamer and follow/free camera controller.

Mounted by ``shared_node.py`` (outside the SHA-256 locked Unitree G1 core files) to provide:
1. Dedicated HD ``OperatorRenderService`` (1280x720 16:9 MSAA on GPU EGL, 800x450 on CPU
   software EGL) running on its own EGL thread completely isolated from 640x480 robot sensors.
2. Single-producer MJPEG frame fan-out at up to 30 FPS with 4:4:4 JPEG (quality 90 on GPU).
3. Responsive third-person operator camera supporting Auto-Follow (track focused robot position
   while allowing free orbit/zoom) and Free-Inspect (pan anywhere, orbit, zoom, snap back).
4. Zero-lag dragging (``instant: true``) plus frame-rate-independent time-based easing for
   presets and camera resets.
5. Lightweight PiP camera streaming that skips unused ``calibration()`` / ``own_camera_geometry``
   computations, downscales thumbnails, throttles to low FPS, and yields during active drag.
"""
from __future__ import annotations

import asyncio
import io
import math
import os
import queue
import threading
import time
from typing import Any, Callable

import mujoco
import numpy as np
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse

from .. import rendering_prefs
from .rendering import active_gl_backend, configure_software_egl

DEFAULT_GPU_FPS = 30.0
DEFAULT_CPU_FPS = 15.0
DEFAULT_PIP_FPS = 3.0
DEFAULT_HD_WIDTH = 1280
DEFAULT_HD_HEIGHT = 720
DEFAULT_CPU_WIDTH = 800
DEFAULT_CPU_HEIGHT = 450
DEFAULT_GPU_JPEG_QUALITY = 90
DEFAULT_CPU_JPEG_QUALITY = 82
DEFAULT_PIP_JPEG_QUALITY = 64
IDLE_STOP_S = 1.5
EASE_TAU_S = 0.12
DRAG_WATCHDOG_S = 2.0


def operator_render_profile(
    backend: str | None = None,
    quality: str | None = None,
) -> tuple[int, int, float, int, int]:
    """Return (width, height, target_fps, jpeg_quality, subsampling) for the active GL backend & quality."""
    mode = backend or active_gl_backend()
    if quality is None:
        if mode == "software_egl":
            return (DEFAULT_CPU_WIDTH, DEFAULT_CPU_HEIGHT, DEFAULT_CPU_FPS, DEFAULT_CPU_JPEG_QUALITY, 2)
        return (DEFAULT_HD_WIDTH, DEFAULT_HD_HEIGHT, DEFAULT_GPU_FPS, DEFAULT_GPU_JPEG_QUALITY, 0)
    _rid, w, h, fps, jpeg_q, sub = rendering_prefs.resolve_render_profile(quality, backend=mode)
    return (w, h, fps, jpeg_q, sub)


def _encode_jpeg(
    rgb: np.ndarray,
    quality: int,
    *,
    subsampling: int = 2,
    width: int | None = None,
    height: int | None = None,
) -> bytes:
    from PIL import Image

    img = Image.fromarray(rgb)
    if width and height and (img.width != width or img.height != height):
        img = img.resize((int(width), int(height)), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=int(quality), subsampling=int(subsampling))
    return buf.getvalue()


class OperatorRenderService:
    """Dedicated EGL thread rendering high-resolution operator views without contending with robot sensors."""

    def __init__(self, timeout_s: float = 10.0) -> None:
        self._timeout = float(timeout_s)
        self._q: queue.Queue = queue.Queue()
        self._renderer: mujoco.Renderer | None = None
        self._bound_model_id: int | None = None
        self._width = 0
        self._height = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="nerv-op-hd-render", daemon=True)
        self._thread.start()

    @property
    def dimensions(self) -> tuple[int, int]:
        return self._width, self._height

    def _close_renderer(self) -> None:
        if self._renderer is not None:
            try:
                self._renderer.close()
            except Exception:
                pass
            self._renderer = None
            self._bound_model_id = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                model, want_w, want_h, fn, done, slot = self._q.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                mid = id(model)
                off_w = int(getattr(model.vis.global_, "offwidth", 640)) or 640
                off_h = int(getattr(model.vis.global_, "offheight", 480)) or 480
                w = int(want_w)
                h = int(want_h)
                # Dynamically lift offscreen framebuffer ceiling so 1080p / 2K works on every scene
                # without modifying world XMLs or disturbing the existing 640x480 robot sensor context.
                if w > off_w:
                    model.vis.global_.offwidth = w
                if h > off_h:
                    model.vis.global_.offheight = h
                if self._renderer is None or self._bound_model_id != mid or self._width != w or self._height != h:
                    self._close_renderer()
                    configure_software_egl()
                    self._renderer = mujoco.Renderer(model, h, w)
                    self._bound_model_id = mid
                    self._width = w
                    self._height = h
                slot["result"] = fn(self._renderer)
            except Exception as exc:
                slot["error"] = exc
            done.set()
        self._close_renderer()

    def run(self, model: mujoco.MjModel, want_w: int, want_h: int, fn: Callable[[mujoco.Renderer], Any]) -> Any:
        done, slot = threading.Event(), {}
        self._q.put((model, want_w, want_h, fn, done, slot))
        if not done.wait(self._timeout):
            raise TimeoutError(f"operator render did not finish within {self._timeout:g}s")
        if "error" in slot:
            raise slot["error"]
        return slot["result"]

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)


class OperatorCameraController:
    """Thread-safe Follow/Free orbit camera for one robot in a SharedWorld."""

    def __init__(self, owner: Any, robot_id: str, render_service: OperatorRenderService | None = None) -> None:
        self._owner = owner
        self._robot_id = robot_id
        self._render_service = render_service
        self._lock = threading.Lock()
        self._initialized = False

        # Target camera state
        self._follow = True
        self._wall_avoid = True
        self._heading_lock = False
        self._yaw_target = 0.0
        self._pitch_target = -28.0
        self._zoom_target = 1.0
        self._free_lookat = np.zeros(3, dtype=np.float64)
        self._anchor_origin = np.zeros(3, dtype=np.float64)

        # Current rendered camera state (time-eased)
        self._yaw_now = 0.0
        self._pitch_now = -28.0
        self._zoom_now = 1.0
        self._rendered_dist = 0.0
        self._lookat_now = np.zeros(3, dtype=np.float64)
        self._last_step_t = time.perf_counter()

        # Drag priority watchdog (pauses PiP streams while user drags main viewport)
        self._dragging_until = 0.0

        # Active operator viewport quality preset ("auto", "450p", "720p", "1080p", "2k")
        env_q = os.environ.get("NERV_VIEWPORT_QUALITY", "auto").strip().lower()
        self._quality = env_q if env_q in rendering_prefs.QUALITY_PRESETS else "auto"

        # MuJoCo camera object (owned by operator render thread)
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

    def _read_robot_anchor(self, view: Any) -> tuple[np.ndarray, float, float, float, float]:
        with view._lock:
            body = view.chase_body if view.chase_body >= 0 else 0
            pos = np.array(view.data.xpos[body], dtype=np.float64)
            _xyz, _quat, yaw_rad = view._base_pose()
            back_m = float(view.spawn_extra.get("chase_back_m") or view.phys["chase_back_m"])
            up_m = float(view.spawn_extra.get("chase_up_m") or view.phys["chase_up_m"])
            min_m = float(view.phys.get("chase_min_m", 0.45))
        return pos, float(math.degrees(yaw_rad)), back_m, up_m, min_m

    @staticmethod
    def _distance_bounds(base_dist: float, chase_min_m: float) -> tuple[float, float, float, float]:
        safe_base = max(0.3, float(base_dist))
        min_dist = max(0.20, min(0.45, float(chase_min_m)))
        max_dist = min(20.0, max(safe_base * 4.5, 14.0))
        return min_dist, max_dist, min_dist / safe_base, max_dist / safe_base

    def _sync_zoom_to_rendered_locked(self, base_dist: float, zoom_min: float, zoom_max: float) -> None:
        """Preserve the exact currently displayed camera distance when releasing wall clamping."""
        if self._wall_avoid and self._rendered_dist > 0.0 and base_dist > 1e-6:
            synced = max(zoom_min, min(zoom_max, self._rendered_dist / base_dist))
            self._zoom_target = synced
            self._zoom_now = synced
        self._wall_avoid = False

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
        self._rendered_dist = math.hypot(back_m, up_m)
        self._lookat_now = pos.copy()
        self._free_lookat = pos.copy()
        self._anchor_origin = pos.copy()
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

    def set_quality(self, quality: str) -> tuple[str, int, int, float, int, int]:
        norm = str(quality or "auto").strip().lower()
        if norm not in rendering_prefs.QUALITY_PRESETS:
            raise ValueError(f"Unsupported viewport quality: {quality!r}")
        with self._lock:
            self._quality = norm
        return rendering_prefs.resolve_render_profile(norm, backend=active_gl_backend())

    def current_profile(self) -> tuple[str, str, int, int, float, int, int]:
        with self._lock:
            q = self._quality
        resolved_id, w, h, fps, jpeg_q, sub = rendering_prefs.resolve_render_profile(
            q, backend=active_gl_backend()
        )
        return q, resolved_id, w, h, fps, jpeg_q, sub

    def snapshot(self, *, measured_fps: float = 0.0, render_ms: float = 0.0) -> dict[str, Any]:
        w, h = self._render_service.dimensions if self._render_service is not None else (0, 0)
        q, resolved_id, target_w, target_h, target_fps, _jq, _sub = self.current_profile()
        backend = active_gl_backend()
        eff_mode = "cpu" if backend == "software_egl" else "gpu"
        gpu_info = rendering_prefs.detect_gpu()
        with self._lock:
            return {
                "follow": self._follow,
                "heading_lock": self._heading_lock,
                "yaw": round(self._yaw_target, 2),
                "pitch": round(self._pitch_target, 2),
                "zoom": round(self._zoom_target, 3),
                "distance": round(self._rendered_dist, 3),
                "wall_avoid": self._wall_avoid,
                "lookat": [round(float(v), 3) for v in self._lookat_now],
                "dragging": time.monotonic() < self._dragging_until,
                "backend": backend,
                "quality": q,
                "resolved_quality": resolved_id,
                "width": w or target_w,
                "height": h or target_h,
                "target_fps": int(target_fps),
                "measured_fps": round(measured_fps, 1),
                "render_ms": round(render_ms, 1),
                "gpu": gpu_info,
                "presets": rendering_prefs.available_presets(eff_mode, gpu_info),
            }

    def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        pos, robot_yaw_deg, back_m, up_m, chase_min_m = self._with_view(self._read_robot_anchor)
        base_dist = math.hypot(back_m, up_m)
        min_dist, max_dist, zoom_min, zoom_max = self._distance_bounds(base_dist, chase_min_m)
        default_pitch = -math.degrees(math.atan2(up_m, back_m))
        instant = bool(payload.get("instant", False))

        with self._lock:
            self._ensure_init_locked(pos, robot_yaw_deg, back_m, up_m)

            if payload.get("reset"):
                self._follow = True
                self._wall_avoid = True
                self._heading_lock = False
                self._yaw_target = robot_yaw_deg % 360.0
                self._pitch_target = max(-85.0, min(20.0, default_pitch))
                self._zoom_target = 1.0
                self._free_lookat = pos.copy()
            elif payload.get("preset"):
                preset = str(payload["preset"]).lower()
                if preset == "behind":
                    self._follow = True
                    self._wall_avoid = True
                    self._yaw_target = robot_yaw_deg % 360.0
                    self._pitch_target = max(-85.0, min(20.0, default_pitch))
                    self._zoom_target = 1.0
                elif preset == "top":
                    self._follow = True
                    self._wall_avoid = False
                    self._yaw_target = robot_yaw_deg % 360.0
                    self._pitch_target = -78.0
                    self._zoom_target = 1.4
                elif preset == "side":
                    self._follow = True
                    self._wall_avoid = True
                    self._yaw_target = (robot_yaw_deg + 90.0) % 360.0
                    self._pitch_target = -20.0
                    self._zoom_target = 1.15
                elif preset == "front":
                    self._follow = True
                    self._wall_avoid = True
                    self._yaw_target = (robot_yaw_deg + 180.0) % 360.0
                    self._pitch_target = -18.0
                    self._zoom_target = 1.05
            else:
                if "follow" in payload:
                    want_follow = bool(payload["follow"])
                    if not want_follow and self._follow:
                        self._free_lookat = self._lookat_now.copy()
                        self._sync_zoom_to_rendered_locked(base_dist, zoom_min, zoom_max)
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
                    self._sync_zoom_to_rendered_locked(base_dist, zoom_min, zoom_max)
                    factor = max(0.2, min(5.0, float(payload["zoom_factor"])))
                    self._zoom_target = max(zoom_min, min(zoom_max, self._zoom_target * factor))
                elif "zoom" in payload and payload["zoom"] is not None:
                    self._wall_avoid = False
                    self._zoom_target = max(zoom_min, min(zoom_max, float(payload["zoom"])))

                pan_right = float(payload.get("pan_right_m") or 0.0)
                pan_forward = float(payload.get("pan_forward_m") or 0.0)
                if abs(pan_right) > 1e-6 or abs(pan_forward) > 1e-6:
                    if self._follow:
                        self._follow = False
                        self._free_lookat = self._lookat_now.copy()
                    self._sync_zoom_to_rendered_locked(base_dist, zoom_min, zoom_max)
                    az = math.radians(self._yaw_now)
                    fwd = np.array([math.cos(az), math.sin(az), 0.0], dtype=np.float64)
                    right = np.array([math.sin(az), -math.cos(az), 0.0], dtype=np.float64)
                    active_dist = max(min_dist, self._rendered_dist or (base_dist * self._zoom_now))
                    scale = max(0.25, active_dist / 2.2)
                    next_lookat = self._free_lookat + (right * pan_right + fwd * pan_forward) * scale
                    # Softly bound pan radius around scene origin so the view cannot drift to infinity.
                    offset = next_lookat - self._anchor_origin
                    horiz = float(math.hypot(offset[0], offset[1]))
                    if horiz > 40.0:
                        offset[0] *= 40.0 / horiz
                        offset[1] *= 40.0 / horiz
                        next_lookat = self._anchor_origin + offset
                    self._free_lookat = next_lookat

            if instant:
                self._yaw_now = self._yaw_target
                self._pitch_now = self._pitch_target
                self._zoom_now = self._zoom_target
                if not self._wall_avoid:
                    self._rendered_dist = max(min_dist, min(max_dist, base_dist * self._zoom_now))
                if not self._follow:
                    self._lookat_now = self._free_lookat.copy()

            return {
                "follow": self._follow,
                "heading_lock": self._heading_lock,
                "yaw": round(self._yaw_target, 2),
                "pitch": round(self._pitch_target, 2),
                "zoom": round(self._zoom_target, 3),
                "distance": round(self._rendered_dist, 3),
                "lookat": [round(float(v), 3) for v in (pos if self._follow else self._free_lookat)],
            }

    def render_frame(self) -> bytes:
        _q, _rid, want_w, want_h, _fps, quality, subsampling = self.current_profile()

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
                        wall_avoid = self._wall_avoid and self._follow

                    min_dist, max_dist, _zmin, _zmax = self._distance_bounds(
                        base_dist, float(view.phys.get("chase_min_m", 0.45))
                    )
                    cam.lookat[:] = lookat
                    cam.azimuth = az_deg
                    cam.elevation = max(-85.0, min(20.0, el_deg))
                    want_dist = max(min_dist, min(max_dist, base_dist * zoom))
                    if wall_avoid and view.spawned:
                        el, az = math.radians(cam.elevation), math.radians(cam.azimuth)
                        back = np.array(
                            [-math.cos(el) * math.cos(az), -math.cos(el) * math.sin(az), math.sin(-el)],
                            dtype=np.float64,
                        )
                        hit = view._ray(lookat, back)
                        if hit > 0:
                            cam.distance = max(
                                min_dist,
                                min(want_dist, hit - float(view.phys["chase_clear_m"])),
                            )
                        else:
                            cam.distance = want_dist
                    else:
                        cam.distance = want_dist
                    with self._lock:
                        self._rendered_dist = float(cam.distance)
                    renderer.update_scene(view.data, camera=cam, scene_option=opt)
                return renderer.render().copy()

            if self._render_service is not None:
                rgb = self._render_service.run(view.model, want_w, want_h, job)
            else:
                rgb = view.render.run(job)
            return _encode_jpeg(rgb, quality, subsampling=subsampling)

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

    def set_target_fps(self, fps: float) -> None:
        with self._cond:
            self._target_fps = max(1.0, float(fps))

    def _loop(self) -> None:
        idle_since: float | None = None
        last_frame_t = time.perf_counter()
        while True:
            period = 1.0 / max(1.0, self._target_fps)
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
            sleep_s = max(0.004, period - elapsed)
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


def _fast_camera_render(
    owner: Any,
    robot_id: str,
    camera: str,
    *,
    quality: int,
    subsampling: int = 2,
    width: int | None,
    height: int | None,
) -> bytes:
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
        return _encode_jpeg(rgb, quality, subsampling=subsampling, width=width, height=height)
    finally:
        with owner._access:
            owner._readers -= 1
            owner._access.notify_all()


def attach_operator_viewport(
    app: FastAPI,
    owner: Any,
    robot_id: str,
    render_service: OperatorRenderService | None = None,
) -> OperatorCameraController:
    """Attach HD/2K high-FPS operator third-person & lightweight PiP stream routes onto a robot sub-app."""
    controller = OperatorCameraController(owner, robot_id, render_service=render_service)
    _q, _rid, _w, _h, profile_fps, profile_quality, profile_subsampling = controller.current_profile()
    configured_fps = float(owner.physics.get("stream_fps", profile_fps))
    if active_gl_backend() == "software_egl":
        chase_fps = max(10.0, min(profile_fps, configured_fps))
    else:
        chase_fps = max(12.0, min(30.0, profile_fps))

    chase_broadcaster = SharedFrameBroadcaster(
        controller.render_frame,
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
                        owner, robot_id, c, quality=DEFAULT_PIP_JPEG_QUALITY, subsampling=2, width=320, height=240
                    ),
                    target_fps=DEFAULT_PIP_FPS,
                    pause_check=controller.is_dragging,
                    name=f"nerv-op-pip-{robot_id[:8]}-{camera[:12]}",
                )
            else:
                bc = SharedFrameBroadcaster(
                    lambda c=camera: _fast_camera_render(
                        owner, robot_id, c, quality=profile_quality, subsampling=profile_subsampling, width=None, height=None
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
        body = dict(payload or {})
        quality_val = body.pop("quality", None)
        if quality_val is not None:
            try:
                _rid, _w, _h, new_fps, _jq, _sub = controller.set_quality(str(quality_val))
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
            chase_broadcaster.set_target_fps(new_fps)
            if not body:
                return {
                    "ok": True,
                    "view": controller.snapshot(
                        measured_fps=chase_broadcaster.measured_fps,
                        render_ms=chase_broadcaster.render_ms,
                    ),
                }
        return {"ok": True, "view": controller.update(body)}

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
