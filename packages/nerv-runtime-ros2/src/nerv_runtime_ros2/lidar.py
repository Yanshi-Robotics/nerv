"""Pure-NumPy planar LiDAR scan math and clearance summaries (zero MuJoCo dependency)."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Sequence

import numpy as np

DEFAULT_N_RAYS = 450
DEFAULT_RANGE_MIN_M = 0.02
DEFAULT_RANGE_MAX_M = 12.0
DEFAULT_LIDAR_SITE = "lidar_site"
DEFAULT_LIDAR_FRAME = "laser_frame"


@dataclass(frozen=True)
class LidarScan:
    stamp_s: float
    frame_id: str
    angle_min: float
    angle_max: float
    angle_increment: float
    range_min: float
    range_max: float
    ranges: np.ndarray


def _beam_angles(n: int, angle_min: float, angle_increment: float) -> np.ndarray:
    return float(angle_min) + np.arange(n, dtype=np.float64) * float(angle_increment)


def _valid_mask(ranges: np.ndarray, range_min: float, range_max: float) -> np.ndarray:
    return np.isfinite(ranges) & (ranges >= float(range_min)) & (ranges <= float(range_max))


def directional_clearance(
    ranges: Sequence[float] | np.ndarray,
    angle_min: float,
    angle_increment: float,
    range_min: float,
    range_max: float,
    direction_rad: float,
    half_cone_rad: float,
) -> float:
    """Return minimum valid obstacle distance (m) inside direction_rad +/- half_cone_rad, or +inf."""
    arr = np.asarray(ranges, dtype=np.float64)
    if arr.size == 0 or half_cone_rad <= 0.0:
        return math.inf
    angles = _beam_angles(arr.size, angle_min, angle_increment)
    diff = ((angles - float(direction_rad) + math.pi) % (2.0 * math.pi)) - math.pi
    mask = _valid_mask(arr, range_min, range_max) & (np.abs(diff) <= float(half_cone_rad))
    if not np.any(mask):
        return math.inf
    return float(np.min(arr[mask]))


def summarize_scan(
    ranges: Sequence[float] | np.ndarray,
    angle_min: float,
    angle_increment: float,
    range_min: float,
    range_max: float,
    *,
    cardinal_half_cone_deg: float = 30.0,
) -> dict[str, Any]:
    """Build a compact 12-sector (30 deg) and cardinal clearance summary for agent observations.

    Contains strictly sensor-derived clearances (zero world-frame truth keys).
    """
    arr = np.asarray(ranges, dtype=np.float64)
    total_rays = int(arr.size)
    if total_rays == 0:
        sectors = [{"center_deg": idx * 30, "min_m": None, "valid_rays": 0} for idx in range(12)]
        return {
            "total_rays": 0,
            "valid_rays": 0,
            "overall_min_m": None,
            "front_m": None,
            "left_m": None,
            "back_m": None,
            "right_m": None,
            "sectors_12": sectors,
        }

    angles = _beam_angles(total_rays, angle_min, angle_increment)
    valid = _valid_mask(arr, range_min, range_max)
    valid_count = int(np.sum(valid))
    overall_min = round(float(np.min(arr[valid])), 3) if valid_count > 0 else None

    # Normalize angles to [0, 2*pi) and bin into 12 x 30-deg sectors centered at 0, 30, ..., 330 deg.
    norm_deg = np.rad2deg(angles) % 360.0
    sector_idx = np.floor(((norm_deg + 15.0) % 360.0) / 30.0).astype(np.int32)
    sectors: list[dict[str, Any]] = []
    for idx in range(12):
        s_mask = valid & (sector_idx == idx)
        cnt = int(np.sum(s_mask))
        min_val = round(float(np.min(arr[s_mask])), 3) if cnt > 0 else None
        sectors.append({"center_deg": idx * 30, "min_m": min_val, "valid_rays": cnt})

    half_rad = math.radians(float(cardinal_half_cone_deg))

    def _cardinal(center_deg: float) -> float | None:
        val = directional_clearance(
            arr, angle_min, angle_increment, range_min, range_max, math.radians(center_deg), half_rad
        )
        return round(val, 3) if math.isfinite(val) else None

    return {
        "total_rays": total_rays,
        "valid_rays": valid_count,
        "overall_min_m": overall_min,
        "front_m": _cardinal(0.0),
        "left_m": _cardinal(90.0),
        "back_m": _cardinal(180.0),
        "right_m": _cardinal(270.0),
        "sectors_12": sectors,
    }
