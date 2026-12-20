"""Body-layer wrappers over ``nerv_runtime_sdk.kinematics`` for ArmBody and host callers."""
from __future__ import annotations

from typing import Any, Mapping, Sequence

import numpy as np

from nerv_runtime_sdk.kinematics import (
    DEG_TO_RAD,
    RAD_TO_DEG,
    LeKiwiArmKinematics,
    SO101Kinematics,
    SerialArmKinematics,
    camera_lookat_transform,
    fk_reachability_mask,
    invert_transform,
    make_transform,
    matrix_to_quat_wxyz,
    pinhole_deproject_pixel,
    pinhole_intrinsics_from_fovy,
    quat_wxyz_to_matrix,
    ros_optical_to_opengl_transform,
    solve_delta_ik,
    solve_ik,
)

__all__ = [
    "DEG_TO_RAD",
    "RAD_TO_DEG",
    "LeKiwiArmKinematics",
    "SO101Kinematics",
    "SerialArmKinematics",
    "arm_kinematics_for",
    "camera_lookat_transform",
    "fk_reachability_mask",
    "invert_transform",
    "make_transform",
    "matrix_to_quat_wxyz",
    "pinhole_deproject_pixel",
    "pinhole_intrinsics_from_fovy",
    "quat_wxyz_to_matrix",
    "ros_optical_to_opengl_transform",
    "solve_arm_delta",
    "solve_arm_pose",
    "solve_delta_ik",
    "solve_ik",
]


def arm_kinematics_for(name_or_joints: str | Sequence[str] | None = None) -> SerialArmKinematics:
    """Return the matching ``SerialArmKinematics`` model for a robot name or joint list."""
    if isinstance(name_or_joints, str):
        if "lekiwi" in name_or_joints.lower():
            return LeKiwiArmKinematics()
        return SO101Kinematics()
    if name_or_joints is not None:
        joint_set = {str(j) for j in name_or_joints}
        if any(j.startswith("arm_") for j in joint_set):
            return LeKiwiArmKinematics()
    return SO101Kinematics()


def _coerce_q_rad(kin: SerialArmKinematics, q_rad: Sequence[float] | np.ndarray | Mapping[str, float]) -> np.ndarray:
    if isinstance(q_rad, Mapping):
        return kin.q_dict_to_array(q_rad, unit="rad")
    return np.asarray(q_rad, dtype=np.float64).reshape(-1)


def solve_arm_pose(
    kin: SerialArmKinematics,
    x_m: float,
    y_m: float,
    z_m: float,
    q_init_rad: Sequence[float] | np.ndarray | Mapping[str, float] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Solve base-frame DLS IK for a target ``(x_m, y_m, z_m)`` position."""
    q0 = _coerce_q_rad(kin, q_init_rad) if q_init_rad is not None else None
    return solve_ik(kin, [float(x_m), float(y_m), float(z_m)], q0, **kwargs)


def solve_arm_delta(
    kin: SerialArmKinematics,
    dx_m: float,
    dy_m: float,
    dz_m: float,
    q_cur_rad: Sequence[float] | np.ndarray | Mapping[str, float],
    **kwargs: Any,
) -> dict[str, Any]:
    """Solve base-frame DLS IK for a relative ``(dx_m, dy_m, dz_m)`` displacement."""
    q_cur = _coerce_q_rad(kin, q_cur_rad)
    return solve_delta_ik(kin, [float(dx_m), float(dy_m), float(dz_m)], q_cur, **kwargs)
