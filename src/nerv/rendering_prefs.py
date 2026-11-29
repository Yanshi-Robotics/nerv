"""Operator graphics rendering preferences, GPU capability detection, and HD/2K resolution profiles.

Stores persistent user preferences in ``$NERV_HOME/rendering-settings.json`` so users can:
1. Manually choose GPU hardware acceleration vs CPU software rendering (or Auto).
2. Choose viewport clarity tiers (Auto, 450p, 720p HD, 1080p FHD, 2K QHD) gated cleanly
   by detected GPU capability and VRAM.
"""
from __future__ import annotations

from pathlib import Path
import platform
import shutil
import subprocess
import threading
import time
from typing import Any

from .install_system import atomic_json

RENDER_MODES = ("auto", "gpu", "cpu")
QUALITY_PRESETS = ("auto", "450p", "720p", "1080p", "2k")

# (width, height, gpu_fps, cpu_fps, gpu_jpeg_q, cpu_jpeg_q, gpu_subsampling, cpu_subsampling, min_vram_mb, gpu_only)
_PRESET_TABLE: dict[str, dict[str, Any]] = {
    "450p": {
        "label": "450p",
        "width": 800,
        "height": 450,
        "gpu_fps": 24.0,
        "cpu_fps": 15.0,
        "gpu_quality": 84,
        "cpu_quality": 82,
        "gpu_subsampling": 2,
        "cpu_subsampling": 2,
        "min_vram_mb": 0,
        "gpu_only": False,
        "discrete_only": False,
    },
    "720p": {
        "label": "720p HD",
        "width": 1280,
        "height": 720,
        "gpu_fps": 30.0,
        "cpu_fps": 12.0,
        "gpu_quality": 90,
        "cpu_quality": 80,
        "gpu_subsampling": 0,
        "cpu_subsampling": 2,
        "min_vram_mb": 0,
        "gpu_only": False,
        "discrete_only": False,
    },
    "1080p": {
        "label": "1080p FHD",
        "width": 1920,
        "height": 1080,
        "gpu_fps": 30.0,
        "cpu_fps": 10.0,
        "gpu_quality": 90,
        "cpu_quality": 78,
        "gpu_subsampling": 0,
        "cpu_subsampling": 2,
        "min_vram_mb": 0,
        "gpu_only": True,
        "discrete_only": False,
    },
    "2k": {
        "label": "2K QHD",
        "width": 2560,
        "height": 1440,
        "gpu_fps": 24.0,
        "cpu_fps": 8.0,
        "gpu_quality": 88,
        "cpu_quality": 76,
        "gpu_subsampling": 0,
        "cpu_subsampling": 2,
        "min_vram_mb": 6144,
        "gpu_only": True,
        "discrete_only": True,
    },
}

DEFAULTS = {"mode": "auto", "quality": "auto"}

_GPU_CACHE_LOCK = threading.Lock()
_GPU_CACHE: dict[str, Any] | None = None
_GPU_CACHE_TS = 0.0
_GPU_CACHE_TTL_S = 60.0


def _probe_nvidia_smi() -> list[dict[str, Any]]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        res = subprocess.run(
            [exe, "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode != 0:
            return []
        devices: list[dict[str, Any]] = []
        for line in res.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                continue
            try:
                vram_mb = int(float(parts[1]))
            except ValueError:
                vram_mb = 0
            devices.append({
                "name": parts[0],
                "vram_mb": vram_mb,
                "driver": parts[2],
                "vendor": "nvidia",
            })
        return devices
    except (OSError, subprocess.TimeoutExpired):
        return []


def _has_linux_drm_render_node() -> bool:
    dri = Path("/dev/dri")
    if not dri.is_dir():
        return False
    return any(dri.glob("renderD*"))


def detect_gpu(*, refresh: bool = False) -> dict[str, Any]:
    """Detect available graphics hardware (discrete NVIDIA GPU, integrated DRM/Metal, or CPU only)."""
    global _GPU_CACHE, _GPU_CACHE_TS
    now = time.monotonic()
    with _GPU_CACHE_LOCK:
        if not refresh and _GPU_CACHE is not None and (now - _GPU_CACHE_TS) < _GPU_CACHE_TTL_S:
            return dict(_GPU_CACHE)

    nvidia = _probe_nvidia_smi()
    if nvidia:
        primary = max(nvidia, key=lambda d: d.get("vram_mb", 0))
        info = {
            "tier": "discrete_gpu",
            "has_gpu": True,
            "name": primary["name"],
            "vram_mb": int(primary.get("vram_mb", 0)),
            "driver": primary.get("driver", ""),
            "devices": nvidia,
        }
    elif platform.system() == "Linux" and _has_linux_drm_render_node():
        info = {
            "tier": "integrated_gpu",
            "has_gpu": True,
            "name": "Hardware DRM GPU",
            "vram_mb": 0,
            "driver": "",
            "devices": [{"name": "Hardware DRM GPU", "vram_mb": 0, "driver": "", "vendor": "drm"}],
        }
    elif platform.system() == "Darwin":
        info = {
            "tier": "integrated_gpu",
            "has_gpu": True,
            "name": "Apple GPU",
            "vram_mb": 0,
            "driver": "",
            "devices": [{"name": "Apple GPU", "vram_mb": 0, "driver": "", "vendor": "apple"}],
        }
    else:
        info = {
            "tier": "cpu_only",
            "has_gpu": False,
            "name": "",
            "vram_mb": 0,
            "driver": "",
            "devices": [],
        }

    with _GPU_CACHE_LOCK:
        _GPU_CACHE = info
        _GPU_CACHE_TS = now
    return dict(info)


def effective_render_mode(mode: str, gpu_info: dict[str, Any]) -> str:
    norm = (mode or "auto").strip().lower()
    if norm == "cpu":
        return "cpu"
    return "gpu" if gpu_info.get("has_gpu") else "cpu"


def recommended_quality(effective_mode: str, gpu_info: dict[str, Any]) -> str:
    if effective_mode == "cpu":
        return "450p"
    if gpu_info.get("tier") == "discrete_gpu" and int(gpu_info.get("vram_mb", 0)) >= 4096:
        return "1080p"
    return "720p"


def preset_availability(preset_id: str, effective_mode: str, gpu_info: dict[str, Any]) -> tuple[bool, str]:
    if preset_id == "auto":
        return True, ""
    spec = _PRESET_TABLE.get(preset_id)
    if spec is None:
        return False, "Unknown quality preset"
    if effective_mode == "cpu":
        if spec["gpu_only"]:
            return False, "Requires GPU hardware rendering"
        return True, ""
    # GPU mode
    if spec["discrete_only"] and gpu_info.get("tier") != "discrete_gpu":
        return False, "Requires discrete GPU (6 GB+ VRAM)"
    min_vram = int(spec.get("min_vram_mb", 0))
    vram_mb = int(gpu_info.get("vram_mb", 0))
    if min_vram > 0 and vram_mb > 0 and vram_mb < min_vram:
        return False, f"Requires >= {min_vram // 1024} GB GPU VRAM"
    return True, ""


def available_presets(effective_mode: str, gpu_info: dict[str, Any]) -> list[dict[str, Any]]:
    rec = recommended_quality(effective_mode, gpu_info)
    rec_spec = _PRESET_TABLE[rec]
    is_gpu = effective_mode == "gpu"
    out: list[dict[str, Any]] = [
        {
            "id": "auto",
            "label": "Auto",
            "resolved_id": rec,
            "width": rec_spec["width"],
            "height": rec_spec["height"],
            "fps": int(rec_spec["gpu_fps"] if is_gpu else rec_spec["cpu_fps"]),
            "available": True,
            "recommended": True,
            "reason": "",
        }
    ]
    for pid in ("450p", "720p", "1080p", "2k"):
        spec = _PRESET_TABLE[pid]
        ok, reason = preset_availability(pid, effective_mode, gpu_info)
        out.append({
            "id": pid,
            "label": spec["label"],
            "width": spec["width"],
            "height": spec["height"],
            "fps": int(spec["gpu_fps"] if is_gpu else spec["cpu_fps"]),
            "available": ok,
            "recommended": pid == rec,
            "reason": reason,
        })
    return out


def resolve_render_profile(
    quality: str | None,
    *,
    backend: str,
    gpu_info: dict[str, Any] | None = None,
) -> tuple[str, int, int, float, int, int]:
    """Resolve (resolved_id, width, height, target_fps, jpeg_quality, subsampling) for the live backend."""
    info = gpu_info if gpu_info is not None else detect_gpu()
    eff_mode = "cpu" if backend == "software_egl" else "gpu"
    req = (quality or "auto").strip().lower()
    if req not in QUALITY_PRESETS:
        req = "auto"

    if req == "auto":
        chosen = recommended_quality(eff_mode, info)
    else:
        ok, _ = preset_availability(req, eff_mode, info)
        if ok:
            chosen = req
        else:
            # Clamp cleanly to the highest available preset on the current backend
            fallback_order = ("2k", "1080p", "720p", "450p")
            chosen = next(
                (cid for cid in fallback_order if preset_availability(cid, eff_mode, info)[0]),
                "450p",
            )

    spec = _PRESET_TABLE[chosen]
    is_gpu = eff_mode == "gpu"
    return (
        chosen,
        int(spec["width"]),
        int(spec["height"]),
        float(spec["gpu_fps"] if is_gpu else spec["cpu_fps"]),
        int(spec["gpu_quality"] if is_gpu else spec["cpu_quality"]),
        int(spec["gpu_subsampling"] if is_gpu else spec["cpu_subsampling"]),
    )


def _settings_path(root: str | Path) -> Path:
    return Path(root) / "rendering-settings.json"


def load_settings(root: str | Path) -> dict[str, str]:
    path = _settings_path(root)
    saved: dict[str, Any] = {}
    if path.is_file():
        try:
            import json
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                saved = raw
        except Exception:
            saved = {}
    mode = str(saved.get("mode", DEFAULTS["mode"])).strip().lower()
    quality = str(saved.get("quality", DEFAULTS["quality"])).strip().lower()
    if mode not in RENDER_MODES:
        mode = DEFAULTS["mode"]
    if quality not in QUALITY_PRESETS:
        quality = DEFAULTS["quality"]
    return {"mode": mode, "quality": quality}


def save_settings(root: str | Path, values: dict[str, Any]) -> dict[str, str]:
    from filelock import FileLock

    path = _settings_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    unknown = set(values) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"Unknown rendering setting: {', '.join(sorted(unknown))}")
    with FileLock(str(path) + ".lock"):
        current = load_settings(root)
        merged = {**current, **{k: str(v).strip().lower() for k, v in values.items() if v is not None}}
        if merged["mode"] not in RENDER_MODES:
            raise ValueError("Render mode must be auto, gpu, or cpu")
        if merged["quality"] not in QUALITY_PRESETS:
            raise ValueError("Viewport quality must be auto, 450p, 720p, 1080p, or 2k")
        atomic_json(path, merged)
    return merged


def describe(root: str | Path, *, refresh: bool = False, running_worlds: int = 0) -> dict[str, Any]:
    saved = load_settings(root)
    gpu_info = detect_gpu(refresh=refresh)
    eff_mode = effective_render_mode(saved["mode"], gpu_info)
    backend_hint = "software_egl" if eff_mode == "cpu" else "hardware_egl"
    resolved_id, w, h, fps, _q, _sub = resolve_render_profile(
        saved["quality"], backend=backend_hint, gpu_info=gpu_info
    )
    return {
        "mode": saved["mode"],
        "quality": saved["quality"],
        "effective_mode": eff_mode,
        "resolved_quality": resolved_id,
        "width": w,
        "height": h,
        "fps": int(fps),
        "gpu": gpu_info,
        "presets": available_presets(eff_mode, gpu_info),
        "running_worlds": int(running_worlds),
    }


def apply_env(env: dict[str, str], root: str | Path) -> None:
    """Apply saved operator rendering mode & quality preferences onto a spawned world process environment."""
    saved = load_settings(root)
    mode = saved["mode"]
    env["NERV_RENDER_MODE"] = mode
    env["NERV_VIEWPORT_QUALITY"] = saved["quality"]
    if mode == "cpu":
        env["LIBGL_ALWAYS_SOFTWARE"] = "1"
        env.pop("MUJOCO_EGL_DEVICE_ID", None)
    elif mode == "gpu":
        env.pop("LIBGL_ALWAYS_SOFTWARE", None)
        if env.get("CUDA_VISIBLE_DEVICES") == "-1":
            env.pop("CUDA_VISIBLE_DEVICES", None)
