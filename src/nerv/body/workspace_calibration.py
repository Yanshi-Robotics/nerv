"""Base-frame-only camera and workspace calibration for sim and real robots.

All outputs are strictly expressed in ``frame="base"`` with zero world-frame
or ground-truth pose leakage.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from nerv_runtime_sdk.kinematics import (
    LeKiwiArmKinematics,
    SerialArmKinematics,
    camera_lookat_transform,
    invert_transform,
    make_transform,
)

from .arm_ik import arm_kinematics_for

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


def _locate_workbench_config(
    config_path: str | Path | None = None,
    assets_root: str | Path | None = None,
) -> Path:
    if config_path is not None:
        p = Path(config_path).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"workbench config not found: {p}")
        return p

    roots: list[Path] = []
    if assets_root is not None:
        roots.append(Path(assets_root).expanduser().resolve())
    env_assets = os.environ.get("NERV_ASSETS_ROOT", "").strip()
    if env_assets:
        roots.append(Path(env_assets).expanduser().resolve())
    roots.append(Path(__file__).resolve().parents[3] / "nerv-assets")

    for root in roots:
        for candidate in (
            root / "config.json",
            root / "scenes" / "tabletop_workbench" / "config.json",
        ):
            if candidate.is_file():
                return candidate
    raise FileNotFoundError("tabletop_workbench/config.json not found")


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


def _check_no_world_leakage(obj: Mapping[str, Any], ctx: str) -> None:
    for key in obj:
        if key in _FORBIDDEN_WORLD_KEYS:
            raise ValueError(f"{ctx} contains forbidden world-frame field {key!r}")


def from_tabletop_workbench_config(
    config_path: str | Path | None = None,
    *,
    assets_root: str | Path | None = None,
    robot: str | None = None,
    table_size: str | None = None,
    camera: str = "top",
) -> dict[str, Any]:
    """Compute static ``T_base_from_camera`` from ``tabletop_workbench/config.json``.

    Never emits world-frame coordinates or table surface elevations.
    """
    cfg_file = _locate_workbench_config(config_path=config_path, assets_root=assets_root)
    cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    if cfg.get("schema_version") != 2:
        raise ValueError("unsupported workbench configuration schema")
    robots = cfg.get("robots") or {}
    robot_name = robot or cfg.get("default_robot")
    if robot_name not in robots:
        raise KeyError(f"unknown robot profile {robot_name!r}")
    robot_spec = robots[robot_name]

    sizes = cfg.get("table_sizes") or {}
    size_key = table_size or robot_spec.get("default_table_size") or cfg.get("default_table_size", "compact")
    if size_key not in sizes:
        raise KeyError(f"unknown table_size {size_key!r}")
    merged_table = {
        **cfg["table"],
        **{
            k: v
            for k, v in sizes[size_key].items()
            if k in ("center_xy", "size_xy", "height_m", "thickness_m", "leg_width_m", "rgba")
        },
        **(robot_spec.get("table_override") or {}),
    }

    base_xy = robot_spec["position_xy"]
    yaw_rad = float(robot_spec.get("yaw_rad", 0.0))
    t_world_base = make_transform(
        [float(base_xy[0]), float(base_xy[1]), float(merged_table["height_m"])],
        [math.cos(yaw_rad * 0.5), 0.0, 0.0, math.sin(yaw_rad * 0.5)],
    )

    cameras = {**(cfg.get("cameras") or {}), **(robot_spec.get("cameras_override") or {})}
    cam_key = str(camera).removeprefix("camera:")
    if cam_key not in cameras:
        raise KeyError(f"unknown camera {camera!r}; available: {sorted(cameras)}")
    cam_spec = cameras[cam_key]
    t_world_cam = camera_lookat_transform(cam_spec["position"], cam_spec["target"], cam_spec["up"])
    t_base_cam = invert_transform(t_world_base) @ t_world_cam

    return {
        "schema_version": 1,
        "frame": "base",
        "camera": f"camera:{cam_key}",
        "mount": "fixed",
        "convention": "opengl",
        "fovy_deg": float(cam_spec["fovy_deg"]),
        "transform_base_from_camera": t_base_cam.tolist(),
    }


def T_base_from_wrist(
    q_rad: Sequence[float] | np.ndarray | Mapping[str, float],
    *,
    robot: str | None = None,
    kinematics: SerialArmKinematics | None = None,
    frame: str = "base",
) -> np.ndarray:
    """Compute ``T_<frame>_from_wrist_camera`` via forward kinematics."""
    kin = kinematics or arm_kinematics_for(robot)
    if isinstance(q_rad, Mapping):
        q_arr = kin.q_dict_to_array(q_rad, unit="rad")
    else:
        q_arr = np.asarray(q_rad, dtype=np.float64).reshape(-1)
    return kin.wrist_camera_pose(q_arr, frame=frame)


def _coerce_scalar(val: Any, label: str) -> float:
    if isinstance(val, (bool, np.bool_)):
        raise ValueError(f"{label} must be a number, not bool")
    try:
        return float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be a valid number") from exc


def validate_robot_calibration(data: Mapping[str, Any]) -> dict[str, Any]:
    """Validate hardware ``.robot_calibration.json`` schema v1 strictly in ``frame='base'``."""
    if not isinstance(data, Mapping):
        raise ValueError("calibration payload must be a JSON object")
    _check_no_world_leakage(data, "calibration")
    schema_version = data.get("schema_version")
    if isinstance(schema_version, (bool, np.bool_)) or schema_version != 1:
        raise ValueError("calibration schema_version must equal 1")
    if data.get("frame") != "base":
        raise ValueError(f"calibration frame must be 'base', got {data.get('frame')!r}")
    cameras_raw = data.get("cameras")
    if not isinstance(cameras_raw, Mapping) or not cameras_raw:
        raise ValueError("calibration must define a non-empty 'cameras' mapping")

    validated_cameras: dict[str, dict[str, Any]] = {}
    for cam_name, entry in cameras_raw.items():
        if not isinstance(cam_name, str) or not cam_name.strip():
            raise ValueError("camera keys must be non-empty strings")
        if not isinstance(entry, Mapping):
            raise ValueError(f"camera {cam_name!r} entry must be an object")
        _check_no_world_leakage(entry, f"cameras[{cam_name!r}]")

        convention = str(entry.get("convention", "ros_optical"))
        if convention not in ("opengl", "ros_optical"):
            raise ValueError(f"camera {cam_name!r} has unsupported convention {convention!r}")

        width = entry.get("width")
        height = entry.get("height")
        if (
            not isinstance(width, (int, np.integer))
            or isinstance(width, (bool, np.bool_))
            or not isinstance(height, (int, np.integer))
            or isinstance(height, (bool, np.bool_))
            or int(width) <= 0
            or int(height) <= 0
        ):
            raise ValueError(f"camera {cam_name!r} must have positive integer width and height")

        norm_entry: dict[str, Any] = {
            "convention": convention,
            "width": int(width),
            "height": int(height),
        }

        has_fovy = "fovy_deg" in entry and entry["fovy_deg"] is not None
        has_fx_fy = "fx" in entry and "fy" in entry and entry["fx"] is not None and entry["fy"] is not None
        if not has_fovy and not has_fx_fy:
            raise ValueError(f"camera {cam_name!r} must specify fovy_deg or (fx, fy)")
        if has_fovy:
            fovy = _coerce_scalar(entry["fovy_deg"], f"camera {cam_name!r} fovy_deg")
            if not math.isfinite(fovy) or fovy <= 0.0 or fovy >= 180.0:
                raise ValueError(f"camera {cam_name!r} fovy_deg must be in (0, 180)")
            norm_entry["fovy_deg"] = fovy
        if has_fx_fy:
            fx = _coerce_scalar(entry["fx"], f"camera {cam_name!r} fx")
            fy = _coerce_scalar(entry["fy"], f"camera {cam_name!r} fy")
            if not (math.isfinite(fx) and math.isfinite(fy)) or fx <= 0.0 or fy <= 0.0:
                raise ValueError(f"camera {cam_name!r} fx and fy must be finite and positive")
            norm_entry["fx"] = fx
            norm_entry["fy"] = fy
            if "cx" in entry and entry["cx"] is not None:
                cx = _coerce_scalar(entry["cx"], f"camera {cam_name!r} cx")
                if not math.isfinite(cx):
                    raise ValueError(f"camera {cam_name!r} cx must be finite")
                norm_entry["cx"] = cx
            if "cy" in entry and entry["cy"] is not None:
                cy = _coerce_scalar(entry["cy"], f"camera {cam_name!r} cy")
                if not math.isfinite(cy):
                    raise ValueError(f"camera {cam_name!r} cy must be finite")
                norm_entry["cy"] = cy

        mount = entry.get("mount")
        if mount is None:
            mount = "wrist_link" if "transform_ee_from_camera" in entry else "fixed"
        if mount not in ("fixed", "wrist_link"):
            raise ValueError(f"camera {cam_name!r} mount must be 'fixed' or 'wrist_link'")
        norm_entry["mount"] = mount

        if mount == "fixed":
            if "transform_base_from_camera" not in entry:
                raise ValueError(f"camera {cam_name!r} (fixed) requires transform_base_from_camera")
            t = _validate_se3_matrix(entry["transform_base_from_camera"], f"{cam_name}.transform_base_from_camera")
            norm_entry["transform_base_from_camera"] = t.tolist()
        else:
            if "transform_ee_from_camera" not in entry:
                raise ValueError(f"camera {cam_name!r} (wrist_link) requires transform_ee_from_camera")
            t = _validate_se3_matrix(entry["transform_ee_from_camera"], f"{cam_name}.transform_ee_from_camera")
            norm_entry["transform_ee_from_camera"] = t.tolist()

        validated_cameras[cam_name] = norm_entry

    return {
        "schema_version": 1,
        "frame": "base",
        "cameras": validated_cameras,
    }


def load_robot_calibration(path: str | Path) -> dict[str, Any]:
    """Load and validate ``.robot_calibration.json`` from disk."""
    p = Path(path).expanduser().resolve()
    raw = json.loads(p.read_text(encoding="utf-8"))
    return validate_robot_calibration(raw)


def camera_transform_base_from_camera(
    camera: str,
    *,
    q_rad: Sequence[float] | np.ndarray | Mapping[str, float] | None = None,
    calibration: Mapping[str, Any] | str | Path | None = None,
    config_path: str | Path | None = None,
    assets_root: str | Path | None = None,
    robot: str | None = None,
    table_size: str | None = None,
    kinematics: SerialArmKinematics | None = None,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Resolve ``(T_base_from_camera, optics)`` strictly in ``frame='base'``."""
    norm_cam = str(camera)
    bare = norm_cam.removeprefix("camera:")
    kin = kinematics or arm_kinematics_for(robot)

    if calibration is not None:
        cal = (
            load_robot_calibration(calibration)
            if isinstance(calibration, (str, Path))
            else validate_robot_calibration(calibration)
        )
        cams = cal["cameras"]
        key = norm_cam if norm_cam in cams else (bare if bare in cams else f"camera:{bare}")
        if key not in cams:
            raise KeyError(f"camera {camera!r} missing from calibration")
        entry = cams[key]
        if entry["mount"] == "fixed":
            t_bc = np.asarray(entry["transform_base_from_camera"], dtype=np.float64)
        else:
            if q_rad is None:
                raise ValueError(f"q_rad is required for wrist-mounted camera {camera!r}")
            q_arr = kin.q_dict_to_array(q_rad, unit="rad") if isinstance(q_rad, Mapping) else np.asarray(q_rad, dtype=np.float64)
            t_ee_cam = np.asarray(entry["transform_ee_from_camera"], dtype=np.float64)
            t_bc = kin.fk(q_arr, frame="base") @ t_ee_cam
        optics = {k: v for k, v in entry.items() if k not in ("transform_base_from_camera", "transform_ee_from_camera")}
        optics["camera"] = f"camera:{bare}"
        optics["frame"] = "base"
        return t_bc, optics

    if bare in ("wrist", "wrist_cam", "wrist_camera"):
        if q_rad is None:
            raise ValueError(f"q_rad is required for wrist camera {camera!r}")
        t_bc = T_base_from_wrist(q_rad, robot=robot, kinematics=kin, frame="base")
        return t_bc, {
            "camera": f"camera:{bare}",
            "frame": "base",
            "mount": "wrist_link",
            "convention": "opengl",
            "fovy_deg": float(kin.WRIST_CAMERA_FOVY_DEG),
        }

    if bare in ("front", "front_camera") and isinstance(kin, LeKiwiArmKinematics):
        t_bc = kin.front_camera_pose(frame="base")
        return t_bc, {
            "camera": f"camera:{bare}",
            "frame": "base",
            "mount": "fixed",
            "convention": "opengl",
            "fovy_deg": float(kin.FRONT_CAMERA_FOVY_DEG),
        }

    wb = from_tabletop_workbench_config(
        config_path=config_path,
        assets_root=assets_root,
        robot=robot,
        table_size=table_size,
        camera=bare,
    )
    t_bc = np.asarray(wb["transform_base_from_camera"], dtype=np.float64)
    return t_bc, {
        "camera": wb["camera"],
        "frame": "base",
        "mount": "fixed",
        "convention": wb["convention"],
        "fovy_deg": float(wb["fovy_deg"]),
    }
