"""Three-wheel holonomic omni kinematics, wheel-encoder odometry, and quaternion helpers."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence

import numpy as np

DEFAULT_WHEEL_RADIUS_M = 0.050797
DEFAULT_ROBOT_RADIUS_M = 0.132700
DEFAULT_WHEEL_ANGLES_DEG = (60.0, 180.0, -60.0)  # left, back, right
DEFAULT_MAX_WHEEL_RAD_S = 6.0


def wrap_angle(rad: float) -> float:
    """Wrap angle in radians to (-pi, pi]."""
    wrapped = (float(rad) + math.pi) % (2.0 * math.pi) - math.pi
    return math.pi if wrapped <= -math.pi else wrapped


def yaw_to_quat_xyzw(yaw_rad: float) -> tuple[float, float, float, float]:
    """Convert planar yaw (rad) to ROS geometry_msgs quaternion (x, y, z, w)."""
    half = 0.5 * float(yaw_rad)
    return (0.0, 0.0, math.sin(half), math.cos(half))


def quat_xyzw_to_yaw(qx: float, qy: float, qz: float, qw: float) -> float:
    """Extract planar yaw (rad) from ROS quaternion (x, y, z, w)."""
    return math.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))


def mj_quat_wxyz_to_ros_xyzw(wxyz: Sequence[float]) -> tuple[float, float, float, float]:
    """Convert MuJoCo (w, x, y, z) quaternion to ROS (x, y, z, w) normalized."""
    w, x, y, z = (float(wxyz[0]), float(wxyz[1]), float(wxyz[2]), float(wxyz[3]))
    norm = math.sqrt(w * w + x * x + y * y + z * z)
    if norm <= 1e-12:
        return (0.0, 0.0, 0.0, 1.0)
    return (x / norm, y / norm, z / norm, w / norm)


@dataclass(frozen=True)
class OdomState:
    x: float
    y: float
    yaw: float
    vx: float
    vy: float
    wz: float


class OmniKinematics:
    """Exact 3-wheel omni-drive IK and FK matching the S2-LeKiwi wheel layout.

    Each wheel's positive spin axis points radially inward, so positive angular
    velocity ``omega_i`` drives the wheel along the counter-clockwise tangent
    ``(-sin(theta_i), cos(theta_i))`` at radius ``robot_radius_m``.
    """

    def __init__(
        self,
        *,
        wheel_radius_m: float = DEFAULT_WHEEL_RADIUS_M,
        robot_radius_m: float = DEFAULT_ROBOT_RADIUS_M,
        wheel_angles_deg: Sequence[float] = DEFAULT_WHEEL_ANGLES_DEG,
        max_wheel_rad_s: float = DEFAULT_MAX_WHEEL_RAD_S,
    ) -> None:
        if wheel_radius_m <= 0 or robot_radius_m <= 0 or max_wheel_rad_s <= 0:
            raise ValueError("Kinematic radii and wheel speed limit must be positive")
        if len(wheel_angles_deg) != 3:
            raise ValueError("OmniKinematics requires exactly 3 wheel angles")
        self.wheel_radius_m = float(wheel_radius_m)
        self.robot_radius_m = float(robot_radius_m)
        self.wheel_angles_rad = np.deg2rad(np.asarray(wheel_angles_deg, dtype=np.float64))
        self.max_wheel_rad_s = float(max_wheel_rad_s)
        mat = np.zeros((3, 3), dtype=np.float64)
        for idx, theta in enumerate(self.wheel_angles_rad):
            mat[idx, 0] = -math.sin(float(theta)) / self.wheel_radius_m
            mat[idx, 1] = math.cos(float(theta)) / self.wheel_radius_m
            mat[idx, 2] = self.robot_radius_m / self.wheel_radius_m
        self._ik_mat = mat
        self._fk_mat = np.linalg.inv(mat)

    def inverse(self, vx: float, vy: float, wz: float, *, clip: bool = True) -> np.ndarray:
        """Map body-frame twist (vx, vy, wz) to wheel angular velocities [left, back, right] (rad/s)."""
        twist = np.array([float(vx), float(vy), float(wz)], dtype=np.float64)
        omegas = self._ik_mat @ twist
        if clip:
            omegas = np.clip(omegas, -self.max_wheel_rad_s, self.max_wheel_rad_s)
        return omegas

    def forward(self, wheel_velocities: Sequence[float]) -> tuple[float, float, float]:
        """Map wheel angular velocities [left, back, right] (rad/s) to body-frame twist (vx, vy, wz)."""
        vec = np.asarray(wheel_velocities, dtype=np.float64)
        if vec.shape != (3,):
            raise ValueError(f"Expected 3 wheel velocities, got shape {vec.shape}")
        twist = self._fk_mat @ vec
        return (float(twist[0]), float(twist[1]), float(twist[2]))


class WheelOdometry:
    """Midpoint RK2 planar odometry integrated strictly from wheel joint encoders."""

    def __init__(self, kinematics: OmniKinematics | None = None) -> None:
        self.kinematics = kinematics or OmniKinematics()
        self._x = 0.0
        self._y = 0.0
        self._yaw = 0.0
        self._prev_q: np.ndarray | None = None
        self._last = OdomState(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    @property
    def state(self) -> OdomState:
        return self._last

    def reset(self, wheel_positions: Sequence[float] | None = None) -> OdomState:
        self._x = 0.0
        self._y = 0.0
        self._yaw = 0.0
        self._prev_q = (
            np.asarray(wheel_positions, dtype=np.float64).copy()
            if wheel_positions is not None
            else None
        )
        self._last = OdomState(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        return self._last

    def update(
        self,
        wheel_positions: Sequence[float],
        wheel_velocities: Sequence[float],
    ) -> OdomState:
        q = np.asarray(wheel_positions, dtype=np.float64)
        qd = np.asarray(wheel_velocities, dtype=np.float64)
        if q.shape != (3,) or qd.shape != (3,):
            raise ValueError("WheelOdometry requires 3 wheel positions and 3 wheel velocities")
        if self._prev_q is None:
            self._prev_q = q.copy()
        dq = q - self._prev_q
        self._prev_q = q.copy()

        dx_b, dy_b, dyaw = self.kinematics.forward(dq)
        mid_yaw = self._yaw + 0.5 * dyaw
        c, s = math.cos(mid_yaw), math.sin(mid_yaw)
        self._x += c * dx_b - s * dy_b
        self._y += s * dx_b + c * dy_b
        self._yaw = wrap_angle(self._yaw + dyaw)

        vx, vy, wz = self.kinematics.forward(qd)
        self._last = OdomState(self._x, self._y, self._yaw, vx, vy, wz)
        return self._last
