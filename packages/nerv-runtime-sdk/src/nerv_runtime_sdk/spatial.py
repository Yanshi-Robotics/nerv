"""3D-first Zero-ROS spatial, scene-graph volatility, and Real2Sim manifest contracts."""
from __future__ import annotations

from enum import StrEnum
import math
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .dof import (
    UINT64_MAX,
    CameraFrameMeta,
    CameraOpticalFrame,
    SensorBundle,
    _validate_finite_float,
    _validate_uint64_ns,
    normalize_quat_wxyz,
)

__all__ = [
    "UINT64_MAX",
    "CameraFrameMeta",
    "CameraOpticalFrame",
    "DEFAULT_TEMPORAL_TTL_S",
    "FORBIDDEN_REAL2SIM_INPUT_KINDS",
    "MetricFrameHeader",
    "OccupancyGrid3D",
    "PointCloud3D",
    "Pose3D",
    "Real2SimInputKind",
    "Real2SimMode",
    "Real2SimWorldManifest",
    "SceneObjectNode",
    "SensorBundle",
    "TemporalClass",
    "validate_real2sim_input_kind",
]


class Pose3D(BaseModel):
    """Metric 3D rigid pose in FLU frame (``+X`` forward, ``+Y`` left, ``+Z`` up) with ``wxyz`` quaternion."""

    model_config = ConfigDict(extra="forbid")

    frame_id: str = Field(default="base_link", min_length=1)
    convention: Literal["flu"] = "flu"
    position_m: tuple[float, float, float] = (0.0, 0.0, 0.0)
    orientation_wxyz: tuple[float, float, float, float] = (1.0, 0.0, 0.0, 0.0)

    @field_validator("position_m")
    @classmethod
    def _validate_position(cls, value: tuple[float, float, float]) -> tuple[float, float, float]:
        return (
            _validate_finite_float(value[0], "position_m[0]"),
            _validate_finite_float(value[1], "position_m[1]"),
            _validate_finite_float(value[2], "position_m[2]"),
        )

    @field_validator("orientation_wxyz", mode="before")
    @classmethod
    def _validate_quat(cls, value: Any) -> tuple[float, float, float, float]:
        return normalize_quat_wxyz(value)

    def to_matrix(self) -> np.ndarray:
        """Convert this FLU ``wxyz`` pose to a ``(4, 4)`` homogeneous SE(3) matrix."""
        w, x, y, z = self.orientation_wxyz
        mat = np.eye(4, dtype=np.float64)
        mat[0, 0] = 1.0 - 2.0 * (y * y + z * z)
        mat[0, 1] = 2.0 * (x * y - w * z)
        mat[0, 2] = 2.0 * (x * z + w * y)
        mat[1, 0] = 2.0 * (x * y + w * z)
        mat[1, 1] = 1.0 - 2.0 * (x * x + z * z)
        mat[1, 2] = 2.0 * (y * z - w * x)
        mat[2, 0] = 2.0 * (x * z - w * y)
        mat[2, 1] = 2.0 * (y * z + w * x)
        mat[2, 2] = 1.0 - 2.0 * (x * x + y * y)
        mat[0, 3], mat[1, 3], mat[2, 3] = self.position_m
        return mat


class MetricFrameHeader(BaseModel):
    """Robot-local metric spatial frame header anchored by a uint64 nanosecond clock."""

    model_config = ConfigDict(extra="forbid")

    frame_id: str = Field(min_length=1)
    timestamp_ns: int
    seq: int = Field(default=0, ge=0)
    clock_source: Literal["monotonic_raw", "sim_time"] = "sim_time"
    world_epoch: str = ""

    @field_validator("timestamp_ns", mode="before")
    @classmethod
    def _check_uint64_ts(cls, value: Any) -> int:
        return _validate_uint64_ns(value, "timestamp_ns")

    @field_validator("frame_id")
    @classmethod
    def _reject_gt_frame(cls, value: str) -> str:
        lower = value.strip().lower()
        if lower in {"world_gt", "simulator_gt", "/gt"} or lower.startswith("/gt/"):
            raise ValueError(f"Ground-truth frame_id is forbidden in MetricFrameHeader: {value!r}")
        return value


class PointCloud3D(BaseModel):
    """3D metric point cloud in FLU coordinates (inline or SHM-referenced)."""

    model_config = ConfigDict(extra="forbid")

    header: MetricFrameHeader
    sensor_id: str = Field(min_length=1)
    points_xyz_m: list[tuple[float, float, float]] = Field(default_factory=list)
    point_count: int | None = Field(default=None, ge=0)
    shm_key: str = ""
    has_rgb: bool = False
    has_intensity: bool = False
    min_range_m: float = Field(default=0.05, ge=0.0)
    max_range_m: float = Field(default=50.0, gt=0.0)

    @field_validator("points_xyz_m")
    @classmethod
    def _validate_points(
        cls, points: list[tuple[float, float, float]]
    ) -> list[tuple[float, float, float]]:
        out: list[tuple[float, float, float]] = []
        for idx, pt in enumerate(points):
            out.append(
                (
                    _validate_finite_float(pt[0], f"points_xyz_m[{idx}][0]"),
                    _validate_finite_float(pt[1], f"points_xyz_m[{idx}][1]"),
                    _validate_finite_float(pt[2], f"points_xyz_m[{idx}][2]"),
                )
            )
        return out

    @model_validator(mode="after")
    def _validate_cloud(self) -> PointCloud3D:
        if self.max_range_m <= self.min_range_m:
            raise ValueError("max_range_m must exceed min_range_m")
        if self.point_count is None:
            self.point_count = len(self.points_xyz_m)
        elif self.points_xyz_m and self.point_count != len(self.points_xyz_m):
            raise ValueError(
                f"point_count ({self.point_count}) must match inline points length ({len(self.points_xyz_m)})"
            )
        return self


class OccupancyGrid3D(BaseModel):
    """3D metric voxel occupancy grid in ``map_local`` FLU coordinates."""

    model_config = ConfigDict(extra="forbid")

    header: MetricFrameHeader
    resolution_m: float = Field(gt=0.0, le=1.0)
    origin: Pose3D = Field(default_factory=lambda: Pose3D(frame_id="map_local"))
    dimensions_xyz: tuple[int, int, int]
    occupied_voxels: list[tuple[int, int, int]] = Field(default_factory=list)
    log_odds_shm_key: str = ""

    @field_validator("resolution_m")
    @classmethod
    def _finite_res(cls, value: float) -> float:
        return _validate_finite_float(value, "resolution_m")

    @field_validator("dimensions_xyz", mode="before")
    @classmethod
    def _positive_dims(cls, dims: Any) -> tuple[int, int, int]:
        if isinstance(dims, (str, bytes)) or not isinstance(dims, (list, tuple)) or len(dims) != 3:
            raise ValueError("dimensions_xyz must be a 3-tuple of positive integers")
        out: list[int] = []
        for axis, dim in zip(("x", "y", "z"), dims, strict=True):
            if isinstance(dim, bool) or not isinstance(dim, int) or dim < 1:
                raise ValueError(f"dimensions_xyz.{axis} must be a positive integer >= 1")
            out.append(dim)
        return (out[0], out[1], out[2])

    @model_validator(mode="after")
    def _validate_voxels(self) -> OccupancyGrid3D:
        nx, ny, nz = self.dimensions_xyz
        for idx, (ix, iy, iz) in enumerate(self.occupied_voxels):
            if not (0 <= ix < nx and 0 <= iy < ny and 0 <= iz < nz):
                raise ValueError(
                    f"occupied_voxels[{idx}]={(ix, iy, iz)} out of bounds {self.dimensions_xyz}"
                )
        return self

    def is_in_bounds(self, voxel_ijk: tuple[int, int, int]) -> bool:
        ix, iy, iz = voxel_ijk
        nx, ny, nz = self.dimensions_xyz
        return 0 <= ix < nx and 0 <= iy < ny and 0 <= iz < nz

    def world_to_voxel(self, xyz_m: tuple[float, float, float]) -> tuple[int, int, int]:
        ox, oy, oz = self.origin.position_m
        res = self.resolution_m
        return (
            math.floor((xyz_m[0] - ox) / res),
            math.floor((xyz_m[1] - oy) / res),
            math.floor((xyz_m[2] - oz) / res),
        )


class TemporalClass(StrEnum):
    """Three-tier volatility classes governing L2 semantic scene-graph decay."""

    STATIC = "static"
    SEMI_STATIC = "semi_static"
    DYNAMIC_AGENT = "dynamic_agent"


DEFAULT_TEMPORAL_TTL_S: dict[TemporalClass, float | None] = {
    TemporalClass.STATIC: None,
    TemporalClass.SEMI_STATIC: 600.0,
    TemporalClass.DYNAMIC_AGENT: 8.0,
}


class SceneObjectNode(BaseModel):
    """Persistent L2 spatial-temporal entity node in robot-local coordinates."""

    model_config = ConfigDict(extra="forbid")

    entity_id: str = Field(min_length=1)
    class_label: str = Field(min_length=1)
    room_id: str = ""
    parent_entity_id: str | None = None
    temporal_class: TemporalClass = TemporalClass.SEMI_STATIC
    pose: Pose3D
    bbox_size_m: tuple[float, float, float]
    position_uncertainty_m: float = Field(default=0.02, ge=0.0)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    ttl_s: float | None = None
    first_seen_ts_ns: int
    last_seen_ts_ns: int
    miss_count: int = Field(default=0, ge=0)
    status: Literal["present", "stale", "missing_last_seen", "occluded"] = "present"
    state: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _apply_default_ttl(cls, data: Any) -> Any:
        if isinstance(data, dict) and "ttl_s" not in data:
            raw_tc = data.get("temporal_class", TemporalClass.SEMI_STATIC)
            tc = raw_tc if isinstance(raw_tc, TemporalClass) else TemporalClass(raw_tc)
            patched = dict(data)
            patched["ttl_s"] = DEFAULT_TEMPORAL_TTL_S[tc]
            return patched
        return data

    @field_validator("bbox_size_m")
    @classmethod
    def _positive_bbox(cls, value: tuple[float, float, float]) -> tuple[float, float, float]:
        out = tuple(_validate_finite_float(v, f"bbox_size_m[{i}]") for i, v in enumerate(value))
        if any(v <= 0.0 for v in out):
            raise ValueError("bbox_size_m dimensions must all be strictly positive")
        return (out[0], out[1], out[2])

    @field_validator("first_seen_ts_ns", "last_seen_ts_ns", mode="before")
    @classmethod
    def _valid_timestamps(cls, value: Any) -> int:
        return _validate_uint64_ns(value, "scene_node_ts_ns")

    @field_validator("ttl_s")
    @classmethod
    def _valid_ttl(cls, value: float | None) -> float | None:
        if value is None:
            return None
        v = _validate_finite_float(value, "ttl_s")
        if v <= 0.0:
            raise ValueError("ttl_s must be strictly positive when specified")
        return v

    @model_validator(mode="after")
    def _validate_temporal_invariants(self) -> SceneObjectNode:
        if self.last_seen_ts_ns < self.first_seen_ts_ns:
            raise ValueError("last_seen_ts_ns cannot precede first_seen_ts_ns")
        if self.temporal_class == TemporalClass.DYNAMIC_AGENT and self.ttl_s is None:
            raise ValueError("dynamic_agent nodes must declare a finite positive ttl_s")
        return self

    def age_s(self, now_ts_ns: int) -> float:
        now = _validate_uint64_ns(now_ts_ns, "now_ts_ns")
        if now < self.last_seen_ts_ns:
            raise ValueError("now_ts_ns cannot precede last_seen_ts_ns")
        return (now - self.last_seen_ts_ns) / 1e9

    def is_stale(self, now_ts_ns: int, *, max_misses: int = 2) -> bool:
        age = self.age_s(now_ts_ns)
        if self.status in ("stale", "missing_last_seen"):
            return True
        if self.miss_count >= max_misses:
            return True
        if self.ttl_s is None:
            return False
        return age > self.ttl_s


class Real2SimInputKind(StrEnum):
    """Supported mature 3D sensor pipelines for Real2Sim reconstruction (zero 2D LiDAR)."""

    IPHONE_LIDAR_ROOMPLAN = "iphone_lidar_roomplan"
    RGBD_2DGS_PGSR = "rgbd_2dgs_pgsr"
    LIDAR3D_FAST_LIVO2 = "lidar3d_fast_livo2"


FORBIDDEN_REAL2SIM_INPUT_KINDS: frozenset[str] = frozenset(
    {
        "lidar_2d",
        "2d_lidar",
        "lidar2d",
        "2dlidar",
        "rplidar",
        "rplidar_c1",
        "ld19",
        "laser_scan_2d",
        "single_line_lidar",
    }
)


def validate_real2sim_input_kind(value: str | Real2SimInputKind) -> Real2SimInputKind:
    """Validate that a Real2Sim input kind is a supported 3D sensor pipeline and reject 2D LiDAR."""
    if isinstance(value, Real2SimInputKind):
        return value
    if not isinstance(value, str):
        raise ValueError(f"Real2SimInputKind must be a string, got {type(value).__name__}")
    norm = value.strip().lower().replace("-", "_")
    if norm in FORBIDDEN_REAL2SIM_INPUT_KINDS or ("2d" in norm and "lidar" in norm):
        raise ValueError(
            f"2D LiDAR input kind {value!r} is explicitly rejected in Real2Sim; "
            f"use a mature 3D pipeline: {', '.join(k.value for k in Real2SimInputKind)}"
        )
    try:
        return Real2SimInputKind(norm)
    except ValueError as exc:
        raise ValueError(
            f"Unsupported Real2SimInputKind {value!r}; expected one of: "
            + ", ".join(k.value for k in Real2SimInputKind)
        ) from exc


class Real2SimMode(StrEnum):
    """Dual-track Real2Sim scene synthesis outputs."""

    TWIN = "twin"
    COUSINS = "cousins"


class Real2SimWorldManifest(BaseModel):
    """Pure-data Real2Sim World Pack manifest (zero Python scripts, mature 3D sensors only)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2] = 2
    world_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{1,63}$")
    input_kind: Real2SimInputKind
    mode: Real2SimMode
    source_sensor_hardware: str = Field(min_length=1)
    coordinate_frame: Literal["flu"] = "flu"
    pure_data_only: Literal[True] = True
    floor_area_m2: float = Field(gt=0.0)
    cousin_variant_count: int = Field(default=1, ge=1)
    spdx_license: str = Field(min_length=1)
    provenance_sha256: dict[str, str] = Field(default_factory=dict)
    created_at_ns: int

    @field_validator("input_kind", mode="before")
    @classmethod
    def _validate_3d_input(cls, value: Any) -> Real2SimInputKind:
        return validate_real2sim_input_kind(value)

    @field_validator("created_at_ns", mode="before")
    @classmethod
    def _valid_created_ts(cls, value: Any) -> int:
        return _validate_uint64_ns(value, "created_at_ns")

    @field_validator("floor_area_m2")
    @classmethod
    def _finite_area(cls, value: float) -> float:
        return _validate_finite_float(value, "floor_area_m2")

    @field_validator("provenance_sha256")
    @classmethod
    def _no_python_files(cls, mapping: dict[str, str]) -> dict[str, str]:
        for rel_path in mapping:
            if Path(rel_path).suffix.lower() in {".py", ".pyc", ".pyo"}:
                raise ValueError(f"Pure-Data World Pack forbids Python files: {rel_path!r}")
        return mapping

    @model_validator(mode="after")
    def _check_mode_variants(self) -> Real2SimWorldManifest:
        if self.mode == Real2SimMode.TWIN and self.cousin_variant_count != 1:
            raise ValueError("twin mode requires cousin_variant_count == 1")
        return self
