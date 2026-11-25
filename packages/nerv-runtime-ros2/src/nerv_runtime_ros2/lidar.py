"""2D planar LiDAR raycaster (MuJoCo 12-arg mj_multiRay) and scan clearance math."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Sequence
import weakref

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


class LidarSimulator:
    """360-degree planar LiDAR raycaster over MuJoCo using 12-arg mj_multiRay."""

    def __init__(
        self,
        *,
        site_name: str = DEFAULT_LIDAR_SITE,
        n_rays: int = DEFAULT_N_RAYS,
        range_min_m: float = DEFAULT_RANGE_MIN_M,
        range_max_m: float = DEFAULT_RANGE_MAX_M,
        frame_id: str = DEFAULT_LIDAR_FRAME,
        include_arm_occlusion: bool = False,
        arm_root_body: str = "arm_base",
        noise_std_m: float = 0.0,
        seed: int | None = None,
    ) -> None:
        if n_rays < 4:
            raise ValueError("n_rays must be >= 4")
        if range_min_m <= 0 or range_max_m <= range_min_m:
            raise ValueError("Invalid LiDAR range bounds")
        if noise_std_m < 0 or not math.isfinite(noise_std_m):
            raise ValueError("noise_std_m must be finite and non-negative")
        self.site_name = str(site_name)
        self.n_rays = int(n_rays)
        self.range_min_m = float(range_min_m)
        self.range_max_m = float(range_max_m)
        self.frame_id = str(frame_id)
        self.include_arm_occlusion = bool(include_arm_occlusion)
        self.arm_root_body = str(arm_root_body)
        self.noise_std_m = float(noise_std_m)
        self._rng = np.random.default_rng(seed)

        self.angle_min = 0.0
        self.angle_increment = (2.0 * math.pi) / float(self.n_rays)
        self.angle_max = self.angle_min + (self.n_rays - 1) * self.angle_increment
        angles = np.linspace(0.0, 2.0 * math.pi, self.n_rays, endpoint=False, dtype=np.float64)
        self._local_dirs = np.stack(
            [np.cos(angles), np.sin(angles), np.zeros_like(angles)], axis=1
        )
        self._scene_geomgroup = np.array([0, 0, 0, 0, 1, 0], dtype=np.uint8)
        self._robot_geomgroup = np.array([0, 0, 0, 1, 0, 0], dtype=np.uint8)
        self._cached_model_ref: weakref.ReferenceType[Any] | None = None
        self._site_id: int = -1
        self._root_body_id: int = -1
        self._arm_body_ids: set[int] = set()

    def _bind_model(self, model: Any) -> None:
        import mujoco

        if self._cached_model_ref is not None and self._cached_model_ref() is model:
            return
        site_id = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_SITE, self.site_name)
        if site_id < 0:
            raise ValueError(f"LiDAR site {self.site_name!r} not found in MuJoCo model")
        self._site_id = int(site_id)
        self._root_body_id = int(model.body_rootid[model.site_bodyid[site_id]])
        arm_ids: set[int] = set()
        arm_bid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, self.arm_root_body)
        if arm_bid >= 0:
            for bid in range(model.nbody):
                cur = bid
                while cur > 0:
                    if cur == arm_bid:
                        arm_ids.add(bid)
                        break
                    cur = int(model.body_parentid[cur])
        self._arm_body_ids = arm_ids
        try:
            self._cached_model_ref = weakref.ref(model)
        except TypeError:
            self._cached_model_ref = None

    def scan(self, model: Any, data: Any) -> LidarScan:
        """Cast 360-deg horizontal rays from lidar_site and return a LidarScan."""
        import mujoco

        self._bind_model(model)
        origin = np.asarray(data.site_xpos[self._site_id], dtype=np.float64).copy()
        rot = np.asarray(data.site_xmat[self._site_id], dtype=np.float64).reshape(3, 3)
        world_dirs = np.ascontiguousarray((self._local_dirs @ rot.T), dtype=np.float64)
        vec = np.ascontiguousarray(world_dirs.reshape(-1), dtype=np.float64)

        geomid = np.full(self.n_rays, -1, dtype=np.int32)
        dist = np.full(self.n_rays, -1.0, dtype=np.float64)
        mujoco.mj_multiRay(
            model,
            data,
            origin,
            vec,
            self._scene_geomgroup,
            1,
            -1,
            geomid,
            dist,
            None,
            self.n_rays,
            self.range_max_m,
        )
        valid = (geomid >= 0) & (dist >= self.range_min_m) & (dist <= self.range_max_m)
        ranges = np.where(valid, dist, np.inf)

        if self.include_arm_occlusion and self._arm_body_ids:
            arm_geomid = np.full(self.n_rays, -1, dtype=np.int32)
            arm_dist = np.full(self.n_rays, -1.0, dtype=np.float64)
            mujoco.mj_multiRay(
                model,
                data,
                origin,
                vec,
                self._robot_geomgroup,
                1,
                self._root_body_id,
                arm_geomid,
                arm_dist,
                None,
                self.n_rays,
                self.range_max_m,
            )
            for idx in range(self.n_rays):
                gid = int(arm_geomid[idx])
                if gid >= 0 and int(model.geom_bodyid[gid]) in self._arm_body_ids:
                    d = float(arm_dist[idx])
                    if self.range_min_m <= d <= self.range_max_m and d < ranges[idx]:
                        ranges[idx] = d

        if self.noise_std_m > 0.0:
            finite = np.isfinite(ranges)
            if np.any(finite):
                noisy = ranges[finite] + self._rng.normal(0.0, self.noise_std_m, size=int(np.sum(finite)))
                ranges[finite] = np.clip(noisy, self.range_min_m, self.range_max_m)

        return LidarScan(
            stamp_s=float(data.time),
            frame_id=self.frame_id,
            angle_min=self.angle_min,
            angle_max=self.angle_max,
            angle_increment=self.angle_increment,
            range_min=self.range_min_m,
            range_max=self.range_max_m,
            ranges=ranges,
        )
