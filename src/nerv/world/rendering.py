"""Select hardware or software EGL device cleanly before Mesa/MuJoCo initializes."""
from __future__ import annotations

import os

SOFTWARE_DEVICE_EXTENSION = "EGL_MESA_device_software"
HARDWARE_DRM_EXTENSION = "EGL_EXT_device_drm"
_ACTIVE_BACKEND = "uninitialized"


def active_gl_backend() -> str:
    """Return the selected MuJoCo GL rendering mode for operator diagnostics."""
    gl = os.environ.get("MUJOCO_GL", "egl").lower()
    if gl != "egl":
        return gl
    if _ACTIVE_BACKEND != "uninitialized":
        return _ACTIVE_BACKEND
    if os.environ.get("LIBGL_ALWAYS_SOFTWARE", "").lower() in {"1", "true", "yes"}:
        return "software_egl"
    return "hardware_egl"


def software_device_index(extensions: list[str], requested: str | None = None) -> int:
    candidates = [index for index, value in enumerate(extensions)
                  if SOFTWARE_DEVICE_EXTENSION in value.split()]
    if requested is not None:
        index = int(requested)
        if index not in candidates:
            raise RuntimeError("CPU rendering requires a software EGL device; the configured device is not software")
        return index
    if not candidates:
        raise RuntimeError("CPU rendering requested, but EGL reports no software device")
    return candidates[0]


def _query_egl_device_extensions() -> list[str]:
    import ctypes
    from mujoco.egl import egl_ext as egl

    address = egl.eglGetProcAddress("eglQueryDeviceStringEXT")
    if not address:
        raise RuntimeError("EGL device query is unavailable for CPU rendering")
    query = ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_void_p, egl.EGLint)(address)
    devices = egl.eglQueryDevicesEXT()
    return [(query(device, egl.EGL_EXTENSIONS) or b"").decode() for device in devices]


def configure_software_egl() -> None:
    """Apply explicit CPU/GPU EGL selection, or graceful CPU fallback if no hardware DRM device exists."""
    global _ACTIVE_BACKEND
    if os.environ.get("MUJOCO_GL", "egl").lower() != "egl":
        _ACTIVE_BACKEND = os.environ.get("MUJOCO_GL", "egl").lower()
        return

    render_mode = os.environ.get("NERV_RENDER_MODE", "auto").strip().lower()
    want_cpu = render_mode == "cpu" or (
        render_mode != "gpu"
        and os.environ.get("LIBGL_ALWAYS_SOFTWARE", "").lower() in {"1", "true", "yes"}
    )
    if want_cpu:
        extensions = _query_egl_device_extensions()
        index = software_device_index(extensions, os.environ.get("MUJOCO_EGL_DEVICE_ID"))
        os.environ["MUJOCO_EGL_DEVICE_ID"] = str(index)
        _ACTIVE_BACKEND = "software_egl"
        return

    # Hardware GPU mode: never override an explicit user MUJOCO_EGL_DEVICE_ID.
    if os.environ.get("MUJOCO_EGL_DEVICE_ID"):
        _ACTIVE_BACKEND = "hardware_egl"
        return

    # Auto-detect: prefer discrete CUDA/NVIDIA hardware EGL, then other hardware DRM EGL,
    # and gracefully fall back to software EGL on CPU-only Linux hosts.
    try:
        extensions = _query_egl_device_extensions()
        cuda_candidates = [
            idx for idx, ext in enumerate(extensions)
            if SOFTWARE_DEVICE_EXTENSION not in ext.split()
            and "EGL_NV_device_cuda" in ext.split()
        ]
        if cuda_candidates:
            os.environ["MUJOCO_EGL_DEVICE_ID"] = str(cuda_candidates[0])
            _ACTIVE_BACKEND = "hardware_egl"
            return
        hw_candidates = [
            idx for idx, ext in enumerate(extensions)
            if SOFTWARE_DEVICE_EXTENSION not in ext.split()
            and HARDWARE_DRM_EXTENSION in ext.split()
        ]
        if hw_candidates:
            _ACTIVE_BACKEND = "hardware_egl"
            return
        sw_candidates = [
            idx for idx, ext in enumerate(extensions)
            if SOFTWARE_DEVICE_EXTENSION in ext.split()
        ]
        if sw_candidates:
            os.environ["MUJOCO_EGL_DEVICE_ID"] = str(sw_candidates[0])
            _ACTIVE_BACKEND = "software_egl"
            return
    except Exception:
        pass
    _ACTIVE_BACKEND = "hardware_egl"
