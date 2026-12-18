"""Base-frame SO-101 calibration, depth retrieval, and Cartesian kinematics helpers."""
from __future__ import annotations

from collections.abc import Mapping
import json
import math
import os
from pathlib import Path
from typing import Any
import urllib.request

import numpy as np

from nerv_runtime_sdk.kinematics import (
    SO101Kinematics,
    fk_reachability_mask as sdk_fk_reachability_mask,
    pinhole_deproject_pixel,
    quat_wxyz_to_matrix,
    solve_delta_ik,
    solve_ik,
)

_DEG = math.pi / 180.0

FORBIDDEN_WORLD_KEYS = frozenset({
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
})


def is_real_number(val: Any) -> bool:
    if isinstance(val, (bool, np.bool_)):
        return False
    if not isinstance(val, (int, float, np.integer, np.floating)):
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError, OverflowError):
        return False


def check_no_world_leakage(obj: Any, ctx: str = "payload") -> None:
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            if key in FORBIDDEN_WORLD_KEYS:
                raise ValueError(f"{ctx} contains forbidden world-frame field {key!r}")
            if isinstance(value, (Mapping, list, tuple)):
                check_no_world_leakage(value, f"{ctx}.{key}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            if isinstance(item, (Mapping, list, tuple)):
                check_no_world_leakage(item, f"{ctx}[{idx}]")


def _rpy_deg_to_matrix(rpy_deg: Any) -> np.ndarray:
    if isinstance(rpy_deg, (str, bytes)) or not hasattr(rpy_deg, "__len__") or len(rpy_deg) != 3:
        raise ValueError("rpy_deg must be a 3-element sequence [roll, pitch, yaw]")
    if any(not is_real_number(v) for v in rpy_deg):
        raise ValueError("rpy_deg values must be finite numbers")
    r, p, y = (float(v) * _DEG for v in rpy_deg)
    cr, sr = math.cos(r), math.sin(r)
    cp, sp = math.cos(p), math.sin(p)
    cy, sy = math.cos(y), math.sin(y)
    rx = np.array([[1.0, 0.0, 0.0], [0.0, cr, -sr], [0.0, sr, cr]], dtype=np.float64)
    ry = np.array([[cp, 0.0, sp], [0.0, 1.0, 0.0], [-sp, 0.0, cp]], dtype=np.float64)
    rz = np.array([[cy, -sy, 0.0], [sy, cy, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    return rz @ ry @ rx


def parse_target_rotation(args: Mapping[str, Any]) -> np.ndarray | None:
    has_q = args.get("quat_wxyz") is not None
    has_rpy = args.get("rpy_deg") is not None
    if has_q and has_rpy:
        raise ValueError("specify either quat_wxyz or rpy_deg, not both")
    if has_q:
        raw_q = args["quat_wxyz"]
        if isinstance(raw_q, (str, bytes)) or not hasattr(raw_q, "__len__") or len(raw_q) != 4:
            raise ValueError("quat_wxyz must be a 4-element sequence [w, x, y, z]")
        if any(not is_real_number(v) for v in raw_q):
            raise ValueError("quat_wxyz elements must be finite numbers")
        q = np.array([float(v) for v in raw_q], dtype=np.float64)
        if not np.isfinite(q).all() or float(np.linalg.norm(q)) <= 1e-8:
            raise ValueError("quat_wxyz must be a finite non-zero quaternion")
        return quat_wxyz_to_matrix(q)
    if has_rpy:
        return _rpy_deg_to_matrix(args["rpy_deg"])
    return None


def canonical_camera(camera: Any, available: tuple[str, ...] | list[str] | set[str] = ("top", "wrist")) -> str:
    if not isinstance(camera, str) or not camera.strip():
        raise ValueError("camera name must be a non-empty string")
    raw = camera.strip()
    bare = raw.removeprefix("camera:")
    bare = {
        "wrist_camera": "wrist",
        "wrist_cam": "wrist",
        "top_camera": "top",
        "top_cam": "top",
    }.get(bare, bare)
    if bare in available:
        return f"camera:{bare}"
    raise KeyError(f"unknown camera {camera!r}; available: {sorted(available)}")


def _validate_se3_matrix(matrix: Any, name: str) -> list[list[float]]:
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
    return arr.tolist()


def load_and_validate_calibration(calibration: Mapping[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(calibration, (str, Path)):
        raw = json.loads(Path(calibration).expanduser().resolve(strict=True).read_text(encoding="utf-8"))
    else:
        raw = calibration
    if not isinstance(raw, Mapping):
        raise ValueError("calibration payload must be a JSON object")
    check_no_world_leakage(raw, "calibration")
    schema_version = raw.get("schema_version")
    if isinstance(schema_version, (bool, np.bool_)) or not isinstance(schema_version, (int, np.integer)) or int(schema_version) != 1:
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
        check_no_world_leakage(entry, f"cameras[{cam_name!r}]")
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
            if not is_real_number(entry["fovy_deg"]) or not (0.0 < float(entry["fovy_deg"]) < 180.0):
                raise ValueError(f"camera {cam_name!r} invalid fovy_deg")
            norm["fovy_deg"] = float(entry["fovy_deg"])
        if entry.get("fx") is not None and entry.get("fy") is not None:
            if not (is_real_number(entry["fx"]) and is_real_number(entry["fy"])):
                raise ValueError(f"camera {cam_name!r} fx/fy must be finite")
            fx_v, fy_v = float(entry["fx"]), float(entry["fy"])
            if fx_v <= 0.0 or fy_v <= 0.0:
                raise ValueError(f"camera {cam_name!r} fx/fy must be positive")
            norm["fx"], norm["fy"] = fx_v, fy_v
            if entry.get("cx") is not None:
                if not is_real_number(entry["cx"]):
                    raise ValueError(f"camera {cam_name!r} cx must be finite")
                norm["cx"] = float(entry["cx"])
            if entry.get("cy") is not None:
                if not is_real_number(entry["cy"]):
                    raise ValueError(f"camera {cam_name!r} cy must be finite")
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


def discover_calibration(settings: Mapping[str, Any]) -> dict[str, Any] | None:
    for key in ("robot_calibration", "robot_calibration_path", "calibration_path", "calibration"):
        val = settings.get(key)
        if val:
            return load_and_validate_calibration(val)
    env_cal = os.environ.get("NERV_CALIBRATION_PATH", "").strip()
    if env_cal:
        return load_and_validate_calibration(env_cal)
    candidates: list[Path] = []
    cal_dir = str(settings.get("calibration_dir") or "").strip()
    if cal_dir and not cal_dir.startswith("${"):
        candidates.append(Path(cal_dir).expanduser() / ".robot_calibration.json")
    nerv_home = Path(os.environ.get("NERV_HOME", str(Path.home() / ".nerv")))
    robot_id = str(settings.get("id") or "").strip()
    if robot_id and not robot_id.startswith("${"):
        candidates.append(nerv_home / "devices" / f"{robot_id}.robot_calibration.json")
    candidates.append(nerv_home / "devices" / ".robot_calibration.json")
    for path in candidates:
        if path.is_file():
            return load_and_validate_calibration(path)
    return None


def fetch_depth_http(
    base_url: str,
    cam_name: str,
    *,
    http_client: Any = None,
    timeout_s: float = 5.0,
) -> tuple[np.ndarray, dict[str, Any]]:
    url = f"{base_url.rstrip('/')}/sensors/{cam_name}/depth?format=raw"
    if http_client is not None:
        resp = http_client.get(url, timeout=timeout_s)
        status = int(resp.status_code)
        if status >= 400:
            raise RuntimeError(f"depth request failed ({status}) for {cam_name}")
        headers = {k.lower(): v for k, v in resp.headers.items()}
        content = bytes(resp.content)
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(url, method="GET")
        with opener.open(req, timeout=timeout_s) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            content = resp.read()
    encoding = headers.get("x-depth-encoding", "")
    if encoding != "32FC1":
        raise RuntimeError(f"unexpected depth encoding {encoding!r} for {cam_name}")
    width = int(headers.get("x-image-width", "0"))
    height = int(headers.get("x-image-height", "0"))
    fovy_deg = float(headers.get("x-camera-fovy-deg", "0"))
    if width <= 0 or height <= 0 or not math.isfinite(fovy_deg) or not (0.0 < fovy_deg < 180.0):
        raise RuntimeError(f"invalid depth metadata headers for {cam_name}")
    expected_bytes = width * height * 4
    if len(content) != expected_bytes:
        raise RuntimeError(f"depth byte count mismatch for {cam_name}: {len(content)} != {expected_bytes}")
    depth_arr = np.frombuffer(content, dtype="<f4").reshape((height, width))
    return depth_arr, {"width": width, "height": height, "fovy_deg": fovy_deg, "encoding": encoding}


__all__ = [
    "FORBIDDEN_WORLD_KEYS",
    "SO101Kinematics",
    "canonical_camera",
    "check_no_world_leakage",
    "discover_calibration",
    "fetch_depth_http",
    "is_real_number",
    "load_and_validate_calibration",
    "parse_target_rotation",
    "pinhole_deproject_pixel",
    "sdk_fk_reachability_mask",
    "solve_delta_ik",
    "solve_ik",
]
