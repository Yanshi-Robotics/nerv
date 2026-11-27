"""2D planar LiDAR raycaster (MuJoCo 12-arg mj_multiRay)."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any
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
