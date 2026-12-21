"""Zero-ROS 3D-first L0/L1 Spatial Core: ICP odometry, SE(3) pose graph, 3D voxels, planner & RGB-D."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import heapq
import json
import math
from pathlib import Path
import re
import threading
from typing import Any, Literal

import numpy as np

try:
    from scipy.spatial import cKDTree as _SciPyCKDTree
except ImportError:  # pragma: no cover - pure-NumPy fallback when SciPy is absent
    _SciPyCKDTree = None

from nerv_runtime_sdk.dof import (
    CameraFrameMeta,
    CameraOpticalFrame,
    SensorBundle,
    normalize_quat_wxyz,
    opengl_to_opencv_extrinsics,
)
from nerv_runtime_sdk.spatial import (
    FORBIDDEN_REAL2SIM_INPUT_KINDS,
    MetricFrameHeader,
    OccupancyGrid3D,
    PointCloud3D,
    Pose3D,
)

# ---------------------------------------------------------------------------
# SE(3) Lie Group / Rodrigues Math Helpers (Pure NumPy, FLU + wxyz)
# ---------------------------------------------------------------------------


def _skew(v: np.ndarray) -> np.ndarray:
    vx, vy, vz = float(v[0]), float(v[1]), float(v[2])
    return np.array(
        [
            [0.0, -vz, vy],
            [vz, 0.0, -vx],
            [-vy, vx, 0.0],
        ],
        dtype=np.float64,
    )


def exp_so3(omega: np.ndarray) -> np.ndarray:
    """Rodrigues exponential map ``so(3) -> SO(3)``."""
    w = np.asarray(omega, dtype=np.float64).reshape(3)
    theta = float(np.linalg.norm(w))
    K = _skew(w)
    if theta < 1e-8:
        return np.eye(3, dtype=np.float64) + K + 0.5 * (K @ K)
    s = math.sin(theta) / theta
    c = (1.0 - math.cos(theta)) / (theta * theta)
    return np.eye(3, dtype=np.float64) + s * K + c * (K @ K)


def log_so3(R: np.ndarray) -> np.ndarray:
    """Logarithm map ``SO(3) -> so(3)`` returning axis-angle vector in ``R^3``."""
    mat = np.asarray(R, dtype=np.float64).reshape(3, 3)
    cos_theta = max(-1.0, min(1.0, 0.5 * (float(np.trace(mat)) - 1.0)))
    theta = math.acos(cos_theta)
    if theta < 1e-7:
        return 0.5 * np.array(
            [mat[2, 1] - mat[1, 2], mat[0, 2] - mat[2, 0], mat[1, 0] - mat[0, 1]],
            dtype=np.float64,
        )
    if math.pi - theta < 1e-5:
        # Near-pi rotation: extract axis stably from diagonal of (R + I) / 2.
        diag = np.maximum(0.0, 0.5 * (np.diag(mat) + 1.0))
        axis = np.sqrt(diag)
        if axis[0] >= axis[1] and axis[0] >= axis[2]:
            axis[1] = math.copysign(axis[1], mat[0, 1] + mat[1, 0])
            axis[2] = math.copysign(axis[2], mat[0, 2] + mat[2, 0])
        elif axis[1] >= axis[2]:
            axis[0] = math.copysign(axis[0], mat[0, 1] + mat[1, 0])
            axis[2] = math.copysign(axis[2], mat[1, 2] + mat[2, 1])
        else:
            axis[0] = math.copysign(axis[0], mat[0, 2] + mat[2, 0])
            axis[1] = math.copysign(axis[1], mat[1, 2] + mat[2, 1])
        norm = float(np.linalg.norm(axis))
        if norm > 1e-12:
            axis /= norm
        return theta * axis
    scale = theta / (2.0 * math.sin(theta))
    return scale * np.array(
        [mat[2, 1] - mat[1, 2], mat[0, 2] - mat[2, 0], mat[1, 0] - mat[0, 1]],
        dtype=np.float64,
    )


def exp_se3(xi: np.ndarray) -> np.ndarray:
    """Exponential map ``se(3) -> SE(3)`` with tangent vector ``[v(3), omega(3)]``."""
    vec = np.asarray(xi, dtype=np.float64).reshape(6)
    v = vec[:3]
    w = vec[3:]
    theta = float(np.linalg.norm(w))
    R = exp_so3(w)
    K = _skew(w)
    if theta < 1e-8:
        V = np.eye(3, dtype=np.float64) + 0.5 * K + (1.0 / 6.0) * (K @ K)
    else:
        a = (1.0 - math.cos(theta)) / (theta * theta)
        b = (theta - math.sin(theta)) / (theta * theta * theta)
        V = np.eye(3, dtype=np.float64) + a * K + b * (K @ K)
    T = np.eye(4, dtype=np.float64)
    T[:3, :3] = R
    T[:3, 3] = V @ v
    return T


def log_se3(T: np.ndarray) -> np.ndarray:
    """Logarithm map ``SE(3) -> se(3)`` returning ``[v(3), omega(3)]``."""
    mat = np.asarray(T, dtype=np.float64).reshape(4, 4)
    R = mat[:3, :3]
    t = mat[:3, 3]
    w = log_so3(R)
    theta = float(np.linalg.norm(w))
    K = _skew(w)
    if theta < 1e-7:
        V_inv = np.eye(3, dtype=np.float64) - 0.5 * K + (1.0 / 12.0) * (K @ K)
    else:
        half_theta = 0.5 * theta
        cot_half = math.cos(half_theta) / math.sin(half_theta)
        c = (1.0 - half_theta * cot_half) / (theta * theta)
        V_inv = np.eye(3, dtype=np.float64) - 0.5 * K + c * (K @ K)
    v = V_inv @ t
    return np.concatenate([v, w])


def invert_se3(T: np.ndarray) -> np.ndarray:
    """Exact rigid inverse of a ``(4, 4)`` SE(3) matrix."""
    mat = np.asarray(T, dtype=np.float64).reshape(4, 4)
    R_t = mat[:3, :3].T
    out = np.eye(4, dtype=np.float64)
    out[:3, :3] = R_t
    out[:3, 3] = -(R_t @ mat[:3, 3])
    return out


def rotation_matrix_to_quat_wxyz(R: np.ndarray) -> tuple[float, float, float, float]:
    """Convert a ``(3, 3)`` rotation matrix to a canonical unit ``(w, x, y, z)`` quaternion."""
    m = np.asarray(R, dtype=np.float64).reshape(3, 3)
    tr = float(m[0, 0] + m[1, 1] + m[2, 2])
    if tr > 0.0:
        s = 2.0 * math.sqrt(tr + 1.0)
        w = 0.25 * s
        x = (m[2, 1] - m[1, 2]) / s
        y = (m[0, 2] - m[2, 0]) / s
        z = (m[1, 0] - m[0, 1]) / s
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = 2.0 * math.sqrt(max(1e-12, 1.0 + m[0, 0] - m[1, 1] - m[2, 2]))
        w = (m[2, 1] - m[1, 2]) / s
        x = 0.25 * s
        y = (m[0, 1] + m[1, 0]) / s
        z = (m[0, 2] + m[2, 0]) / s
    elif m[1, 1] > m[2, 2]:
        s = 2.0 * math.sqrt(max(1e-12, 1.0 + m[1, 1] - m[0, 0] - m[2, 2]))
        w = (m[0, 2] - m[2, 0]) / s
        x = (m[0, 1] + m[1, 0]) / s
        y = 0.25 * s
        z = (m[1, 2] + m[2, 1]) / s
    else:
        s = 2.0 * math.sqrt(max(1e-12, 1.0 + m[2, 2] - m[0, 0] - m[1, 1]))
        w = (m[1, 0] - m[0, 1]) / s
        x = (m[0, 2] + m[2, 0]) / s
        y = (m[1, 2] + m[2, 1]) / s
        z = 0.25 * s
    return normalize_quat_wxyz((w, x, y, z), canonical_hemisphere=True)


def matrix_to_pose3d(T: np.ndarray, *, frame_id: str = "map_local") -> Pose3D:
    """Convert a ``(4, 4)`` SE(3) matrix into a validated FLU ``Pose3D``."""
    mat = np.asarray(T, dtype=np.float64).reshape(4, 4)
    return Pose3D(
        frame_id=frame_id,
        position_m=(float(mat[0, 3]), float(mat[1, 3]), float(mat[2, 3])),
        orientation_wxyz=rotation_matrix_to_quat_wxyz(mat[:3, :3]),
    )


_FORBIDDEN_2D_LIDAR_SUBSTRINGS: tuple[str, ...] = (
    "rplidar",
    "ydlidar",
    "hokuyo",
    "urg_04",
    "urg04",
    "slamtec",
    "ld19",
    "ld06",
    "planar_lidar",
    "laser_scan",
    "laserscan",
    "scan_2d",
    "2d_scan",
    "lidar_2d",
    "2d_lidar",
    "lidar2d",
    "2dlidar",
    "single_line",
    "sick_tim",
    "sick_lms",
    "flat_2d",
)


def _reject_2d_lidar_sensor_id(sensor_id: str) -> None:
    norm = re.sub(r"[^a-z0-9]+", "_", sensor_id.strip().lower()).strip("_")
    compact = norm.replace("_", "")
    if (
        norm in FORBIDDEN_REAL2SIM_INPUT_KINDS
        or any(tok in norm or tok.replace("_", "") in compact for tok in _FORBIDDEN_2D_LIDAR_SUBSTRINGS)
        or ("2d" in norm and ("lidar" in norm or "laser" in norm or "scan" in norm))
    ):
        raise ValueError(
            f"2D LiDAR sensor {sensor_id!r} is forbidden in the Zero-ROS 3D Spatial Core; "
            "provide a mature 3D LiDAR or calibrated 3D RGB-D point cloud."
        )


def _assert_genuine_3d_point_cloud(points: np.ndarray, *, min_points_for_check: int = 12) -> None:
    """Reject strictly flat or coplanar 2D planar scans masquerading as 3D point clouds."""
    if points.shape[0] < min_points_for_check:
        return
    z_span = float(np.ptp(points[:, 2]))
    if z_span < 0.03:
        raise ValueError(
            f"2D planar scan rejected (z_span={z_span:.4f} m < 0.03 m across {points.shape[0]} points); "
            "mature 3D point cloud required."
        )
    centered = points - np.mean(points, axis=0, keepdims=True)
    _u, _s, vt = np.linalg.svd(centered, full_matrices=False)
    out_of_plane_span = float(np.ptp(centered @ vt[-1]))
    if out_of_plane_span < 0.01:
        raise ValueError(
            f"Coplanar 2D planar scan rejected (out-of-plane span={out_of_plane_span:.4f} m < 0.01 m); "
            "mature 3D point cloud required."
        )


def _extract_points_3d(
    cloud: PointCloud3D | np.ndarray | Sequence[tuple[float, float, float]],
    *,
    enforce_3d_geometry: bool = False,
) -> np.ndarray:
    if isinstance(cloud, PointCloud3D):
        _reject_2d_lidar_sensor_id(cloud.sensor_id)
        if not cloud.points_xyz_m:
            return np.empty((0, 3), dtype=np.float64)
        arr = np.asarray(cloud.points_xyz_m, dtype=np.float64)
    else:
        arr = np.asarray(cloud, dtype=np.float64)
    if arr.size == 0:
        return np.empty((0, 3), dtype=np.float64)
    if arr.ndim != 2 or arr.shape[1] != 3:
        raise ValueError(f"3D point cloud must have shape (N, 3), got {arr.shape}")
    if not np.all(np.isfinite(arr)):
        arr = arr[np.all(np.isfinite(arr), axis=1)]
    if enforce_3d_geometry:
        _assert_genuine_3d_point_cloud(arr)
    return arr


def voxel_downsample_3d(points: np.ndarray, voxel_size_m: float) -> np.ndarray:
    """Deterministic 3D voxel centroid downsampling."""
    if points.shape[0] == 0 or voxel_size_m <= 0.0:
        return points.copy()
    keys = np.floor(points / float(voxel_size_m)).astype(np.int64)
    # Sort lexicographically by (ix, iy, iz) for fully deterministic centroid averaging.
    order = np.lexsort((keys[:, 2], keys[:, 1], keys[:, 0]))
    sorted_keys = keys[order]
    sorted_pts = points[order]
    diffs = np.any(sorted_keys[1:] != sorted_keys[:-1], axis=1)
    boundaries = np.concatenate(([0], np.flatnonzero(diffs) + 1, [len(sorted_pts)]))
    sums = np.add.reduceat(sorted_pts, boundaries[:-1], axis=0)
    counts = np.diff(boundaries)[:, None]
    return sums / counts


# ---------------------------------------------------------------------------
# L0 Component 1: KISS-ICP Style 3D Scan-Matching Odometry
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IcpRegistrationResult:
    """Result of one 3D ICP scan registration step."""

    transform_4x4: np.ndarray
    pose: Pose3D
    rmse_m: float
    inlier_count: int
    iterations: int
    converged: bool
    adaptive_threshold_m: float


def _weighted_kabsch_se3(src: np.ndarray, dst: np.ndarray, weights: np.ndarray) -> np.ndarray:
    """Closed-form weighted Procrustes SE(3) minimizing ``sum w_i ||R src_i + t - dst_i||^2``."""
    w_sum = float(np.sum(weights))
    if w_sum <= 1e-12:
        return np.eye(4, dtype=np.float64)
    w_norm = weights / w_sum
    src_mean = np.sum(src * w_norm[:, None], axis=0)
    dst_mean = np.sum(dst * w_norm[:, None], axis=0)
    P = src - src_mean
    Q = dst - dst_mean
    H = (P * w_norm[:, None]).T @ Q
    U, _S, Vt = np.linalg.svd(H)
    R = Vt.T @ U.T
    if np.linalg.det(R) < 0.0:
        Vt[-1, :] *= -1.0
        R = Vt.T @ U.T
    t = dst_mean - R @ src_mean
    T = np.eye(4, dtype=np.float64)
    T[:3, :3] = R
    T[:3, 3] = t
    return T


def _nearest_neighbors_chunked(
    query: np.ndarray,
    target: np.ndarray,
    chunk_size: int = 512,
    *,
    kdtree: Any | None = None,
    use_kdtree: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
    """Exact nearest neighbors accelerated by ``scipy.spatial.cKDTree`` with pure-NumPy fallback."""
    n_q = query.shape[0]
    if n_q == 0:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
    if kdtree is not None:
        dists, idx = kdtree.query(query, k=1)
        return np.atleast_1d(idx).astype(np.int64, copy=False), np.atleast_1d(dists).astype(np.float64, copy=False)
    if use_kdtree and _SciPyCKDTree is not None and target.shape[0] >= 16 and n_q >= 16:
        tree = _SciPyCKDTree(target)
        dists, idx = tree.query(query, k=1)
        return np.atleast_1d(idx).astype(np.int64, copy=False), np.atleast_1d(dists).astype(np.float64, copy=False)

    best_idx = np.empty(n_q, dtype=np.int64)
    best_dist_sq = np.empty(n_q, dtype=np.float64)
    tgt_sq = np.sum(target * target, axis=1)[None, :]
    for start in range(0, n_q, chunk_size):
        end = min(n_q, start + chunk_size)
        q_blk = query[start:end]
        q_sq = np.sum(q_blk * q_blk, axis=1)[:, None]
        d2 = np.maximum(0.0, q_sq + tgt_sq - 2.0 * (q_blk @ target.T))
        idx = np.argmin(d2, axis=1)
        best_idx[start:end] = idx
        best_dist_sq[start:end] = d2[np.arange(end - start), idx]
    return best_idx, np.sqrt(best_dist_sq)


class KissIcp3DOdometry:
    """KISS-ICP style 3D point-cloud odometry with adaptive threshold & Geman-McClure robustness."""

    def __init__(
        self,
        *,
        voxel_size_m: float = 0.06,
        initial_threshold_m: float = 0.80,
        min_threshold_m: float = 0.12,
        max_threshold_m: float = 1.50,
        max_iterations: int = 40,
        convergence_tol: float = 1e-5,
        max_local_map_points: int = 4000,
        min_range_m: float = 0.10,
        max_range_m: float = 30.0,
    ) -> None:
        self._voxel_size_m = float(voxel_size_m)
        self._initial_threshold_m = float(initial_threshold_m)
        self._min_threshold_m = float(min_threshold_m)
        self._max_threshold_m = float(max_threshold_m)
        self._max_iterations = int(max_iterations)
        self._convergence_tol = float(convergence_tol)
        self._max_local_map_points = int(max_local_map_points)
        self._min_range_m = float(min_range_m)
        self._max_range_m = float(max_range_m)

        self._pose_map_from_base: np.ndarray = np.eye(4, dtype=np.float64)
        self._last_delta: np.ndarray = np.eye(4, dtype=np.float64)
        self._local_map: np.ndarray = np.empty((0, 3), dtype=np.float64)
        self._model_deviation_sq_sum: float = 0.0
        self._model_deviation_count: int = 0
        self._frame_count: int = 0

    @property
    def pose_matrix(self) -> np.ndarray:
        return self._pose_map_from_base.copy()

    @property
    def pose(self) -> Pose3D:
        return matrix_to_pose3d(self._pose_map_from_base, frame_id="map_local")

    @property
    def adaptive_threshold_m(self) -> float:
        if self._model_deviation_count == 0:
            return self._initial_threshold_m
        sigma = math.sqrt(self._model_deviation_sq_sum / self._model_deviation_count)
        return max(self._min_threshold_m, min(self._max_threshold_m, 3.0 * sigma))

    def _preprocess(self, raw_points: np.ndarray) -> np.ndarray:
        if raw_points.shape[0] == 0:
            return raw_points
        dists = np.linalg.norm(raw_points, axis=1)
        mask = (dists >= self._min_range_m) & (dists <= self._max_range_m)
        filtered = raw_points[mask]
        if filtered.shape[0] == 0:
            return filtered
        return voxel_downsample_3d(filtered, self._voxel_size_m)

    def register_scan(
        self,
        source_points: PointCloud3D | np.ndarray | Sequence[tuple[float, float, float]],
        target_points: PointCloud3D | np.ndarray | Sequence[tuple[float, float, float]],
        *,
        initial_guess: np.ndarray | None = None,
        correspondence_threshold_m: float | None = None,
        downsample: bool = True,
    ) -> IcpRegistrationResult:
        """Align ``source_points`` into ``target_points`` frame via robust Geman-McClure 3D ICP."""
        src_raw = _extract_points_3d(source_points, enforce_3d_geometry=True)
        tgt_raw = _extract_points_3d(target_points, enforce_3d_geometry=True)
        src = voxel_downsample_3d(src_raw, self._voxel_size_m) if downsample else src_raw
        tgt = voxel_downsample_3d(tgt_raw, self._voxel_size_m) if downsample else tgt_raw

        T = np.eye(4, dtype=np.float64) if initial_guess is None else np.asarray(initial_guess, dtype=np.float64).copy()
        thresh = self.adaptive_threshold_m if correspondence_threshold_m is None else float(correspondence_threshold_m)
        if src.shape[0] < 3 or tgt.shape[0] < 3:
            return IcpRegistrationResult(
                transform_4x4=T,
                pose=matrix_to_pose3d(T, frame_id="map_local"),
                rmse_m=0.0,
                inlier_count=0,
                iterations=0,
                converged=False,
                adaptive_threshold_m=thresh,
            )

        # Kernel scale tau for Geman-McClure downweighting of dynamic outliers.
        kernel_sigma = max(0.05, thresh / 3.0)
        converged = False
        rmse = float("inf")
        inlier_count = 0
        iters = 0

        tgt_tree = _SciPyCKDTree(tgt) if (_SciPyCKDTree is not None and tgt.shape[0] >= 16) else None

        for it in range(1, self._max_iterations + 1):
            iters = it
            transformed = (src @ T[:3, :3].T) + T[:3, 3]
            nn_idx, dists = _nearest_neighbors_chunked(transformed, tgt, kdtree=tgt_tree)
            inlier_mask = dists <= thresh
            inlier_count = int(np.sum(inlier_mask))
            if inlier_count < 3:
                break

            q_in = transformed[inlier_mask]
            p_in = tgt[nn_idx[inlier_mask]]
            r_in = dists[inlier_mask]

            # Geman-McClure robust weights: suppresses moving objects / outlier points cleanly.
            tau_sq = kernel_sigma * kernel_sigma
            weights = (tau_sq / (tau_sq + r_in * r_in)) ** 2
            delta_T = _weighted_kabsch_se3(q_in, p_in, weights)
            T = delta_T @ T

            step_vec = log_se3(delta_T)
            step_norm = float(np.linalg.norm(step_vec))
            # Weighted RMSE across inliers (or unweighted median-trimmed RMSE).
            updated = (src[inlier_mask] @ T[:3, :3].T) + T[:3, 3]
            res_after = np.linalg.norm(updated - p_in, axis=1)
            rmse = float(math.sqrt(float(np.sum(weights * res_after * res_after) / max(1e-12, float(np.sum(weights))))))
            if step_norm < self._convergence_tol:
                converged = True
                break

        if not math.isfinite(rmse):
            rmse = 0.0
        return IcpRegistrationResult(
            transform_4x4=T,
            pose=matrix_to_pose3d(T, frame_id="map_local"),
            rmse_m=rmse,
            inlier_count=inlier_count,
            iterations=iters,
            converged=converged,
            adaptive_threshold_m=thresh,
        )

    def process_cloud(
        self,
        cloud: PointCloud3D | np.ndarray | Sequence[tuple[float, float, float]],
    ) -> IcpRegistrationResult:
        """Register an incoming 3D scan against the rolling local map and update odometry."""
        pts = self._preprocess(_extract_points_3d(cloud, enforce_3d_geometry=True))
        if self._frame_count == 0 or self._local_map.shape[0] < 3:
            self._local_map = pts.copy()
            self._frame_count += 1
            return IcpRegistrationResult(
                transform_4x4=self._pose_map_from_base.copy(),
                pose=self.pose,
                rmse_m=0.0,
                inlier_count=int(pts.shape[0]),
                iterations=0,
                converged=True,
                adaptive_threshold_m=self.adaptive_threshold_m,
            )

        pred_pose = self._pose_map_from_base @ self._last_delta
        result = self.register_scan(
            pts,
            self._local_map,
            initial_guess=pred_pose,
            correspondence_threshold_m=self.adaptive_threshold_m,
            downsample=False,
        )
        # Update KISS-ICP adaptive motion deviation estimate.
        dev_T = invert_se3(pred_pose) @ result.transform_4x4
        dev_t = float(np.linalg.norm(dev_T[:3, 3]))
        dev_r = float(np.linalg.norm(log_so3(dev_T[:3, :3])))
        dev = dev_t + 0.5 * dev_r
        if dev > 1e-4:
            self._model_deviation_sq_sum += dev * dev
            self._model_deviation_count += 1

        self._last_delta = invert_se3(self._pose_map_from_base) @ result.transform_4x4
        self._pose_map_from_base = result.transform_4x4.copy()
        self._frame_count += 1

        # Merge registered scan into bounded voxel local map.
        if pts.shape[0] > 0:
            world_pts = (pts @ self._pose_map_from_base[:3, :3].T) + self._pose_map_from_base[:3, 3]
            merged = np.vstack([self._local_map, world_pts]) if self._local_map.shape[0] > 0 else world_pts
            merged = voxel_downsample_3d(merged, self._voxel_size_m)
            if merged.shape[0] > self._max_local_map_points:
                # Keep points closest to current robot position.
                d2 = np.sum((merged - self._pose_map_from_base[:3, 3]) ** 2, axis=1)
                keep = np.argpartition(d2, self._max_local_map_points)[: self._max_local_map_points]
                merged = merged[keep]
            self._local_map = merged

        return result


# ---------------------------------------------------------------------------
# L0 Component 2: 3D SE(3) Pose-Graph Optimizer (Lie-Algebra LM Relaxation)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PoseGraphEdge3D:
    """Relative SE(3) constraint between keyframe ``i`` and keyframe ``j``."""

    i: int
    j: int
    measurement_T_ij: np.ndarray
    information_diag: tuple[float, float, float, float, float, float] = (100.0, 100.0, 100.0, 200.0, 200.0, 200.0)
    is_loop_closure: bool = False


@dataclass(frozen=True, slots=True)
class PoseGraphOptimizationResult:
    """Before/after error diagnostics from 3D SE(3) pose-graph relaxation."""

    initial_error: float
    final_error: float
    iterations: int
    converged: bool
    poses_by_id: dict[int, Pose3D]


class PoseGraph3D:
    """3D SE(3) pose graph with Lie-algebra Levenberg-Marquardt loop-closure relaxation."""

    def __init__(self) -> None:
        self._nodes: dict[int, np.ndarray] = {}
        self._edges: list[PoseGraphEdge3D] = []

    def add_node(self, node_id: int, pose: Pose3D | np.ndarray) -> None:
        T = pose.to_matrix() if isinstance(pose, Pose3D) else np.asarray(pose, dtype=np.float64).reshape(4, 4).copy()
        self._nodes[int(node_id)] = T

    def add_edge(
        self,
        i: int,
        j: int,
        measurement_T_ij: Pose3D | np.ndarray,
        *,
        information_diag: tuple[float, float, float, float, float, float] = (100.0, 100.0, 100.0, 200.0, 200.0, 200.0),
        is_loop_closure: bool = False,
    ) -> None:
        if i not in self._nodes or j not in self._nodes:
            raise KeyError(f"Both nodes ({i}, {j}) must be added before adding an edge")
        if i == j:
            raise ValueError("Self-loop pose graph edge is invalid")
        T_ij = (
            measurement_T_ij.to_matrix()
            if isinstance(measurement_T_ij, Pose3D)
            else np.asarray(measurement_T_ij, dtype=np.float64).reshape(4, 4).copy()
        )
        self._edges.append(
            PoseGraphEdge3D(
                i=int(i),
                j=int(j),
                measurement_T_ij=T_ij,
                information_diag=information_diag,
                is_loop_closure=bool(is_loop_closure),
            )
        )

    def get_pose(self, node_id: int) -> Pose3D:
        return matrix_to_pose3d(self._nodes[int(node_id)], frame_id="map_local")

    @staticmethod
    def _edge_residual(T_i: np.ndarray, T_j: np.ndarray, T_ij: np.ndarray) -> np.ndarray:
        err_T = invert_se3(T_ij) @ invert_se3(T_i) @ T_j
        return log_se3(err_T)

    def total_error(self, poses: Mapping[int, np.ndarray] | None = None) -> float:
        p = self._nodes if poses is None else poses
        total = 0.0
        for edge in self._edges:
            e = self._edge_residual(p[edge.i], p[edge.j], edge.measurement_T_ij)
            w = np.asarray(edge.information_diag, dtype=np.float64)
            total += float(np.sum(w * e * e))
        return total

    def optimize(
        self,
        *,
        max_iterations: int = 30,
        damping: float = 1e-4,
        tol: float = 1e-7,
        anchor_node_id: int | None = None,
    ) -> PoseGraphOptimizationResult:
        """Relax all non-anchored keyframes via Lie-algebra Levenberg-Marquardt."""
        node_ids = sorted(self._nodes.keys())
        if len(node_ids) <= 1 or not self._edges:
            err = self.total_error()
            return PoseGraphOptimizationResult(
                initial_error=err,
                final_error=err,
                iterations=0,
                converged=True,
                poses_by_id={nid: matrix_to_pose3d(T) for nid, T in self._nodes.items()},
            )

        anchor = node_ids[0] if anchor_node_id is None else int(anchor_node_id)
        if anchor not in self._nodes:
            raise KeyError(f"anchor_node_id {anchor} not present in pose graph")
        free_ids = [nid for nid in node_ids if nid != anchor]
        idx_map = {nid: idx for idx, nid in enumerate(free_ids)}
        dim = 6 * len(free_ids)

        initial_error = self.total_error()
        current_error = initial_error
        lam = float(damping)
        eps = 1e-6
        converged = False
        iters = 0

        for it in range(1, max_iterations + 1):
            iters = it
            H = np.zeros((dim, dim), dtype=np.float64)
            b = np.zeros(dim, dtype=np.float64)

            for edge in self._edges:
                T_i = self._nodes[edge.i]
                T_j = self._nodes[edge.j]
                e0 = self._edge_residual(T_i, T_j, edge.measurement_T_ij)
                W = np.diag(np.asarray(edge.information_diag, dtype=np.float64))

                Ji: np.ndarray | None = None
                Jj: np.ndarray | None = None
                if edge.i in idx_map:
                    Ji = np.zeros((6, 6), dtype=np.float64)
                    for k in range(6):
                        step = np.zeros(6, dtype=np.float64)
                        step[k] = eps
                        e_plus = self._edge_residual(T_i @ exp_se3(step), T_j, edge.measurement_T_ij)
                        e_minus = self._edge_residual(T_i @ exp_se3(-step), T_j, edge.measurement_T_ij)
                        Ji[:, k] = (e_plus - e_minus) / (2.0 * eps)
                if edge.j in idx_map:
                    Jj = np.zeros((6, 6), dtype=np.float64)
                    for k in range(6):
                        step = np.zeros(6, dtype=np.float64)
                        step[k] = eps
                        e_plus = self._edge_residual(T_i, T_j @ exp_se3(step), edge.measurement_T_ij)
                        e_minus = self._edge_residual(T_i, T_j @ exp_se3(-step), edge.measurement_T_ij)
                        Jj[:, k] = (e_plus - e_minus) / (2.0 * eps)

                if Ji is not None:
                    si = 6 * idx_map[edge.i]
                    H[si : si + 6, si : si + 6] += Ji.T @ W @ Ji
                    b[si : si + 6] += Ji.T @ W @ e0
                if Jj is not None:
                    sj = 6 * idx_map[edge.j]
                    H[sj : sj + 6, sj : sj + 6] += Jj.T @ W @ Jj
                    b[sj : sj + 6] += Jj.T @ W @ e0
                if Ji is not None and Jj is not None:
                    si = 6 * idx_map[edge.i]
                    sj = 6 * idx_map[edge.j]
                    cross = Ji.T @ W @ Jj
                    H[si : si + 6, sj : sj + 6] += cross
                    H[sj : sj + 6, si : si + 6] += cross.T

            diag_scale = np.maximum(1.0, np.diag(H))
            accepted = False
            step_norm = 0.0
            for _ in range(8):
                H_damped = H + np.diag(lam * diag_scale)
                try:
                    dx = -np.linalg.solve(H_damped, b)
                except np.linalg.LinAlgError:
                    lam *= 10.0
                    continue
                cand = {nid: T.copy() for nid, T in self._nodes.items()}
                for nid, pos_idx in idx_map.items():
                    cand[nid] = cand[nid] @ exp_se3(dx[6 * pos_idx : 6 * pos_idx + 6])
                cand_err = self.total_error(cand)
                if cand_err <= current_error + 1e-12:
                    self._nodes = cand
                    step_norm = float(np.linalg.norm(dx))
                    current_error = cand_err
                    lam = max(1e-9, lam * 0.3)
                    accepted = True
                    break
                lam *= 5.0

            if not accepted or step_norm < tol or current_error < tol * tol:
                converged = True
                break

        return PoseGraphOptimizationResult(
            initial_error=initial_error,
            final_error=current_error,
            iterations=iters,
            converged=converged,
            poses_by_id={nid: matrix_to_pose3d(T) for nid, T in self._nodes.items()},
        )


# ---------------------------------------------------------------------------
# L0 Component 3: 3D Volumetric Log-Odds Occupancy Grid
# ---------------------------------------------------------------------------


class VoxelOccupancyMap3D:
    """3D log-odds volumetric occupancy map with 3D ray-carving and 2.5D clearance projection."""

    def __init__(
        self,
        *,
        origin_xyz_m: tuple[float, float, float] = (-5.0, -5.0, 0.0),
        dimensions_xyz: tuple[int, int, int] = (200, 200, 50),
        resolution_m: float = 0.05,
        log_odds_hit: float = 0.85,
        log_odds_miss: float = -0.40,
        log_odds_min: float = -2.0,
        log_odds_max: float = 3.5,
        occupied_threshold: float = 0.5,
    ) -> None:
        if resolution_m <= 0.0 or resolution_m > 1.0:
            raise ValueError(f"resolution_m must be in (0, 1], got {resolution_m!r}")
        nx, ny, nz = (int(dimensions_xyz[0]), int(dimensions_xyz[1]), int(dimensions_xyz[2]))
        if nx < 1 or ny < 1 or nz < 1:
            raise ValueError(f"dimensions_xyz must be positive, got {dimensions_xyz!r}")
        self._origin = np.asarray(origin_xyz_m, dtype=np.float64).reshape(3)
        self._dims = (nx, ny, nz)
        self._resolution = float(resolution_m)
        self._l_hit = float(log_odds_hit)
        self._l_miss = float(log_odds_miss)
        self._l_min = float(log_odds_min)
        self._l_max = float(log_odds_max)
        self._l_thresh = float(occupied_threshold)
        self._grid = np.zeros((nx, ny, nz), dtype=np.float32)

    @property
    def origin_xyz_m(self) -> tuple[float, float, float]:
        return (float(self._origin[0]), float(self._origin[1]), float(self._origin[2]))

    @property
    def dimensions_xyz(self) -> tuple[int, int, int]:
        return self._dims

    @property
    def resolution_m(self) -> float:
        return self._resolution

    def world_to_voxel(self, xyz_m: tuple[float, float, float] | np.ndarray) -> tuple[int, int, int]:
        pt = np.asarray(xyz_m, dtype=np.float64)
        idx = np.floor((pt - self._origin) / self._resolution).astype(np.int64)
        return (int(idx[0]), int(idx[1]), int(idx[2]))

    def voxel_center_world(self, ijk: tuple[int, int, int]) -> tuple[float, float, float]:
        return (
            float(self._origin[0] + (ijk[0] + 0.5) * self._resolution),
            float(self._origin[1] + (ijk[1] + 0.5) * self._resolution),
            float(self._origin[2] + (ijk[2] + 0.5) * self._resolution),
        )

    def set_box_occupied(
        self,
        min_xyz_m: tuple[float, float, float],
        max_xyz_m: tuple[float, float, float],
        *,
        log_odds: float | None = None,
    ) -> int:
        """Mark an axis-aligned 3D metric box as occupied (for walls, doorways, furniture)."""
        lo = np.floor((np.asarray(min_xyz_m, dtype=np.float64) - self._origin) / self._resolution).astype(np.int64)
        hi = np.ceil((np.asarray(max_xyz_m, dtype=np.float64) - self._origin) / self._resolution).astype(np.int64)
        nx, ny, nz = self._dims
        x0, x1 = max(0, int(lo[0])), min(nx, int(hi[0]))
        y0, y1 = max(0, int(lo[1])), min(ny, int(hi[1]))
        z0, z1 = max(0, int(lo[2])), min(nz, int(hi[2]))
        if x1 <= x0 or y1 <= y0 or z1 <= z0:
            return 0
        val = self._l_max if log_odds is None else float(log_odds)
        self._grid[x0:x1, y0:y1, z0:z1] = np.clip(val, self._l_min, self._l_max)
        return (x1 - x0) * (y1 - y0) * (z1 - z0)

    def integrate_point_cloud(
        self,
        cloud: PointCloud3D | np.ndarray | Sequence[tuple[float, float, float]],
        sensor_pose_map: Pose3D | np.ndarray,
        *,
        ray_carve: bool = True,
        max_carve_rays: int = 512,
    ) -> dict[str, int]:
        """Transform a 3D point cloud into ``map_local``, carve free space, and update hit log-odds."""
        pts_sensor = _extract_points_3d(cloud)
        if pts_sensor.shape[0] == 0:
            return {"hits": 0, "carved": 0}
        T = sensor_pose_map.to_matrix() if isinstance(sensor_pose_map, Pose3D) else np.asarray(sensor_pose_map, dtype=np.float64)
        origin_world = T[:3, 3]
        pts_world = (pts_sensor @ T[:3, :3].T) + origin_world

        nx, ny, nz = self._dims
        res = self._resolution
        hit_ijk = np.floor((pts_world - self._origin) / res).astype(np.int64)
        in_bounds = (
            (hit_ijk[:, 0] >= 0) & (hit_ijk[:, 0] < nx)
            & (hit_ijk[:, 1] >= 0) & (hit_ijk[:, 1] < ny)
            & (hit_ijk[:, 2] >= 0) & (hit_ijk[:, 2] < nz)
        )
        valid_hits = hit_ijk[in_bounds]
        valid_world = pts_world[in_bounds]

        carved_count = 0
        if ray_carve and valid_world.shape[0] > 0:
            step = max(1, valid_world.shape[0] // max(1, max_carve_rays))
            ray_targets = valid_world[::step]
            ray_hit_ijk = valid_hits[::step]
            for target_pt, h_ijk in zip(ray_targets, ray_hit_ijk, strict=True):
                vec = target_pt - origin_world
                dist = float(np.linalg.norm(vec))
                n_steps = int(dist / res)
                if n_steps <= 1:
                    continue
                t_vals = np.linspace(0.0, 1.0 - (res / max(dist, res)), n_steps, endpoint=False)
                samples = origin_world[None, :] + t_vals[:, None] * vec[None, :]
                c_ijk = np.floor((samples - self._origin) / res).astype(np.int64)
                c_ok = (
                    (c_ijk[:, 0] >= 0) & (c_ijk[:, 0] < nx)
                    & (c_ijk[:, 1] >= 0) & (c_ijk[:, 1] < ny)
                    & (c_ijk[:, 2] >= 0) & (c_ijk[:, 2] < nz)
                    & ~((c_ijk[:, 0] == h_ijk[0]) & (c_ijk[:, 1] == h_ijk[1]) & (c_ijk[:, 2] == h_ijk[2]))
                )
                c_valid = c_ijk[c_ok]
                if c_valid.shape[0] > 0:
                    uniq = np.unique(c_valid, axis=0)
                    self._grid[uniq[:, 0], uniq[:, 1], uniq[:, 2]] = np.maximum(
                        self._l_min,
                        self._grid[uniq[:, 0], uniq[:, 1], uniq[:, 2]] + self._l_miss,
                    )
                    carved_count += int(uniq.shape[0])

        hit_count = 0
        if valid_hits.shape[0] > 0:
            uniq_hits = np.unique(valid_hits, axis=0)
            self._grid[uniq_hits[:, 0], uniq_hits[:, 1], uniq_hits[:, 2]] = np.minimum(
                self._l_max,
                self._grid[uniq_hits[:, 0], uniq_hits[:, 1], uniq_hits[:, 2]] + self._l_hit,
            )
            hit_count = int(uniq_hits.shape[0])

        return {"hits": hit_count, "carved": carved_count}

    def occupied_indices(self) -> np.ndarray:
        """Return ``(K, 3)`` integer voxel indices exceeding the occupancy log-odds threshold."""
        return np.argwhere(self._grid >= self._l_thresh)

    def to_occupancy_grid_3d(self, header: MetricFrameHeader) -> OccupancyGrid3D:
        """Export current occupied voxels into the frozen ``nerv_runtime_sdk.spatial.OccupancyGrid3D``."""
        occ = self.occupied_indices()
        occ_list = [(int(r[0]), int(r[1]), int(r[2])) for r in occ]
        return OccupancyGrid3D(
            header=header,
            resolution_m=self._resolution,
            origin=Pose3D(frame_id=header.frame_id, position_m=self.origin_xyz_m),
            dimensions_xyz=self._dims,
            occupied_voxels=occ_list,
        )

    def project_2d_obstacle_mask(self, *, z_min_m: float = 0.05, z_max_m: float = 1.75) -> np.ndarray:
        """Project the 3D vertical robot-height envelope ``[z_min_m, z_max_m]`` onto a 2D boolean grid."""
        nz = self._dims[2]
        iz0 = max(0, int(math.floor((z_min_m - float(self._origin[2])) / self._resolution)))
        iz1 = min(nz, int(math.ceil((z_max_m - float(self._origin[2])) / self._resolution)))
        if iz1 <= iz0:
            return np.zeros((self._dims[0], self._dims[1]), dtype=bool)
        slab = self._grid[:, :, iz0:iz1] >= self._l_thresh
        return np.any(slab, axis=2)

    def project_2d_clearance_grid(self, *, z_min_m: float = 0.05, z_max_m: float = 1.75) -> np.ndarray:
        """Compute exact metric distance (m) from each 2D cell center to the nearest occupied 3D column box."""
        mask = self.project_2d_obstacle_mask(z_min_m=z_min_m, z_max_m=z_max_m)
        nx, ny = mask.shape
        occ_xy = np.argwhere(mask)
        if occ_xy.shape[0] == 0:
            return np.full((nx, ny), float("inf"), dtype=np.float64)

        res = self._resolution
        xs = self._origin[0] + (np.arange(nx, dtype=np.float64) + 0.5) * res
        ys = self._origin[1] + (np.arange(ny, dtype=np.float64) + 0.5) * res
        gx, gy = np.meshgrid(xs, ys, indexing="ij")
        grid_pts = np.stack([gx.ravel(), gy.ravel()], axis=1)

        # Exact distance from each cell center to the AABB of every occupied voxel:
        # dx = max(0, |px - cx| - res/2), dy = max(0, |py - cy| - res/2).
        occ_cx = self._origin[0] + (occ_xy[:, 0].astype(np.float64) + 0.5) * res
        occ_cy = self._origin[1] + (occ_xy[:, 1].astype(np.float64) + 0.5) * res
        half = 0.5 * res

        min_d2 = np.full(grid_pts.shape[0], float("inf"), dtype=np.float64)
        chunk = 512
        for start in range(0, occ_xy.shape[0], chunk):
            end = min(occ_xy.shape[0], start + chunk)
            dx = np.maximum(0.0, np.abs(grid_pts[:, 0:1] - occ_cx[None, start:end]) - half)
            dy = np.maximum(0.0, np.abs(grid_pts[:, 1:2] - occ_cy[None, start:end]) - half)
            d2 = np.min(dx * dx + dy * dy, axis=1)
            min_d2 = np.minimum(min_d2, d2)

        clearance = np.sqrt(min_d2).reshape(nx, ny)
        clearance[mask] = 0.0
        return clearance

    def extract_nearby_obstacles_3d(
        self,
        robot_pose_map: Pose3D | np.ndarray,
        *,
        max_range_m: float = 2.0,
        max_points: int = 256,
    ) -> list[tuple[float, float, float]]:
        """Return occupied 3D voxel centers transformed into ``base_link`` FLU for SafetyShield CBF."""
        occ = self.occupied_indices()
        if occ.shape[0] == 0:
            return []
        centers_world = self._origin[None, :] + (occ.astype(np.float64) + 0.5) * self._resolution
        T_map_from_base = (
            robot_pose_map.to_matrix()
            if isinstance(robot_pose_map, Pose3D)
            else np.asarray(robot_pose_map, dtype=np.float64)
        )
        T_base_from_map = invert_se3(T_map_from_base)
        centers_base = (centers_world @ T_base_from_map[:3, :3].T) + T_base_from_map[:3, 3]
        d2 = np.sum(centers_base * centers_base, axis=1)
        mask = d2 <= max_range_m * max_range_m
        near = centers_base[mask]
        if near.shape[0] == 0:
            return []
        if near.shape[0] > max_points:
            order = np.argsort(d2[mask])[:max_points]
            near = near[order]
        return [(float(p[0]), float(p[1]), float(p[2])) for p in near]


# ---------------------------------------------------------------------------
# L0 Component 4: 2.5D/3D-Clearance Hybrid A* Lattice Planner + MPPI Scorer
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NavPlanResult:
    """Global path planning result on the 3D-clearance-projected grid."""

    success: bool
    reason: str
    waypoints_xyyaw: tuple[tuple[float, float, float], ...]
    min_path_clearance_m: float
    required_clearance_m: float
    expanded_nodes: int


@dataclass(frozen=True, slots=True)
class MppiCommandResult:
    """Short-horizon MPPI local velocity command and rollout diagnostics."""

    twist_2d: tuple[float, float, float]
    min_rollout_clearance_m: float
    feasible_rollouts: int
    best_cost: float


def _wrap_angle(theta: float) -> float:
    return (theta + math.pi) % (2.0 * math.pi) - math.pi


class ClearanceNavPlanner:
    """3D-clearance Hybrid A* lattice planner and deterministic MPPI local rollout controller.

    Supports both ``holonomic`` and ``diff_drive`` kinematics and explicitly enforces
    narrow-doorway swept-width margins (such as the ``0.72 m`` apartment bathroom doorway).
    """

    def __init__(
        self,
        voxel_map: VoxelOccupancyMap3D,
        *,
        kinematics: Literal["holonomic", "diff_drive"] = "diff_drive",
        robot_width_m: float = 0.50,
        min_margin_per_side_m: float = 0.04,
        z_min_m: float = 0.05,
        z_max_m: float = 1.75,
        max_vx_m_s: float = 0.65,
        max_vy_m_s: float = 0.45,
        max_wz_rad_s: float = 1.0,
    ) -> None:
        if kinematics not in ("holonomic", "diff_drive"):
            raise ValueError(f"Unsupported kinematics {kinematics!r}")
        if robot_width_m <= 0.0:
            raise ValueError("robot_width_m must be strictly positive")
        self._map = voxel_map
        self._kinematics = kinematics
        self._robot_width_m = float(robot_width_m)
        self._min_margin_per_side_m = float(min_margin_per_side_m)
        self._z_min_m = float(z_min_m)
        self._z_max_m = float(z_max_m)
        self._max_vx = float(max_vx_m_s)
        self._max_vy = 0.0 if kinematics == "diff_drive" else float(max_vy_m_s)
        self._max_wz = float(max_wz_rad_s)

    @property
    def required_clearance_m(self) -> float:
        """Minimum required centerline distance to nearest obstacle (half-width + side margin)."""
        return 0.5 * self._robot_width_m + self._min_margin_per_side_m

    def _xy_to_cell(self, x: float, y: float) -> tuple[int, int]:
        ox, oy, _ = self._map.origin_xyz_m
        res = self._map.resolution_m
        return (math.floor((x - ox) / res), math.floor((y - oy) / res))

    def _cell_to_xy(self, ix: int, iy: int) -> tuple[float, float]:
        ox, oy, _ = self._map.origin_xyz_m
        res = self._map.resolution_m
        return (ox + (ix + 0.5) * res, oy + (iy + 0.5) * res)

    def _clearance_at_xy(self, clearance_grid: np.ndarray, x: float, y: float) -> float:
        ix, iy = self._xy_to_cell(x, y)
        nx, ny = clearance_grid.shape
        if not (0 <= ix < nx and 0 <= iy < ny):
            return 0.0
        return float(clearance_grid[ix, iy])

    def _has_uninflated_path(
        self,
        clearance_grid: np.ndarray,
        start_ij: tuple[int, int],
        goal_ij: tuple[int, int],
    ) -> bool:
        """Check whether a geometric corridor exists ignoring robot width (diagnoses narrow passages)."""
        nx, ny = clearance_grid.shape
        visited = np.zeros((nx, ny), dtype=bool)
        q: list[tuple[int, int]] = [start_ij]
        visited[start_ij] = True
        head = 0
        while head < len(q):
            cx, cy = q[head]
            head += 1
            if (cx, cy) == goal_ij:
                return True
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx_i, ny_i = cx + dx, cy + dy
                if 0 <= nx_i < nx and 0 <= ny_i < ny and not visited[nx_i, ny_i] and clearance_grid[nx_i, ny_i] > 0.0:
                    visited[nx_i, ny_i] = True
                    q.append((nx_i, ny_i))
        return False

    def plan_path(
        self,
        start_xyyaw: tuple[float, float, float],
        goal_xyyaw: tuple[float, float, float],
        *,
        clearance_grid: np.ndarray | None = None,
        max_expansions: int = 40_000,
    ) -> NavPlanResult:
        """Plan a 3D-clearance-verified path from ``start_xyyaw`` to ``goal_xyyaw``."""
        cgrid = (
            self._map.project_2d_clearance_grid(z_min_m=self._z_min_m, z_max_m=self._z_max_m)
            if clearance_grid is None
            else clearance_grid
        )
        req = self.required_clearance_m
        nx, ny = cgrid.shape
        sx, sy, syaw = start_xyyaw
        gx, gy, gyaw = goal_xyyaw
        s_ij = self._xy_to_cell(sx, sy)
        g_ij = self._xy_to_cell(gx, gy)

        if not (0 <= s_ij[0] < nx and 0 <= s_ij[1] < ny) or not (0 <= g_ij[0] < nx and 0 <= g_ij[1] < ny):
            return NavPlanResult(False, "out_of_bounds", (), 0.0, req, 0)
        if float(cgrid[s_ij]) < req - 1e-6:
            return NavPlanResult(False, "start_insufficient_clearance", (), float(cgrid[s_ij]), req, 0)
        if float(cgrid[g_ij]) < req - 1e-6:
            return NavPlanResult(False, "goal_insufficient_clearance", (), float(cgrid[g_ij]), req, 0)

        # 8-heading Hybrid A* / lattice state space (ix, iy, h_bin) with centerline-seeking cost.
        num_headings = 8
        heading_angles = [2.0 * math.pi * k / num_headings for k in range(num_headings)]
        dx_dir = [1, 1, 0, -1, -1, -1, 0, 1]
        dy_dir = [0, 1, 1, 1, 0, -1, -1, -1]
        step_len = [1.0 if (dx_dir[k] == 0 or dy_dir[k] == 0) else math.sqrt(2.0) for k in range(num_headings)]
        res = self._map.resolution_m

        def yaw_to_bin(yaw: float) -> int:
            norm = (yaw % (2.0 * math.pi)) / (2.0 * math.pi)
            return int(round(norm * num_headings)) % num_headings

        start_state = (s_ij[0], s_ij[1], yaw_to_bin(syaw))
        goal_h = yaw_to_bin(gyaw)

        def heuristic(ix: int, iy: int) -> float:
            return math.hypot(ix - g_ij[0], iy - g_ij[1]) * res

        open_heap: list[tuple[float, float, tuple[int, int, int]]] = [(heuristic(s_ij[0], s_ij[1]), 0.0, start_state)]
        g_cost: dict[tuple[int, int, int], float] = {start_state: 0.0}
        came_from: dict[tuple[int, int, int], tuple[int, int, int]] = {}
        expanded = 0

        goal_reached: tuple[int, int, int] | None = None
        while open_heap and expanded < max_expansions:
            _f, cur_g, cur = heapq.heappop(open_heap)
            if cur_g > g_cost.get(cur, float("inf")) + 1e-9:
                continue
            cx, cy, ch = cur
            if (cx, cy) == g_ij:
                goal_reached = cur
                break
            expanded += 1

            neighbors: list[tuple[tuple[int, int, int], float]] = []
            if self._kinematics == "diff_drive":
                # Move forward along current heading or slight steering; plus in-place turns.
                for d_h, steer_pen in ((0, 0.0), (1, 0.08), (-1, 0.08)):
                    nh = (ch + d_h) % num_headings
                    nx_i = cx + dx_dir[nh]
                    ny_i = cy + dy_dir[nh]
                    neighbors.append(((nx_i, ny_i, nh), step_len[nh] * res + steer_pen))
                # Reverse step with higher penalty.
                rev_h = (ch + num_headings // 2) % num_headings
                neighbors.append(((cx + dx_dir[rev_h], cy + dy_dir[rev_h], ch), step_len[rev_h] * res * 1.5))
                # Turn in place.
                neighbors.append(((cx, cy, (ch + 1) % num_headings), 0.12 * res))
                neighbors.append(((cx, cy, (ch - 1) % num_headings), 0.12 * res))
            else:
                # Holonomic base: all 8 translations keeping or gently adjusting heading.
                for move_h in range(num_headings):
                    nx_i = cx + dx_dir[move_h]
                    ny_i = cy + dy_dir[move_h]
                    align_pen = 0.0 if move_h == ch else 0.04 * res
                    neighbors.append(((nx_i, ny_i, move_h), step_len[move_h] * res + align_pen))

            for nxt, move_cost in neighbors:
                nx_i, ny_i, _nh = nxt
                if not (0 <= nx_i < nx and 0 <= ny_i < ny):
                    continue
                clr = float(cgrid[nx_i, ny_i])
                if clr < req - 1e-6:
                    continue
                # Soft potential field preferring doorway centerlines over scraping jamb margins.
                margin_above_req = max(0.0, clr - req)
                prox_pen = 0.15 * res / (margin_above_req + 0.05) if margin_above_req < 0.35 else 0.0
                cand_g = cur_g + move_cost + prox_pen
                if cand_g + 1e-9 < g_cost.get(nxt, float("inf")):
                    g_cost[nxt] = cand_g
                    came_from[nxt] = cur
                    heapq.heappush(open_heap, (cand_g + heuristic(nx_i, ny_i), cand_g, nxt))

        if goal_reached is None:
            narrow = self._has_uninflated_path(cgrid, s_ij, g_ij)
            return NavPlanResult(
                success=False,
                reason="narrow_passage_blocked" if narrow else "no_path_found",
                waypoints_xyyaw=(),
                min_path_clearance_m=0.0,
                required_clearance_m=req,
                expanded_nodes=expanded,
            )

        # Reconstruct waypoints.
        rev_states: list[tuple[int, int, int]] = []
        node = goal_reached
        while node in came_from:
            rev_states.append(node)
            node = came_from[node]
        rev_states.append(start_state)
        rev_states.reverse()

        waypoints: list[tuple[float, float, float]] = []
        min_clr = float("inf")
        for idx, (ix, iy, hb) in enumerate(rev_states):
            clr = float(cgrid[ix, iy])
            min_clr = min(min_clr, clr)
            wx, wy = self._cell_to_xy(ix, iy)
            yaw = syaw if idx == 0 else (gyaw if idx == len(rev_states) - 1 and hb == goal_h else heading_angles[hb])
            if not waypoints or math.hypot(wx - waypoints[-1][0], wy - waypoints[-1][1]) > 1e-6:
                waypoints.append((wx, wy, _wrap_angle(yaw)))

        return NavPlanResult(
            success=True,
            reason="ok",
            waypoints_xyyaw=tuple(waypoints),
            min_path_clearance_m=0.0 if not math.isfinite(min_clr) else min_clr,
            required_clearance_m=req,
            expanded_nodes=expanded,
        )

    def score_mppi_twist(
        self,
        robot_xyyaw: tuple[float, float, float],
        waypoints_xyyaw: Sequence[tuple[float, float, float]],
        *,
        clearance_grid: np.ndarray | None = None,
        num_rollouts: int = 64,
        horizon_steps: int = 10,
        dt_s: float = 0.10,
        temperature: float = 0.35,
        seed: int = 0,
    ) -> MppiCommandResult:
        """Compute an obstacle-aware short-horizon MPPI ``(vx, vy, wz)`` twist command."""
        if not waypoints_xyyaw:
            return MppiCommandResult((0.0, 0.0, 0.0), float("inf"), 0, 0.0)

        cgrid = (
            self._map.project_2d_clearance_grid(z_min_m=self._z_min_m, z_max_m=self._z_max_m)
            if clearance_grid is None
            else clearance_grid
        )
        rx, ry, ryaw = robot_xyyaw
        # Pick lookahead target ~0.5 m ahead along waypoints.
        target = waypoints_xyyaw[-1]
        for wp in waypoints_xyyaw:
            if math.hypot(wp[0] - rx, wp[1] - ry) >= 0.45:
                target = wp
                break
        tx, ty, _tyaw = target
        heading_to_target = math.atan2(ty - ry, tx - rx)
        heading_err = _wrap_angle(heading_to_target - ryaw)
        dist_to_target = math.hypot(tx - rx, ty - ry)

        # Nominal seed control.
        nom_vx = max(-0.2, min(self._max_vx, dist_to_target * math.cos(heading_err)))
        nom_vy = 0.0 if self._kinematics == "diff_drive" else max(
            -self._max_vy, min(self._max_vy, dist_to_target * math.sin(heading_err))
        )
        nom_wz = max(-self._max_wz, min(self._max_wz, 1.8 * heading_err))

        rng = np.random.default_rng(int(seed))
        samples = np.zeros((num_rollouts, 3), dtype=np.float64)
        samples[0] = (nom_vx, nom_vy, nom_wz)
        samples[1] = (0.0, 0.0, 0.0)
        if num_rollouts > 2:
            samples[2:, 0] = np.clip(
                nom_vx + rng.normal(0.0, 0.25, size=num_rollouts - 2),
                -0.25,
                self._max_vx,
            )
            if self._kinematics == "holonomic":
                samples[2:, 1] = np.clip(
                    nom_vy + rng.normal(0.0, 0.20, size=num_rollouts - 2),
                    -self._max_vy,
                    self._max_vy,
                )
            else:
                samples[2:, 1] = 0.0
            samples[2:, 2] = np.clip(
                nom_wz + rng.normal(0.0, 0.45, size=num_rollouts - 2),
                -self._max_wz,
                self._max_wz,
            )

        req = self.required_clearance_m
        costs = np.full(num_rollouts, float("inf"), dtype=np.float64)
        min_clrs = np.zeros(num_rollouts, dtype=np.float64)
        feasible = 0

        for k in range(num_rollouts):
            vx, vy, wz = float(samples[k, 0]), float(samples[k, 1]), float(samples[k, 2])
            if self._kinematics == "diff_drive":
                vy = 0.0
            px, py, pyaw = rx, ry, ryaw
            rollout_min_clr = float("inf")
            collided = False
            obs_cost = 0.0
            for _step in range(horizon_steps):
                c_y = math.cos(pyaw)
                s_y = math.sin(pyaw)
                px += (vx * c_y - vy * s_y) * dt_s
                py += (vx * s_y + vy * c_y) * dt_s
                pyaw = _wrap_angle(pyaw + wz * dt_s)
                clr = self._clearance_at_xy(cgrid, px, py)
                rollout_min_clr = min(rollout_min_clr, clr)
                if clr < req - 1e-6:
                    collided = True
                    break
                if clr < req + 0.25:
                    obs_cost += 0.6 / max(0.02, clr - req + 0.02)

            min_clrs[k] = 0.0 if not math.isfinite(rollout_min_clr) else rollout_min_clr
            if collided:
                continue
            feasible += 1
            goal_dist = math.hypot(tx - px, ty - py)
            final_herr = abs(_wrap_angle(math.atan2(ty - py, tx - px) - pyaw)) if goal_dist > 0.08 else 0.0
            ctrl_pen = 0.05 * (vx * vx + vy * vy + 0.5 * wz * wz)
            costs[k] = 3.5 * goal_dist + 0.4 * final_herr + 0.2 * obs_cost + ctrl_pen

        if feasible == 0:
            return MppiCommandResult((0.0, 0.0, 0.0), 0.0, 0, float("inf"))

        finite_mask = np.isfinite(costs)
        c_valid = costs[finite_mask]
        s_valid = samples[finite_mask]
        min_cost = float(np.min(c_valid))
        best_idx = int(np.argmin(c_valid))
        weights = np.exp(-(c_valid - min_cost) / max(1e-4, float(temperature)))
        w_sum = float(np.sum(weights))
        cmd = np.sum(s_valid * (weights[:, None] / max(1e-12, w_sum)), axis=0)
        vx_out = max(-0.25, min(self._max_vx, float(cmd[0])))
        vy_out = 0.0 if self._kinematics == "diff_drive" else max(-self._max_vy, min(self._max_vy, float(cmd[1])))
        wz_out = max(-self._max_wz, min(self._max_wz, float(cmd[2])))

        # Safety verify blended command; fall back to best single feasible rollout if blend violates clearance.
        px, py, pyaw = rx, ry, ryaw
        blend_ok = True
        blend_min_clr = float("inf")
        for _ in range(horizon_steps):
            px += (vx_out * math.cos(pyaw) - vy_out * math.sin(pyaw)) * dt_s
            py += (vx_out * math.sin(pyaw) + vy_out * math.cos(pyaw)) * dt_s
            pyaw = _wrap_angle(pyaw + wz_out * dt_s)
            clr = self._clearance_at_xy(cgrid, px, py)
            blend_min_clr = min(blend_min_clr, clr)
            if clr < req - 1e-6:
                blend_ok = False
                break
        if not blend_ok:
            vx_out = float(s_valid[best_idx, 0])
            vy_out = 0.0 if self._kinematics == "diff_drive" else float(s_valid[best_idx, 1])
            wz_out = float(s_valid[best_idx, 2])
            blend_min_clr = float(min_clrs[finite_mask][best_idx])

        return MppiCommandResult(
            twist_2d=(vx_out, vy_out, wz_out),
            min_rollout_clearance_m=0.0 if not math.isfinite(blend_min_clr) else blend_min_clr,
            feasible_rollouts=feasible,
            best_cost=min_cost,
        )


# ---------------------------------------------------------------------------
# L1 Component 5: Hardware RGB-D Pixel Deprojection (Strict Modality Honesty)
# ---------------------------------------------------------------------------


class HardwareDepthUnavailableError(RuntimeError):
    """Raised when depth deprojection is requested on a camera with ``has_hardware_depth=False``."""


@dataclass(frozen=True, slots=True)
class CalibratedCameraSpec:
    """Calibrated camera intrinsics and ``T_parent_from_camera_rdf`` extrinsics."""

    sensor_id: str
    stream_key: str
    parent_link: str
    width: int
    height: int
    fx: float
    fy: float
    cx: float
    cy: float
    T_parent_from_camera_rdf: np.ndarray
    has_hardware_depth: bool
    depth_min_m: float = 0.05
    depth_max_m: float = 10.0


class HardwareRgbdGeometry:
    """Exact pinhole RGB-D pixel deprojection ``opencv_rdf -> parent_link/base_link FLU``."""

    def __init__(self, cameras: Mapping[str, CalibratedCameraSpec] | None = None) -> None:
        self._cameras: dict[str, CalibratedCameraSpec] = dict(cameras or {})

    @classmethod
    def from_camera_rig(cls, rig: Mapping[str, Any] | str | Path) -> HardwareRgbdGeometry:
        """Load calibrated camera specs from a compiled ``camera_rig.json`` mapping or file path."""
        if isinstance(rig, (str, Path)):
            raw = json.loads(Path(rig).read_text(encoding="utf-8"))
        else:
            raw = dict(rig)
        specs: dict[str, CalibratedCameraSpec] = {}
        for cam in raw.get("cameras", []):
            sensor_id = str(cam["sensor_id"])
            stream_key = str(cam.get("stream_key", sensor_id))
            res = cam["resolution_px"]
            intr = cam["intrinsics_px"]
            if "T_parent_from_camera_rdf" in cam and "matrix_4x4" in cam["T_parent_from_camera_rdf"]:
                T_rdf = np.asarray(cam["T_parent_from_camera_rdf"]["matrix_4x4"], dtype=np.float64)
            elif "T_parent_from_camera_rub" in cam and "matrix_4x4" in cam["T_parent_from_camera_rub"]:
                T_rub = np.asarray(cam["T_parent_from_camera_rub"]["matrix_4x4"], dtype=np.float64)
                T_rdf = opengl_to_opencv_extrinsics(T_rub)
            else:
                raise ValueError(f"Camera {sensor_id!r} missing extrinsics matrix_4x4")
            if T_rdf.shape != (4, 4) or not np.all(np.isfinite(T_rdf)):
                raise ValueError(f"Camera {sensor_id!r} has invalid 4x4 extrinsics matrix")
            depth_range = cam.get("depth_range_m") or [0.05, 10.0]
            spec = CalibratedCameraSpec(
                sensor_id=sensor_id,
                stream_key=stream_key,
                parent_link=str(cam.get("parent_link", "base_link")),
                width=int(res[0]),
                height=int(res[1]),
                fx=float(intr["fx"]),
                fy=float(intr["fy"]),
                cx=float(intr["cx"]),
                cy=float(intr["cy"]),
                T_parent_from_camera_rdf=T_rdf,
                has_hardware_depth=bool(cam.get("has_hardware_depth", False)),
                depth_min_m=float(depth_range[0]),
                depth_max_m=float(depth_range[1]),
            )
            specs[sensor_id] = spec
            if stream_key != sensor_id:
                specs[stream_key] = spec
        return cls(specs)

    def register_camera_meta(self, meta: CameraFrameMeta) -> None:
        """Register or update a camera directly from a ``SensorBundle`` ``CameraFrameMeta``."""
        if meta.intrinsics_k is None or meta.transform_base_from_camera is None:
            raise ValueError(
                f"CameraFrameMeta {meta.sensor_id!r} requires intrinsics_k and transform_base_from_camera"
            )
        T = np.asarray(meta.transform_base_from_camera, dtype=np.float64)
        if meta.optical_frame == CameraOpticalFrame.OPENGL_RUB:
            T = opengl_to_opencv_extrinsics(T)
        fx, fy, cx, cy = meta.intrinsics_k
        spec = CalibratedCameraSpec(
            sensor_id=meta.sensor_id,
            stream_key=meta.stream_key,
            parent_link="base_link",
            width=meta.width,
            height=meta.height,
            fx=fx,
            fy=fy,
            cx=cx,
            cy=cy,
            T_parent_from_camera_rdf=T,
            has_hardware_depth=meta.has_hardware_depth,
        )
        self._cameras[meta.sensor_id] = spec
        self._cameras[meta.stream_key] = spec

    def get_camera(self, camera_key: str) -> CalibratedCameraSpec:
        if camera_key not in self._cameras:
            raise KeyError(f"Unknown calibrated camera: {camera_key!r}")
        return self._cameras[camera_key]

    def deproject_pixel(
        self,
        camera_key: str,
        u: float,
        v: float,
        depth_m: float,
        *,
        T_base_from_parent: np.ndarray | None = None,
    ) -> tuple[float, float, float]:
        """Deproject pixel ``(u, v)`` with metric depth ``depth_m`` into FLU coordinates.

        Raises ``HardwareDepthUnavailableError`` whenever ``has_hardware_depth=False``.
        """
        spec = self.get_camera(camera_key)
        if not spec.has_hardware_depth:
            raise HardwareDepthUnavailableError(
                f"Camera {spec.sensor_id!r} has has_hardware_depth=False; metric depth query refused."
            )
        if not (math.isfinite(u) and math.isfinite(v) and math.isfinite(depth_m)):
            raise ValueError("Pixel coordinates and depth_m must be finite")
        if depth_m <= 0.0:
            raise ValueError(f"depth_m must be strictly positive, got {depth_m!r}")
        if u < 0.0 or u >= spec.width or v < 0.0 or v >= spec.height:
            raise ValueError(f"Pixel ({u}, {v}) out of image bounds ({spec.width}x{spec.height})")

        x_cam = (u - spec.cx) * depth_m / spec.fx
        y_cam = (v - spec.cy) * depth_m / spec.fy
        z_cam = depth_m
        p_cam = np.array([x_cam, y_cam, z_cam, 1.0], dtype=np.float64)
        p_parent = spec.T_parent_from_camera_rdf @ p_cam
        if T_base_from_parent is not None:
            T_bp = np.asarray(T_base_from_parent, dtype=np.float64).reshape(4, 4)
            p_base = T_bp @ p_parent
            return (float(p_base[0]), float(p_base[1]), float(p_base[2]))
        return (float(p_parent[0]), float(p_parent[1]), float(p_parent[2]))

    def deproject_depth_image(
        self,
        camera_key: str,
        depth_image_m: np.ndarray,
        *,
        stride: int = 4,
        T_base_from_parent: np.ndarray | None = None,
    ) -> np.ndarray:
        """Vectorized depth image deprojection into ``(N, 3)`` FLU metric points."""
        spec = self.get_camera(camera_key)
        if not spec.has_hardware_depth:
            raise HardwareDepthUnavailableError(
                f"Camera {spec.sensor_id!r} has has_hardware_depth=False; depth image deprojection refused."
            )
        depth = np.asarray(depth_image_m, dtype=np.float64)
        if depth.shape != (spec.height, spec.width):
            raise ValueError(
                f"Depth image shape {depth.shape} does not match camera {spec.sensor_id!r} "
                f"resolution ({spec.height}, {spec.width})"
            )
        step = max(1, int(stride))
        vs = np.arange(0, spec.height, step, dtype=np.float64)
        us = np.arange(0, spec.width, step, dtype=np.float64)
        uu, vv = np.meshgrid(us, vs)
        zz = depth[::step, ::step]
        valid = np.isfinite(zz) & (zz >= spec.depth_min_m) & (zz <= spec.depth_max_m)
        if not np.any(valid):
            return np.empty((0, 3), dtype=np.float64)
        z_v = zz[valid]
        x_v = (uu[valid] - spec.cx) * z_v / spec.fx
        y_v = (vv[valid] - spec.cy) * z_v / spec.fy
        pts_cam = np.stack([x_v, y_v, z_v], axis=1)
        T = spec.T_parent_from_camera_rdf
        if T_base_from_parent is not None:
            T = np.asarray(T_base_from_parent, dtype=np.float64).reshape(4, 4) @ T
        return (pts_cam @ T[:3, :3].T) + T[:3, 3]


# ---------------------------------------------------------------------------
# Unified SpatialCoreHook Implementation (Leaf Lock L5_slam_map_lock)
# ---------------------------------------------------------------------------


class ZeroRosSpatialCore:
    """Unified Zero-ROS 3D L0/L1 Spatial Core implementing ``SpatialCoreHook``.

    Lock discipline:
    - ``_map_lock`` maps to ``L5_slam_map_lock`` in ``KERNEL_LOCK_GRAPH`` (isolated leaf lock;
      never acquires ``L0..L4``).
    """

    def __init__(
        self,
        *,
        odometry: KissIcp3DOdometry | None = None,
        pose_graph: PoseGraph3D | None = None,
        voxel_map: VoxelOccupancyMap3D | None = None,
        rgbd_geometry: HardwareRgbdGeometry | None = None,
        kinematics: Literal["holonomic", "diff_drive"] = "diff_drive",
        robot_width_m: float = 0.50,
    ) -> None:
        self._map_lock = threading.Lock()
        self._odometry = odometry or KissIcp3DOdometry()
        self._pose_graph = pose_graph or PoseGraph3D()
        self._voxel_map = voxel_map or VoxelOccupancyMap3D()
        self._rgbd = rgbd_geometry or HardwareRgbdGeometry()
        self._planner = ClearanceNavPlanner(
            self._voxel_map,
            kinematics=kinematics,
            robot_width_m=robot_width_m,
        )
        self._last_obstacles_3d: list[tuple[float, float, float]] = []
        self._keyframe_count = 0
        self._update_count = 0

    @property
    def odometry(self) -> KissIcp3DOdometry:
        return self._odometry

    @property
    def pose_graph(self) -> PoseGraph3D:
        return self._pose_graph

    @property
    def voxel_map(self) -> VoxelOccupancyMap3D:
        return self._voxel_map

    @property
    def rgbd_geometry(self) -> HardwareRgbdGeometry:
        return self._rgbd

    @property
    def planner(self) -> ClearanceNavPlanner:
        return self._planner

    def latest_obstacles_3d(self) -> list[tuple[float, float, float]]:
        with self._map_lock:
            return list(self._last_obstacles_3d)

    def update(
        self,
        sensor_bundle: SensorBundle,
        *,
        point_cloud: PointCloud3D | np.ndarray | None = None,
    ) -> dict[str, Any]:
        """Update L0 3D pose/map and L1 camera registry from one Zero-GT ``SensorBundle``."""
        with self._map_lock:
            self._update_count += 1
            for meta in sensor_bundle.cameras.values():
                if meta.intrinsics_k is not None and meta.transform_base_from_camera is not None:
                    self._rgbd.register_camera_meta(meta)

            icp_rmse_m = 0.0
            icp_inliers = 0
            hits = 0
            carved = 0
            if point_cloud is not None:
                res = self._odometry.process_cloud(point_cloud)
                icp_rmse_m = res.rmse_m
                icp_inliers = res.inlier_count
                vox_stats = self._voxel_map.integrate_point_cloud(point_cloud, res.transform_4x4)
                hits = vox_stats["hits"]
                carved = vox_stats["carved"]
                self._pose_graph.add_node(self._keyframe_count, res.transform_4x4)
                if self._keyframe_count > 0:
                    prev_T = self._pose_graph.get_pose(self._keyframe_count - 1).to_matrix()
                    rel_T = invert_se3(prev_T) @ res.transform_4x4
                    self._pose_graph.add_edge(self._keyframe_count - 1, self._keyframe_count, rel_T)
                self._keyframe_count += 1
                self._last_obstacles_3d = self._voxel_map.extract_nearby_obstacles_3d(res.transform_4x4)
            else:
                # Extract nearby obstacles using current odometry pose (or local odom delta).
                pose_mat = self._odometry.pose_matrix
                self._last_obstacles_3d = self._voxel_map.extract_nearby_obstacles_3d(pose_mat)

            pose = self._odometry.pose
            return {
                "zero_ros": True,
                "update_count": self._update_count,
                "frame_id": pose.frame_id,
                "pose_map_from_base": {
                    "position_m": pose.position_m,
                    "orientation_wxyz": pose.orientation_wxyz,
                },
                "icp_rmse_m": icp_rmse_m,
                "icp_inliers": icp_inliers,
                "voxels_hit": hits,
                "voxels_carved": carved,
                "nearby_obstacles_3d_count": len(self._last_obstacles_3d),
            }
