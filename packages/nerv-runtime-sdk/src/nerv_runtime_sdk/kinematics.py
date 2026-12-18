"""Pure-NumPy robot arm kinematics, DLS IK, and pinhole depth deprojection.

Hardware- and simulator-agnostic: depends only on ``numpy`` and the Python
standard library (never ``nerv.*`` or ``mujoco``).
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Literal, Mapping, Sequence

import numpy as np

DEG_TO_RAD = math.pi / 180.0
RAD_TO_DEG = 180.0 / math.pi


def _as_vec(values: Sequence[float] | np.ndarray, expected_len: int, name: str) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.shape != (expected_len,) or not np.isfinite(arr).all():
        raise ValueError(f"{name} must be a finite length-{expected_len} vector")
    return arr


def quat_wxyz_to_matrix(quat_wxyz: Sequence[float] | np.ndarray) -> np.ndarray:
    """Convert unit quaternion ``[w, x, y, z]`` to a ``(3, 3)`` rotation matrix."""
    q = _as_vec(quat_wxyz, 4, "quat_wxyz")
    norm = float(np.linalg.norm(q))
    if norm <= 1e-12:
        raise ValueError("quat_wxyz must have non-zero norm")
    w, x, y, z = q / norm
    return np.array(
        [
            [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - w * z), 2.0 * (x * z + w * y)],
            [2.0 * (x * y + w * z), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - w * x)],
            [2.0 * (x * z - w * y), 2.0 * (y * z + w * x), 1.0 - 2.0 * (x * x + y * y)],
        ],
        dtype=np.float64,
    )


def matrix_to_quat_wxyz(rot: np.ndarray) -> np.ndarray:
    """Convert a ``(3, 3)`` rotation matrix to unit quaternion ``[w, x, y, z]``."""
    r = np.asarray(rot, dtype=np.float64)
    if r.shape != (3, 3) or not np.isfinite(r).all():
        raise ValueError("rot must be a finite (3, 3) matrix")
    tr = float(r[0, 0] + r[1, 1] + r[2, 2])
    if tr > 0.0:
        s = math.sqrt(tr + 1.0) * 2.0
        q = np.array(
            [0.25 * s, (r[2, 1] - r[1, 2]) / s, (r[0, 2] - r[2, 0]) / s, (r[1, 0] - r[0, 1]) / s],
            dtype=np.float64,
        )
    elif r[0, 0] > r[1, 1] and r[0, 0] > r[2, 2]:
        s = math.sqrt(max(1e-15, 1.0 + r[0, 0] - r[1, 1] - r[2, 2])) * 2.0
        q = np.array(
            [(r[2, 1] - r[1, 2]) / s, 0.25 * s, (r[0, 1] + r[1, 0]) / s, (r[0, 2] + r[2, 0]) / s],
            dtype=np.float64,
        )
    elif r[1, 1] > r[2, 2]:
        s = math.sqrt(max(1e-15, 1.0 + r[1, 1] - r[0, 0] - r[2, 2])) * 2.0
        q = np.array(
            [(r[0, 2] - r[2, 0]) / s, (r[0, 1] + r[1, 0]) / s, 0.25 * s, (r[1, 2] + r[2, 1]) / s],
            dtype=np.float64,
        )
    else:
        s = math.sqrt(max(1e-15, 1.0 + r[2, 2] - r[0, 0] - r[1, 1])) * 2.0
        q = np.array(
            [(r[1, 0] - r[0, 1]) / s, (r[0, 2] + r[2, 0]) / s, (r[1, 2] + r[2, 1]) / s, 0.25 * s],
            dtype=np.float64,
        )
    q /= float(np.linalg.norm(q))
    if q[0] < 0.0:
        q = -q
    return q


def _axis_angle_to_matrix(axis: np.ndarray, angle_rad: float) -> np.ndarray:
    u = _as_vec(axis, 3, "axis")
    norm = float(np.linalg.norm(u))
    if norm <= 1e-12:
        raise ValueError("axis must have non-zero norm")
    kx, ky, kz = u / norm
    c = math.cos(float(angle_rad))
    s = math.sin(float(angle_rad))
    v = 1.0 - c
    return np.array(
        [
            [c + kx * kx * v, kx * ky * v - kz * s, kx * kz * v + ky * s],
            [ky * kx * v + kz * s, c + ky * ky * v, ky * kz * v - kx * s],
            [kz * kx * v - ky * s, kz * ky * v + kx * s, c + kz * kz * v],
        ],
        dtype=np.float64,
    )


def _matrix_to_rotvec(rot: np.ndarray) -> np.ndarray:
    r = np.asarray(rot, dtype=np.float64)
    trace = float(np.clip((r[0, 0] + r[1, 1] + r[2, 2] - 1.0) * 0.5, -1.0, 1.0))
    angle = math.acos(trace)
    if angle < 1e-9:
        return 0.5 * np.array([r[2, 1] - r[1, 2], r[0, 2] - r[2, 0], r[1, 0] - r[0, 1]], dtype=np.float64)
    if math.pi - angle < 1e-6:
        q = matrix_to_quat_wxyz(r)
        v = q[1:]
        vn = float(np.linalg.norm(v))
        return (v / vn) * angle if vn > 1e-12 else np.zeros(3, dtype=np.float64)
    return (0.5 * angle / math.sin(angle)) * np.array(
        [r[2, 1] - r[1, 2], r[0, 2] - r[2, 0], r[1, 0] - r[0, 1]],
        dtype=np.float64,
    )


def make_transform(pos: Sequence[float] | np.ndarray, quat_wxyz: Sequence[float] | np.ndarray) -> np.ndarray:
    """Build a ``(4, 4)`` homogeneous SE(3) matrix from translation and ``[w, x, y, z]``."""
    t = np.eye(4, dtype=np.float64)
    t[:3, :3] = quat_wxyz_to_matrix(quat_wxyz)
    t[:3, 3] = _as_vec(pos, 3, "pos")
    return t


def invert_transform(transform: np.ndarray) -> np.ndarray:
    """Invert a rigid ``(4, 4)`` SE(3) homogeneous transform."""
    t = np.asarray(transform, dtype=np.float64)
    if t.shape != (4, 4) or not np.isfinite(t).all():
        raise ValueError("transform must be a finite (4, 4) SE(3) matrix")
    r_inv = t[:3, :3].T
    out = np.eye(4, dtype=np.float64)
    out[:3, :3] = r_inv
    out[:3, 3] = -r_inv @ t[:3, 3]
    return out


def camera_lookat_transform(
    position: Sequence[float] | np.ndarray,
    target: Sequence[float] | np.ndarray,
    up: Sequence[float] | np.ndarray,
) -> np.ndarray:
    """Build ``T_world_from_camera`` using OpenGL/MuJoCo camera axes (``+X`` right, ``+Y`` up, ``-Z`` view)."""
    pos = _as_vec(position, 3, "position")
    tgt = _as_vec(target, 3, "target")
    up_v = _as_vec(up, 3, "up")
    z = pos - tgt
    zn = float(np.linalg.norm(z))
    if zn <= 1e-12:
        raise ValueError("camera position and target must be distinct")
    z /= zn
    x = np.cross(up_v, z)
    xn = float(np.linalg.norm(x))
    if xn <= 1e-8:
        raise ValueError("camera up vector is parallel to viewing direction")
    x /= xn
    y = np.cross(z, x)
    t = np.eye(4, dtype=np.float64)
    t[:3, 0] = x
    t[:3, 1] = y
    t[:3, 2] = z
    t[:3, 3] = pos
    return t


def ros_optical_to_opengl_transform() -> np.ndarray:
    """Constant ``(4, 4)`` transform ``T_opengl_from_ros_optical`` (``diag(1, -1, -1, 1)``)."""
    return np.diag([1.0, -1.0, -1.0, 1.0]).astype(np.float64)


def _coerce_int(val: Any, label: str) -> int:
    if isinstance(val, (bool, np.bool_)):
        raise ValueError(f"{label} must be an integer, not bool")
    if isinstance(val, (float, np.floating)) and not math.isfinite(float(val)):
        raise ValueError(f"{label} must be an integer")
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be an integer") from exc


def _coerce_float(val: Any, label: str) -> float:
    if isinstance(val, (bool, np.bool_)):
        raise ValueError(f"{label} must be numeric, not bool")
    try:
        return float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be numeric") from exc


def pinhole_intrinsics_from_fovy(
    width: int,
    height: int,
    fovy_deg: float,
) -> tuple[float, float, float, float]:
    """Compute ``(fx, fy, cx, cy)`` for integer-indexed pixel centers ``cx=(W-1)/2, cy=(H-1)/2``."""
    w = _coerce_int(width, "width")
    h = _coerce_int(height, "height")
    fov = _coerce_float(fovy_deg, "fovy_deg")
    if w <= 0 or h <= 0:
        raise ValueError("width and height must be positive integers")
    if not math.isfinite(fov) or fov <= 0.0 or fov >= 180.0:
        raise ValueError("fovy_deg must be finite and strictly between 0 and 180")
    fy = (float(h) * 0.5) / math.tan(math.radians(fov) * 0.5)
    fx = fy
    cx = (float(w) - 1.0) * 0.5
    cy = (float(h) - 1.0) * 0.5
    return fx, fy, cx, cy


def _resolve_intrinsics(
    *,
    width: int,
    height: int,
    fovy_deg: float | None = None,
    fx: float | None = None,
    fy: float | None = None,
    cx: float | None = None,
    cy: float | None = None,
) -> tuple[float, float, float, float]:
    w = _coerce_int(width, "width")
    h = _coerce_int(height, "height")
    if w <= 0 or h <= 0:
        raise ValueError("width and height must be positive integers")
    if fx is None or fy is None:
        if fovy_deg is None:
            raise ValueError("either fovy_deg or explicit fx and fy must be provided")
        fx_val, fy_val, cx_def, cy_def = pinhole_intrinsics_from_fovy(w, h, fovy_deg)
        cx_val = cx_def if cx is None else _coerce_float(cx, "cx")
        cy_val = cy_def if cy is None else _coerce_float(cy, "cy")
    else:
        fx_val = _coerce_float(fx, "fx")
        fy_val = _coerce_float(fy, "fy")
        cx_val = (float(w) - 1.0) * 0.5 if cx is None else _coerce_float(cx, "cx")
        cy_val = (float(h) - 1.0) * 0.5 if cy is None else _coerce_float(cy, "cy")
    for label, val in (("fx", fx_val), ("fy", fy_val), ("cx", cx_val), ("cy", cy_val)):
        if not math.isfinite(val):
            raise ValueError(f"{label} must be finite")
    if fx_val <= 0.0 or fy_val <= 0.0:
        raise ValueError("fx and fy must be positive")
    return fx_val, fy_val, cx_val, cy_val


def _validate_se3(transform: np.ndarray | None) -> np.ndarray:
    if transform is None:
        return np.eye(4, dtype=np.float64)
    try:
        t = np.asarray(transform, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise ValueError("T_base_from_camera must be a finite (4, 4) matrix") from exc
    if t.shape != (4, 4) or not np.isfinite(t).all():
        raise ValueError("T_base_from_camera must be a finite (4, 4) matrix")
    return t


def pinhole_deproject_pixel(
    u: float,
    v: float,
    depth_m: float,
    *,
    width: int,
    height: int,
    fovy_deg: float | None = None,
    fx: float | None = None,
    fy: float | None = None,
    cx: float | None = None,
    cy: float | None = None,
    T_base_from_camera: np.ndarray | None = None,
    convention: Literal["opengl", "ros_optical"] = "opengl",
    camera: str = "camera",
    min_depth_m: float = 1e-4,
    max_depth_m: float = 20.0,
) -> dict[str, Any]:
    """Deproject image pixel ``(u, v)`` and metric planar depth ``depth_m`` into robot ``base`` frame."""
    empty_fail = {
        "camera": str(camera),
        "u": 0.0,
        "v": 0.0,
        "x_base": 0.0,
        "y_base": 0.0,
        "z_base": 0.0,
        "depth_m": 0.0,
        "valid": False,
        "frame": "base",
    }
    try:
        u_val = _coerce_float(u, "u")
        v_val = _coerce_float(v, "v")
        d_val = _coerce_float(depth_m, "depth_m")
    except (TypeError, ValueError, OverflowError) as exc:
        return {"ok": False, **empty_fail, "reason": str(exc)}

    d_out = d_val if math.isfinite(d_val) else 0.0
    base_fail = {
        **empty_fail,
        "u": u_val if math.isfinite(u_val) else 0.0,
        "v": v_val if math.isfinite(v_val) else 0.0,
        "depth_m": d_out,
    }
    if convention not in ("opengl", "ros_optical"):
        return {"ok": False, **base_fail, "reason": f"unsupported convention {convention!r}"}
    try:
        fx_v, fy_v, cx_v, cy_v = _resolve_intrinsics(
            width=width, height=height, fovy_deg=fovy_deg, fx=fx, fy=fy, cx=cx, cy=cy
        )
        t_bc = _validate_se3(T_base_from_camera)
        w = _coerce_int(width, "width")
        h = _coerce_int(height, "height")
    except (ValueError, TypeError, OverflowError) as exc:
        return {"ok": False, **base_fail, "reason": str(exc)}
    if not (math.isfinite(u_val) and math.isfinite(v_val)) or not (0.0 <= u_val < float(w) and 0.0 <= v_val < float(h)):
        return {"ok": True, **base_fail, "reason": "pixel_out_of_bounds"}
    if not math.isfinite(d_val) or d_val <= 0.0:
        return {"ok": True, **base_fail, "reason": "non_positive_or_non_finite_depth"}
    if d_val < float(min_depth_m):
        return {"ok": True, **base_fail, "reason": "depth_below_min_range"}
    if d_val > float(max_depth_m):
        return {"ok": True, **base_fail, "reason": "depth_exceeds_max_range"}

    if convention == "opengl":
        x_cam = (u_val - cx_v) * d_val / fx_v
        y_cam = -(v_val - cy_v) * d_val / fy_v
        z_cam = -d_val
    else:
        x_cam = (u_val - cx_v) * d_val / fx_v
        y_cam = (v_val - cy_v) * d_val / fy_v
        z_cam = d_val

    p_base = (t_bc @ np.array([x_cam, y_cam, z_cam, 1.0], dtype=np.float64))[:3]
    if not np.isfinite(p_base).all():
        return {"ok": True, **base_fail, "reason": "non_finite_projection"}
    return {
        "ok": True,
        "camera": str(camera),
        "u": u_val,
        "v": v_val,
        "x_base": float(p_base[0]),
        "y_base": float(p_base[1]),
        "z_base": float(p_base[2]),
        "depth_m": d_val,
        "valid": True,
        "frame": "base",
    }


@dataclass(frozen=True)
class LinkSpec:
    joint_name: str
    pos: tuple[float, float, float]
    quat_wxyz: tuple[float, float, float, float]
    axis: tuple[float, float, float]
    limit_low: float
    limit_high: float


class SerialArmKinematics:
    """Exact rigid-body serial arm FK, analytical Jacobian, and camera-mount helper."""

    ROBOT_NAME: str = "serial_arm"
    JOINT_NAMES: tuple[str, ...] = ()
    LINKS: tuple[LinkSpec, ...] = ()
    BASE_OFFSET_POS: tuple[float, float, float] = (0.0, 0.0, 0.0)
    BASE_OFFSET_QUAT_WXYZ: tuple[float, float, float, float] = (1.0, 0.0, 0.0, 0.0)
    EE_POS: tuple[float, float, float] = (0.0, 0.0, 0.0)
    EE_QUAT_WXYZ: tuple[float, float, float, float] = (1.0, 0.0, 0.0, 0.0)
    WRIST_CAMERA_POS: tuple[float, float, float] = (0.0, 0.0, 0.0)
    WRIST_CAMERA_QUAT_WXYZ: tuple[float, float, float, float] = (1.0, 0.0, 0.0, 0.0)
    WRIST_CAMERA_FOVY_DEG: float = 60.0
    WORKSPACE_ENVELOPE_M: dict[str, Any] = {}

    def __init__(self) -> None:
        self._base_offset = make_transform(self.BASE_OFFSET_POS, self.BASE_OFFSET_QUAT_WXYZ)
        self._link_tfs = [make_transform(link.pos, link.quat_wxyz) for link in self.LINKS]
        self._axes = [np.asarray(link.axis, dtype=np.float64) for link in self.LINKS]
        self._ee_tf = make_transform(self.EE_POS, self.EE_QUAT_WXYZ)
        self._wrist_cam_tf = make_transform(self.WRIST_CAMERA_POS, self.WRIST_CAMERA_QUAT_WXYZ)
        self.LIMITS_RAD = np.array([[link.limit_low, link.limit_high] for link in self.LINKS], dtype=np.float64)
        self.max_reach_m = float(self.WORKSPACE_ENVELOPE_M.get("max_reach_m", 0.55))

    def _root_transform(self, frame: str) -> np.ndarray:
        if frame == "base":
            return self._base_offset.copy()
        if frame == "arm_base":
            return np.eye(4, dtype=np.float64)
        raise ValueError(f"unsupported frame {frame!r}; expected 'base' or 'arm_base'")

    def _forward_chain(self, q_rad: Sequence[float] | np.ndarray, *, frame: str = "base") -> tuple[np.ndarray, list[tuple[np.ndarray, np.ndarray]]]:
        q = _as_vec(q_rad, len(self.LINKS), "q_rad")
        t = self._root_transform(frame)
        joint_frames: list[tuple[np.ndarray, np.ndarray]] = []
        for idx, (t_link, axis, qi) in enumerate(zip(self._link_tfs, self._axes, q)):
            t = t @ t_link
            r_joint = np.eye(4, dtype=np.float64)
            r_joint[:3, :3] = _axis_angle_to_matrix(axis, float(qi))
            t = t @ r_joint
            joint_frames.append((t[:3, 3].copy(), (t[:3, :3] @ axis).copy()))
        return t, joint_frames

    def fk(self, q_rad: Sequence[float] | np.ndarray, *, frame: str = "base") -> np.ndarray:
        """Compute ``T_<frame>_from_ee`` ``(4, 4)`` homogeneous transform."""
        t_last, _ = self._forward_chain(q_rad, frame=frame)
        return t_last @ self._ee_tf

    def jacobian(self, q_rad: Sequence[float] | np.ndarray, *, frame: str = "base") -> np.ndarray:
        """Compute analytical ``(6, N)`` geometric Jacobian ``[J_v; J_w]`` at the EE site."""
        t_last, joint_frames = self._forward_chain(q_rad, frame=frame)
        p_ee = (t_last @ self._ee_tf)[:3, 3]
        jac = np.zeros((6, len(self.LINKS)), dtype=np.float64)
        for idx, (p_j, z_j) in enumerate(joint_frames):
            jac[:3, idx] = np.cross(z_j, p_ee - p_j)
            jac[3:, idx] = z_j
        return jac

    def wrist_camera_pose(self, q_rad: Sequence[float] | np.ndarray, *, frame: str = "base") -> np.ndarray:
        """Compute ``T_<frame>_from_wrist_camera`` ``(4, 4)`` homogeneous transform."""
        t_last, _ = self._forward_chain(q_rad, frame=frame)
        return t_last @ self._wrist_cam_tf

    def q_dict_to_array(self, q_dict: Mapping[str, float], *, unit: str = "rad") -> np.ndarray:
        """Convert ``{joint_name: angle}`` mapping to ordered ``(N,)`` radian array."""
        if unit not in ("rad", "deg"):
            raise ValueError(f"unsupported angle unit {unit!r}")
        scale = 1.0 if unit == "rad" else DEG_TO_RAD
        missing = [jn for jn in self.JOINT_NAMES if jn not in q_dict]
        if missing:
            raise KeyError(f"missing joints in mapping: {missing}")
        vals = np.array([float(q_dict[jn]) * scale for jn in self.JOINT_NAMES], dtype=np.float64)
        if not np.isfinite(vals).all():
            raise ValueError("joint values must be finite")
        return vals

    def array_to_q_dict(self, q_rad: Sequence[float] | np.ndarray, *, unit: str = "rad") -> dict[str, float]:
        """Convert ordered ``(N,)`` radian array to ``{joint_name: angle}`` mapping."""
        if unit not in ("rad", "deg"):
            raise ValueError(f"unsupported angle unit {unit!r}")
        q = _as_vec(q_rad, len(self.LINKS), "q_rad")
        scale = 1.0 if unit == "rad" else RAD_TO_DEG
        return {jn: float(val * scale) for jn, val in zip(self.JOINT_NAMES, q)}

    def in_limits(self, q_rad: Sequence[float] | np.ndarray, *, tol: float = 1e-6) -> bool:
        q = _as_vec(q_rad, len(self.LINKS), "q_rad")
        return bool(np.all(q >= self.LIMITS_RAD[:, 0] - tol) and np.all(q <= self.LIMITS_RAD[:, 1] + tol))

    def workspace_envelope(self, *, frame: str = "base") -> dict[str, Any]:
        env = dict(self.WORKSPACE_ENVELOPE_M)
        if frame == "arm_base":
            ox, oy, oz = self.BASE_OFFSET_POS
            x0, x1 = env["x_m"]
            y0, y1 = env["y_m"]
            z0, z1 = env["z_m"]
            sx, sy, sz = env["shoulder_origin_m"]
            return {
                "x_m": (float(x0 - ox), float(x1 - ox)),
                "y_m": (float(y0 - oy), float(y1 - oy)),
                "z_m": (float(z0 - oz), float(z1 - oz)),
                "max_reach_m": float(env["max_reach_m"]),
                "shoulder_origin_m": (float(sx - ox), float(sy - oy), float(sz - oz)),
            }
        if frame != "base":
            raise ValueError(f"unsupported frame {frame!r}")
        return env

    def in_workspace_envelope(
        self,
        pos_m: Sequence[float] | np.ndarray,
        *,
        envelope_m: Mapping[str, Any] | None = None,
        frame: str = "base",
    ) -> bool:
        p = _as_vec(pos_m, 3, "pos_m")
        env = dict(envelope_m) if envelope_m is not None else self.workspace_envelope(frame=frame)
        x_lim = env.get("x_m")
        y_lim = env.get("y_m")
        z_lim = env.get("z_m")
        if x_lim is not None and not (float(x_lim[0]) <= p[0] <= float(x_lim[1])):
            return False
        if y_lim is not None and not (float(y_lim[0]) <= p[1] <= float(y_lim[1])):
            return False
        if z_lim is not None and not (float(z_lim[0]) <= p[2] <= float(z_lim[1])):
            return False
        max_r = env.get("max_reach_m")
        if max_r is not None:
            origin = np.asarray(env.get("shoulder_origin_m", (0.0, 0.0, 0.0)), dtype=np.float64)
            if float(np.linalg.norm(p - origin)) > float(max_r):
                return False
        return True


class SO101Kinematics(SerialArmKinematics):
    """Exact kinematic chain matching ``nerv-assets/robots/so101/so101.xml``."""

    ROBOT_NAME = "so101"
    JOINT_NAMES = ("shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll")
    LINKS = (
        LinkSpec("shoulder_pan", (0.0388353, 0.0, 0.0624), (0.0, 0.0, -1.0, 0.0), (0.0, 0.0, 1.0), -1.91986, 1.91986),
        LinkSpec("shoulder_lift", (-0.0303992, -0.0182778, -0.0542), (1.0, -1.0, -1.0, -1.0), (0.0, 0.0, 1.0), -1.7453293, 1.7453293),
        LinkSpec("elbow_flex", (-0.11257, -0.028, 0.0), (1.0, 0.0, 0.0, 1.0), (0.0, 0.0, 1.0), -1.69, 1.69),
        LinkSpec("wrist_flex", (-0.1349, 0.0052, 0.0), (1.0, 0.0, 0.0, -1.0), (0.0, 0.0, 1.0), -1.658063, 1.658063),
        LinkSpec("wrist_roll", (5.55112e-17, -0.0611, 0.0181), (0.0172091, -0.0172091, 0.706897, 0.706897), (0.0, 0.0, 1.0), -2.7438473, 2.8412063),
    )
    EE_POS = (0.012, -0.000218, -0.098127)
    EE_QUAT_WXYZ = (1.0, 0.0, 1.0, 0.0)
    WRIST_CAMERA_POS = (-0.00296, 0.05436, -0.05310)
    WRIST_CAMERA_QUAT_WXYZ = (0.958280, -0.285792, -0.001556, 0.004547)
    WRIST_CAMERA_FOVY_DEG = 61.0
    WORKSPACE_ENVELOPE_M = {
        "x_m": (-0.45, 0.50),
        "y_m": (-0.45, 0.45),
        "z_m": (-0.15, 0.55),
        "max_reach_m": 0.48,
        "shoulder_origin_m": (0.0388353, 0.0, 0.0624),
    }


class LeKiwiArmKinematics(SerialArmKinematics):
    """Exact kinematic chain matching ``nerv-assets/robots/lekiwi/mujoco/lekiwi_full/model.xml``."""

    ROBOT_NAME = "lekiwi"
    JOINT_NAMES = ("arm_shoulder_pan", "arm_shoulder_lift", "arm_elbow_flex", "arm_wrist_flex", "arm_wrist_roll")
    BASE_OFFSET_POS = (0.03894, 0.0, 0.095492)
    BASE_OFFSET_QUAT_WXYZ = (1.0, 0.0, 0.0, 0.0)
    LINKS = (
        LinkSpec(
            "arm_shoulder_pan",
            (0.0388353, -8.97657e-09, 0.0624),
            (3.56167e-16, 1.22818e-15, -1.0, -4.14635e-16),
            (0.0, 0.0, 1.0),
            -1.9198621771937616,
            1.9198621771937634,
        ),
        LinkSpec(
            "arm_shoulder_lift",
            (-0.0303992, -0.0182778, -0.0542),
            (0.5, -0.5, -0.5, -0.5),
            (0.0, 0.0, 1.0),
            -1.7453292519943224,
            1.7453292519943366,
        ),
        LinkSpec(
            "arm_elbow_flex",
            (-0.11257, -0.028, 1.73763e-16),
            (0.707107, -5.98613e-17, -2.58051e-17, 0.707107),
            (0.0, 0.0, 1.0),
            -1.69,
            1.69,
        ),
        LinkSpec(
            "arm_wrist_flex",
            (-0.1349, 0.0052, 3.62355e-17),
            (0.707107, 9.58722e-16, -7.51313e-16, -0.707107),
            (0.0, 0.0, 1.0),
            -1.6580628494556928,
            1.6580627293335335,
        ),
        LinkSpec(
            "arm_wrist_roll",
            (5.55112e-17, -0.0611, 0.0181),
            (0.0172091, -0.0172091, 0.706897, 0.706897),
            (0.0, 0.0, 1.0),
            -2.7438472969992493,
            2.841206309382605,
        ),
    )
    EE_POS = (-0.0079, -0.000218, -0.098127)
    EE_QUAT_WXYZ = (0.0, 0.0, 1.0, 0.0)
    WRIST_CAMERA_POS = (-0.003, 0.052, -0.048)
    WRIST_CAMERA_QUAT_WXYZ = (-0.688984, 0.159064, 0.159064, 0.688984)
    WRIST_CAMERA_FOVY_DEG = 65.0
    FRONT_CAMERA_POS = (0.111, 0.0, 0.063092)
    FRONT_CAMERA_QUAT_WXYZ = (-0.53366, -0.463904, 0.463904, 0.53366)
    FRONT_CAMERA_FOVY_DEG = 65.0
    WORKSPACE_ENVELOPE_M = {
        "x_m": (-0.42, 0.55),
        "y_m": (-0.45, 0.45),
        "z_m": (-0.06, 0.65),
        "max_reach_m": 0.48,
        "shoulder_origin_m": (0.03894 + 0.0388353, 0.0, 0.095492 + 0.0624),
    }

    def front_camera_pose(self, *, frame: str = "base") -> np.ndarray:
        """Return ``T_<frame>_from_front_camera`` ``(4, 4)`` static chassis camera transform."""
        t_base_cam = make_transform(self.FRONT_CAMERA_POS, self.FRONT_CAMERA_QUAT_WXYZ)
        if frame == "base":
            return t_base_cam
        if frame == "arm_base":
            return invert_transform(self._base_offset) @ t_base_cam
        raise ValueError(f"unsupported frame {frame!r}")


def _positional_sigma_min(kin: SerialArmKinematics, q_rad: np.ndarray, *, frame: str) -> float:
    j_pos = kin.jacobian(q_rad, frame=frame)[:3, :]
    sv = np.linalg.svd(j_pos, compute_uv=False)
    return float(sv[-1]) if sv.size else 0.0


def solve_ik(
    kin: SerialArmKinematics,
    target_pos_m: Sequence[float] | np.ndarray,
    q_init_rad: Sequence[float] | np.ndarray | None = None,
    *,
    target_rot: np.ndarray | None = None,
    rot_weight: float = 0.25,
    frame: str = "base",
    reach_tolerance_m: float = 0.005,
    ik_damping: float = 1e-4,
    ik_max_step_rad: float = 0.15,
    ik_restarts: int = 8,
    ik_iterations: int = 200,
    ik_seed: int = 20261020,
    min_sigma: float = 1e-3,
    envelope_m: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic multi-restart damped-least-squares IK with limit/envelope/singularity guards."""
    limits = kin.LIMITS_RAD
    n_joints = len(kin.LINKS)
    if q_init_rad is None:
        q0 = np.clip(np.zeros(n_joints, dtype=np.float64), limits[:, 0], limits[:, 1])
    else:
        try:
            q0 = _as_vec(q_init_rad, n_joints, "q_init_rad")
        except ValueError as exc:
            return {
                "ok": False,
                "q_rad": np.zeros(n_joints, dtype=np.float64),
                "joints_rad": kin.array_to_q_dict(np.zeros(n_joints), unit="rad"),
                "joints_deg": kin.array_to_q_dict(np.zeros(n_joints), unit="deg"),
                "error_m": float("inf"),
                "sigma_min": 0.0,
                "ee_pose": np.eye(4, dtype=np.float64),
                "reason": str(exc),
                "frame": frame,
            }
        q0 = np.clip(q0, limits[:, 0], limits[:, 1])

    try:
        target = _as_vec(target_pos_m, 3, "target_pos_m")
    except ValueError as exc:
        pose0 = kin.fk(q0, frame=frame)
        return {
            "ok": False,
            "q_rad": q0,
            "joints_rad": kin.array_to_q_dict(q0, unit="rad"),
            "joints_deg": kin.array_to_q_dict(q0, unit="deg"),
            "error_m": float("inf"),
            "sigma_min": _positional_sigma_min(kin, q0, frame=frame),
            "ee_pose": pose0,
            "reason": str(exc),
            "frame": frame,
        }

    if target_rot is not None:
        rot_t = np.asarray(target_rot, dtype=np.float64)
        if rot_t.shape != (3, 3) or not np.isfinite(rot_t).all():
            pose0 = kin.fk(q0, frame=frame)
            return {
                "ok": False,
                "q_rad": q0,
                "joints_rad": kin.array_to_q_dict(q0, unit="rad"),
                "joints_deg": kin.array_to_q_dict(q0, unit="deg"),
                "error_m": float("inf"),
                "sigma_min": _positional_sigma_min(kin, q0, frame=frame),
                "ee_pose": pose0,
                "reason": "invalid_target_rotation",
                "frame": frame,
            }
    else:
        rot_t = None

    if not kin.in_workspace_envelope(target, envelope_m=envelope_m, frame=frame):
        pose0 = kin.fk(q0, frame=frame)
        return {
            "ok": False,
            "q_rad": q0,
            "joints_rad": kin.array_to_q_dict(q0, unit="rad"),
            "joints_deg": kin.array_to_q_dict(q0, unit="deg"),
            "error_m": float(np.linalg.norm(target - pose0[:3, 3])),
            "sigma_min": _positional_sigma_min(kin, q0, frame=frame),
            "ee_pose": pose0,
            "reason": "outside_workspace_envelope",
            "frame": frame,
        }

    rng = np.random.default_rng(int(ik_seed))
    restarts = max(1, int(ik_restarts))
    iterations = max(1, int(ik_iterations))
    damping = float(ik_damping)
    max_step = float(ik_max_step_rad)
    tol = float(reach_tolerance_m)
    min_sig = float(min_sigma)

    best_well: tuple[float, float, np.ndarray, np.ndarray] | None = None
    best_any: tuple[float, float, np.ndarray, np.ndarray] | None = None

    for trial in range(restarts):
        q = q0.copy() if trial == 0 else rng.uniform(limits[:, 0], limits[:, 1])
        for _ in range(iterations):
            pose = kin.fk(q, frame=frame)
            pos_err = target - pose[:3, 3]
            err_m = float(np.linalg.norm(pos_err))
            jac = kin.jacobian(q, frame=frame)
            j_pos = jac[:3, :]
            if err_m <= tol * 0.2 and rot_t is None:
                sig = float(np.linalg.svd(j_pos, compute_uv=False)[-1])
                if sig >= min_sig:
                    break
            if rot_t is None:
                a = j_pos @ j_pos.T + damping * np.eye(3, dtype=np.float64)
                step = j_pos.T @ np.linalg.solve(a, pos_err)
            else:
                r_err = _matrix_to_rotvec(rot_t @ pose[:3, :3].T)
                j_w = np.vstack([j_pos, float(rot_weight) * jac[3:, :]])
                e_w = np.concatenate([pos_err, float(rot_weight) * r_err])
                a = j_w @ j_w.T + damping * np.eye(6, dtype=np.float64)
                step = j_w.T @ np.linalg.solve(a, e_w)
            step = np.clip(step, -max_step, max_step)
            q = np.clip(q + step, limits[:, 0], limits[:, 1])

        pose = kin.fk(q, frame=frame)
        err_m = float(np.linalg.norm(target - pose[:3, 3]))
        sig = _positional_sigma_min(kin, q, frame=frame)
        cand = (err_m, sig, q.copy(), pose.copy())
        if best_any is None or err_m < best_any[0]:
            best_any = cand
        if sig >= min_sig and (best_well is None or err_m < best_well[0]):
            best_well = cand
        if trial == 0 and err_m <= tol and sig >= min_sig and kin.in_limits(q):
            break
        if err_m <= tol and sig >= min_sig and kin.in_limits(q):
            break

    chosen = best_well if best_well is not None else best_any
    assert chosen is not None
    err_best, sig_best, q_best, pose_best = chosen

    ok = True
    reason = "ok"
    if err_best > tol:
        ok = False
        reason = "unreachable_tolerance"
    elif sig_best < min_sig:
        ok = False
        reason = "near_singularity"
    elif not kin.in_limits(q_best):
        ok = False
        reason = "joint_limits_exceeded"

    return {
        "ok": ok,
        "q_rad": q_best,
        "joints_rad": kin.array_to_q_dict(q_best, unit="rad"),
        "joints_deg": kin.array_to_q_dict(q_best, unit="deg"),
        "error_m": float(err_best),
        "sigma_min": float(sig_best),
        "ee_pose": pose_best,
        "reason": reason,
        "frame": frame,
    }


def solve_delta_ik(
    kin: SerialArmKinematics,
    delta_xyz_m: Sequence[float] | np.ndarray,
    q_cur_rad: Sequence[float] | np.ndarray,
    *,
    frame: str = "base",
    **kwargs: Any,
) -> dict[str, Any]:
    """Compute target pose from ``kin.fk(q_cur_rad) + delta_xyz_m`` and solve DLS IK."""
    q_cur = _as_vec(q_cur_rad, len(kin.LINKS), "q_cur_rad")
    delta = _as_vec(delta_xyz_m, 3, "delta_xyz_m")
    cur_pose = kin.fk(q_cur, frame=frame)
    target = cur_pose[:3, 3] + delta
    return solve_ik(kin, target, q_cur, frame=frame, **kwargs)


def fk_reachability_mask(
    kin: SerialArmKinematics,
    T_base_from_camera: np.ndarray,
    *,
    width: int,
    height: int,
    fovy_deg: float | None = None,
    fx: float | None = None,
    fy: float | None = None,
    cx: float | None = None,
    cy: float | None = None,
    convention: Literal["opengl", "ros_optical"] = "opengl",
    camera: str = "camera",
    grid_rows: int = 16,
    grid_cols: int = 16,
    samples: int = 729,
    seed: int = 20261020,
) -> dict[str, Any]:
    """Project sampled FK workspace points into the camera plane to form a base-frame reachability mask."""
    if convention not in ("opengl", "ros_optical"):
        raise ValueError(f"unsupported convention {convention!r}")
    if isinstance(grid_rows, (bool, np.bool_)) or not isinstance(grid_rows, (int, np.integer)):
        raise ValueError("grid_rows must be an integer in [1, 64]")
    if isinstance(grid_cols, (bool, np.bool_)) or not isinstance(grid_cols, (int, np.integer)):
        raise ValueError("grid_cols must be an integer in [1, 64]")
    rows = int(grid_rows)
    cols = int(grid_cols)
    if rows < 1 or rows > 64 or cols < 1 or cols > 64:
        raise ValueError(f"grid_rows and grid_cols must be in [1, 64], got ({rows}, {cols})")
    w = _coerce_int(width, "width")
    h = _coerce_int(height, "height")
    fx_v, fy_v, cx_v, cy_v = _resolve_intrinsics(
        width=w, height=h, fovy_deg=fovy_deg, fx=fx, fy=fy, cx=cx, cy=cy
    )
    t_bc = _validate_se3(T_base_from_camera)
    t_cb = invert_transform(t_bc)

    rng = np.random.default_rng(int(seed))
    limits = kin.LIMITS_RAD
    n_samples = max(2, int(samples))
    q_list = [
        np.clip(np.zeros(len(kin.LINKS), dtype=np.float64), limits[:, 0], limits[:, 1]),
        0.5 * (limits[:, 0] + limits[:, 1]),
    ]
    if n_samples > 2:
        rand_q = rng.uniform(limits[:, 0], limits[:, 1], size=(n_samples - 2, len(kin.LINKS)))
        q_all = np.vstack([np.asarray(q_list, dtype=np.float64), rand_q])
    else:
        q_all = np.asarray(q_list[:n_samples], dtype=np.float64)

    pts_base = np.array([kin.fk(q, frame="base")[:3, 3] for q in q_all], dtype=np.float64)
    origin = np.asarray(kin.WORKSPACE_ENVELOPE_M.get("shoulder_origin_m", (0.0, 0.0, 0.0)), dtype=np.float64)
    radii = np.linalg.norm(pts_base - origin, axis=1)
    workspace_envelope_m = {
        "x_m": [float(pts_base[:, 0].min()), float(pts_base[:, 0].max())],
        "y_m": [float(pts_base[:, 1].min()), float(pts_base[:, 1].max())],
        "z_m": [float(pts_base[:, 2].min()), float(pts_base[:, 2].max())],
        "max_reach_m": float(radii.max()),
    }

    pts_h = np.hstack([pts_base, np.ones((pts_base.shape[0], 1), dtype=np.float64)])
    pts_cam = (pts_h @ t_cb.T)[:, :3]

    mask = np.zeros((rows, cols), dtype=np.int32)
    us: list[float] = []
    vs: list[float] = []
    for x_c, y_c, z_c in pts_cam:
        if convention == "opengl":
            depth = -float(z_c)
            if depth <= 1e-4:
                continue
            u = cx_v + fx_v * float(x_c) / depth
            v = cy_v - fy_v * float(y_c) / depth
        else:
            depth = float(z_c)
            if depth <= 1e-4:
                continue
            u = cx_v + fx_v * float(x_c) / depth
            v = cy_v + fy_v * float(y_c) / depth
        if 0.0 <= u < float(w) and 0.0 <= v < float(h):
            us.append(u)
            vs.append(v)
            c = min(cols - 1, max(0, int((u / float(w)) * cols)))
            r = min(rows - 1, max(0, int((v / float(h)) * rows)))
            mask[r, c] = 1

    reachable_cells = [[int(r), int(c)] for r, c in np.argwhere(mask > 0)]
    pixel_bounds = (
        {
            "u_min": float(min(us)),
            "u_max": float(max(us)),
            "v_min": float(min(vs)),
            "v_max": float(max(vs)),
        }
        if us
        else None
    )

    return {
        "ok": True,
        "camera": str(camera),
        "width": w,
        "height": h,
        "grid_rows": rows,
        "grid_cols": cols,
        "mask": mask.tolist(),
        "reachable_cells": reachable_cells,
        "pixel_bounds": pixel_bounds,
        "workspace_envelope_m": workspace_envelope_m,
        "frame": "base",
    }
