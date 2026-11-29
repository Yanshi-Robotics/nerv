"""User-facing identity independent of calibration and hardware configuration."""
import io
import json
import time
import warnings
from pathlib import Path

from filelock import FileLock
from PIL import Image, ImageOps

from .. import paths
from ..installation import write_json

MAX_IMAGE_BYTES = 5 * 1024 * 1024  # Keep local portraits small enough for backups.
MAX_IMAGE_PIXELS = 20_000_000  # Bound decoding memory for user supplied images.
PORTRAIT_SIZE = 768  # Square card image; the original is never required afterwards.


def root():
    return Path(paths.NERV_HOME) / "devices"


def read():
    directory = root()
    path = directory / "display.json"
    display = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    standard = directory / "standard.json"
    device = json.loads(standard.read_text(encoding="utf-8")) if standard.exists() else {}
    check_path = directory / "last-check.json"
    last_check = json.loads(check_path.read_text(encoding="utf-8")) if check_path.exists() else None
    return {"name": display.get("name", "SO-101"), "registered": bool(device),
            "last_check": last_check,
            "image": "/api/robot/image?v=" + str(display.get("image_version", 0)) if (directory / "portrait.webp").exists() else None,
            "device": {key: device.get(key) for key in ("id", "port", "calibration_dir", "cameras", "policy_device")}}


def save_name(name):
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80 or any(ord(c) < 32 for c in name):
        raise ValueError("Use a robot name between 1 and 80 characters")
    directory = root()
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(directory / "display.lock"):
        path = directory / "display.json"
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        write_json(path, {**value, "name": name.strip()})
    return read()


def save_image(content):
    if len(content) > MAX_IMAGE_BYTES:
        raise ValueError("Image must be at most 5 MB")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(content)) as source:
            if source.format not in ("JPEG", "PNG", "WEBP") or source.width * source.height > MAX_IMAGE_PIXELS:
                raise ValueError("Choose a JPEG, PNG or WebP image up to 20 megapixels")
            portrait = ImageOps.fit(ImageOps.exif_transpose(source).convert("RGB"), (PORTRAIT_SIZE, PORTRAIT_SIZE))
            result = io.BytesIO()
            portrait.save(result, format="WEBP", quality=85)
    directory = root()
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(directory / "display.lock"):
        target = directory / "portrait.webp"
        temporary = directory / "portrait.tmp"
        temporary.write_bytes(result.getvalue())
        temporary.replace(target)
        path = directory / "display.json"
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        write_json(path, {**value, "image_version": time.time_ns()})
    return read()


def reset_image():
    directory = root()
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(directory / "display.lock"):
        (directory / "portrait.webp").unlink(missing_ok=True)
    return read()


def _body_id(body: str) -> str:
    if (
        not isinstance(body, str)
        or not body
        or len(body) > 120
        or body in {"standard", "display", "last-check", "prerequisites"}
        or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in body)
    ):
        raise ValueError("Invalid robot profile ID")
    return body


def read_device(body: str) -> dict:
    """Read a per-body hardware configuration record from ~/.nerv/devices/<body_name>.json."""
    safe = _body_id(body)
    path = root() / f"{safe}.json"
    if not path.is_file():
        return {"robot": safe, "configured": False, "device": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {"robot": safe, "configured": False, "device": {}}
    return {"robot": safe, "configured": bool(data), "device": data}


def update_device(body: str, payload: dict) -> dict:
    """Validate and merge per-body hardware configuration into ~/.nerv/devices/<body_name>.json."""
    safe = _body_id(body)
    if not isinstance(payload, dict):
        raise ValueError("Device configuration must be a JSON object")
    encoded = json.dumps(payload, allow_nan=False)
    if len(encoded) > 64_000:
        raise ValueError("Device configuration is too large")
    for key, value in payload.items():
        if not isinstance(key, str) or not key.strip() or len(key) > 80:
            raise ValueError("Invalid device configuration key")
        if isinstance(value, str) and any(ord(c) < 32 for c in value):
            raise ValueError(f"Control characters are not allowed in {key}")
    directory = root()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with FileLock(directory / f"{safe}.lock"):
        path = directory / f"{safe}.json"
        existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if not isinstance(existing, dict):
            existing = {}
        merged = dict(existing)
        for key, value in payload.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        merged["robot"] = safe
        merged["updated_at"] = time.time()
        write_json(path, merged)
    return read_device(safe)
