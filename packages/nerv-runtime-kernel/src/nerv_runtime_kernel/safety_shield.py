"""Non-bypassable Ring-0 SafetyShield enforcing deadman, 3D CBF, capsules, thermal & doorway limits."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math
import threading

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from nerv_runtime_sdk.dof import (
    ActuatorFrame,
    ControlCommand,
    DriveMode,
    SensorBundle,
)


@dataclass(frozen=True, slots=True)
class CapsuleSpec:
    """3D line-segment collision capsule attached to a robot link in ``base_link`` FLU."""

    name: str
    p0: tuple[float, float, float]
    p1: tuple[float, float, float]
    radius_m: float
    affected_joints: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DoorwayApproachContext:
    """Narrow-doorway clearance state evaluated by SafetyShield prior to corridor traversal."""

    approaching_doorway: bool = False
    doorway_width_m: float = 0.72
    current_swept_width_m: float = 0.50
    arms_stowed: bool = True


class SafetyShieldConfig(BaseModel):
    """Deterministic Ring-0 SafetyShield limits and CBF parameters."""

    model_config = ConfigDict(extra="forbid")

    deadman_ttl_ms: float = Field(default=400.0, gt=0.0, le=30_000.0)
    control_dt_s: float = Field(default=0.02, gt=0.0, le=1.0)
    robot_radius_m: float = Field(default=0.25, gt=0.0)
    robot_base_width_m: float = Field(default=0.50, gt=0.0)
    robot_height_m: float = Field(default=1.60, gt=0.0)
    wheel_track_m: float = Field(default=0.40, gt=0.0)
    wheel_radius_m: float = Field(default=0.08, gt=0.0)
    non_holonomic: bool | None = None
    cbf_d_stop_m: float = Field(default=0.20, ge=0.0)
    cbf_d_slow_m: float = Field(default=0.85, gt=0.0)
    cbf_gamma: float = Field(default=1.5, gt=0.0)
    max_base_linear_m_s: float = Field(default=0.8, gt=0.0)
    max_base_angular_rad_s: float = Field(default=1.2, gt=0.0)
    self_collision_min_clearance_m: float = Field(default=0.015, ge=0.0)
    self_collision_warn_clearance_m: float = Field(default=0.04, gt=0.0)
    min_doorway_margin_per_side_m: float = Field(default=0.04, ge=0.0)
    thermal_soft_limit_c: float = Field(default=65.0, gt=0.0)
    thermal_hard_limit_c: float = Field(default=80.0, gt=0.0)
    joint_limits: dict[str, tuple[float, float]] = Field(default_factory=dict)
    velocity_limits: dict[str, float] = Field(default_factory=dict)
    torque_limits: dict[str, float] = Field(default_factory=dict)
    expected_drive_modes: dict[str, DriveMode] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SafetyShieldTelemetry:
    """Structured per-cycle audit telemetry emitted by ``SafetyShield.filter()``."""

    timestamp_ns: int
    deadman_triggered: bool = False
    deadman_lag_ns: int = 0
    cbf_active: bool = False
    cbf_min_obstacle_clearance_m: float | None = None
    self_collision_blocked: bool = False
    min_capsule_clearance_m: float | None = None
    clamped_capsule_pairs: tuple[tuple[str, str], ...] = ()
    doorway_blocked: bool = False
    doorway_margin_per_side_m: float | None = None
    thermal_derate_scale: float = 1.0
    thermal_cutoff: bool = False
    clamped_joints: tuple[str, ...] = field(default_factory=tuple)
    hold_active: bool = False
    hold_reason: str = ""


def segment_distance_3d(
    a0: tuple[float, float, float] | np.ndarray,
    a1: tuple[float, float, float] | np.ndarray,
    b0: tuple[float, float, float] | np.ndarray,
    b1: tuple[float, float, float] | np.ndarray,
) -> float:
    """Exact analytical Euclidean distance between two closed 3D line segments ``[a0, a1]`` and ``[b0, b1]``."""
    p0 = np.asarray(a0, dtype=np.float64)
    p1 = np.asarray(a1, dtype=np.float64)
    q0 = np.asarray(b0, dtype=np.float64)
    q1 = np.asarray(b1, dtype=np.float64)

    u = p1 - p0
    v = q1 - q0
    w = p0 - q0
    a = float(np.dot(u, u))
    b = float(np.dot(u, v))
    c = float(np.dot(v, v))
    d = float(np.dot(u, w))
    e = float(np.dot(v, w))
    denom = a * c - b * b
    eps = 1e-12

    s_n: float
    s_d = denom
    t_n: float
    t_d = denom

    if denom < eps:
        s_n = 0.0
        s_d = 1.0
        t_n = e
        t_d = c
    else:
        s_n = b * e - c * d
        t_n = a * e - b * d
        if s_n < 0.0:
            s_n = 0.0
            t_n = e
            t_d = c
        elif s_n > s_d:
            s_n = s_d
            t_n = e + b
            t_d = c

    if t_n < 0.0:
        t_n = 0.0
        if -d < 0.0:
            s_n = 0.0
        elif -d > a:
            s_n = s_d
        else:
            s_n = -d
            s_d = a
    elif t_n > t_d:
        t_n = t_d
        if (-d + b) < 0.0:
            s_n = 0.0
        elif (-d + b) > a:
            s_n = s_d
        else:
            s_n = -d + b
            s_d = a

    sc = 0.0 if abs(s_n) < eps or abs(s_d) < eps else s_n / s_d
    tc = 0.0 if abs(t_n) < eps or abs(t_d) < eps else t_n / t_d
    diff = w + sc * u - tc * v
    return float(np.linalg.norm(diff))


def capsule_clearance_3d(cap_a: CapsuleSpec, cap_b: CapsuleSpec) -> float:
    """Signed surface-to-surface clearance (m) between two 3D capsules (negative = penetration)."""
    return segment_distance_3d(cap_a.p0, cap_a.p1, cap_b.p0, cap_b.p1) - (cap_a.radius_m + cap_b.radius_m)


_SQRT3_OVER_2 = 0.8660254037844386


def wheel_velocities_from_twist(
    twist_2d: tuple[float, float, float],
    *,
    num_wheels: int,
    wheel_radius_m: float = 0.08,
    wheel_track_m: float = 0.40,
    non_holonomic: bool | None = None,
) -> list[float] | None:
    """Exact inverse wheel kinematics ``(vx, vy, wz) -> [qd_wheel_0, ...]`` for 2/3/4-wheel bases.

    Returns ``None`` if ``num_wheels`` cannot be mapped safely so callers can fail closed.
    """
    vx, vy, wz = float(twist_2d[0]), float(twist_2d[1]), float(twist_2d[2])
    r = max(1e-4, float(wheel_radius_m))
    h = 0.5 * max(1e-4, float(wheel_track_m))
    is_non_holo = (num_wheels <= 2) if non_holonomic is None else bool(non_holonomic)
    if is_non_holo:
        vy = 0.0
    if num_wheels == 2:
        return [(vx - wz * h) / r, (vx + wz * h) / r]
    if num_wheels == 3 and not is_non_holo:
        return [
            (vx + wz * h) / r,
            (-0.5 * vx + _SQRT3_OVER_2 * vy + wz * h) / r,
            (-0.5 * vx - _SQRT3_OVER_2 * vy + wz * h) / r,
        ]
    if num_wheels == 4 and not is_non_holo:
        return [
            (vx - vy - wz * h) / r,
            (vx + vy + wz * h) / r,
            (vx + vy - wz * h) / r,
            (vx - vy + wz * h) / r,
        ]
    return None


def twist_from_wheel_velocities(
    wheel_qd_rad_s: Sequence[float],
    *,
    wheel_radius_m: float = 0.08,
    wheel_track_m: float = 0.40,
    non_holonomic: bool | None = None,
) -> tuple[float, float, float] | None:
    """Exact forward wheel kinematics ``[qd_wheel_0, ...] -> (vx, vy, wz)`` for 2/3/4-wheel bases.

    Returns ``None`` for unsupported wheel topologies so SafetyShield can fail closed.
    """
    n = len(wheel_qd_rad_s)
    r = max(1e-4, float(wheel_radius_m))
    h = 0.5 * max(1e-4, float(wheel_track_m))
    is_non_holo = (n <= 2) if non_holonomic is None else bool(non_holonomic)
    w = [float(v) for v in wheel_qd_rad_s]
    if n == 2:
        vx = 0.5 * r * (w[0] + w[1])
        wz = 0.5 * r * (w[1] - w[0]) / h
        return (vx, 0.0, wz)
    if n == 3 and not is_non_holo:
        vx = (r / 3.0) * (2.0 * w[0] - w[1] - w[2])
        vy = (r / (2.0 * _SQRT3_OVER_2)) * (w[1] - w[2])
        wz = (r / (3.0 * h)) * (w[0] + w[1] + w[2])
        return (vx, vy, wz)
    if n == 4 and not is_non_holo:
        vx = 0.25 * r * (w[0] + w[1] + w[2] + w[3])
        vy = 0.25 * r * (-w[0] + w[1] + w[2] - w[3])
        wz = 0.25 * r * (-w[0] + w[1] - w[2] + w[3]) / h
        return (vx, vy, wz)
    return None


class SafetyShield:
    """Leaf-lock (``L3_safety_shield_lock``) per-cycle deterministic safety filter.

    Enforces:
    - Per-joint ``DriveMode`` integrity (rejects mismatched firmware write modes).
    - ``< 1`` cycle deadman watchdog (expiry immediately clamps velocity to zero & holds).
    - 3D obstacle Control Barrier Function (CBF) velocity clamping permitting safe retreat.
    - Analytical 3D capsule-pair self-collision guard.
    - ``0.72 m`` narrow-doorway stow-width clearance gate.
    - Joint position, velocity, torque, and thermal derating/cutoff clamps.
    """

    def __init__(
        self,
        config: SafetyShieldConfig | None = None,
        *,
        capsule_pairs: Sequence[tuple[CapsuleSpec, CapsuleSpec]] = (),
    ) -> None:
        self._config = config or SafetyShieldConfig()
        if self._config.cbf_d_slow_m <= self._config.cbf_d_stop_m:
            raise ValueError("cbf_d_slow_m must strictly exceed cbf_d_stop_m")
        if self._config.thermal_hard_limit_c <= self._config.thermal_soft_limit_c:
            raise ValueError("thermal_hard_limit_c must strictly exceed thermal_soft_limit_c")

        # Leaf lock L3_safety_shield_lock: never acquires any other lock.
        self._shield_lock = threading.Lock()
        self._capsule_pairs: tuple[tuple[CapsuleSpec, CapsuleSpec], ...] = tuple(capsule_pairs)
        self._last_heartbeat_ns: int | None = None
        self._prev_q_target: dict[str, float] = {}
        self._last_telemetry: SafetyShieldTelemetry | None = None

    @property
    def config(self) -> SafetyShieldConfig:
        return self._config

    def record_heartbeat(self, now_mono_ns: int) -> None:
        """Record a fresh upstream command/supervision heartbeat timestamp."""
        with self._shield_lock:
            self._last_heartbeat_ns = int(now_mono_ns)

    def last_telemetry(self) -> SafetyShieldTelemetry | None:
        with self._shield_lock:
            return self._last_telemetry

    def _apply_3d_cbf(
        self,
        vx: float,
        vy: float,
        wz: float,
        obstacles_3d: Sequence[tuple[float, float, float]],
    ) -> tuple[float, float, float, bool, float | None]:
        cfg = self._config
        # Clamp nominal base velocities first.
        speed = math.hypot(vx, vy)
        if speed > cfg.max_base_linear_m_s and speed > 1e-9:
            scale = cfg.max_base_linear_m_s / speed
            vx *= scale
            vy *= scale
        wz = max(-cfg.max_base_angular_rad_s, min(cfg.max_base_angular_rad_s, wz))

        if not obstacles_3d:
            return vx, vy, wz, False, None

        cbf_active = False
        min_clearance: float | None = None
        orig_vx, orig_vy, orig_wz = vx, vy, wz
        active_obstacles: list[tuple[float, float, float, float]] = []

        for ox, oy, oz in obstacles_3d:
            if not (math.isfinite(ox) and math.isfinite(oy) and math.isfinite(oz)):
                continue
            # Filter strictly inside robot vertical collision band (ignores floor & high ceiling,
            # catches tables, shelves, chairs, walls, and dynamic obstacles!).
            if oz < 0.03 or oz > cfg.robot_height_m + 0.15:
                continue
            r = math.hypot(ox, oy)
            clearance = r - cfg.robot_radius_m
            if min_clearance is None or clearance < min_clearance:
                min_clearance = clearance
            if clearance >= cfg.cbf_d_slow_m:
                continue
            if r <= 1e-6:
                return 0.0, 0.0, 0.0, True, min_clearance
            nx = ox / r
            ny = oy / r
            if clearance <= cfg.cbf_d_stop_m:
                v_allowed = 0.0
            else:
                frac = (clearance - cfg.cbf_d_stop_m) / (cfg.cbf_d_slow_m - cfg.cbf_d_stop_m)
                v_allowed = min(
                    cfg.max_base_linear_m_s,
                    cfg.cbf_gamma * (clearance - cfg.cbf_d_stop_m),
                    cfg.max_base_linear_m_s * frac,
                )
            active_obstacles.append((nx, ny, clearance, v_allowed))

        # Two alternating half-space projections handle simultaneous corner/corridor obstacles cleanly.
        for _ in range(2):
            for nx, ny, clearance, v_allowed in active_obstacles:
                v_inward = vx * nx + vy * ny
                if v_inward > v_allowed:
                    excess = v_inward - v_allowed
                    vx -= excess * nx
                    vy -= excess * ny
                    cbf_active = True

        # Prevent spurious recoil: CBF clamping must never reverse the sign of a commanded axis.
        if cbf_active:
            cand_vx = 0.0 if (orig_vx >= 0.0 and vx < 0.0) or (orig_vx <= 0.0 and vx > 0.0) else vx
            cand_vy = 0.0 if (orig_vy >= 0.0 and vy < 0.0) or (orig_vy <= 0.0 and vy > 0.0) else vy
            if all((cand_vx * nx + cand_vy * ny) <= v_allowed + 1e-4 for nx, ny, _c, v_allowed in active_obstacles):
                vx, vy = cand_vx, cand_vy

        # Fail-closed residual check: if intersecting constraints cannot be satisfied simultaneously, halt.
        for nx, ny, clearance, v_allowed in active_obstacles:
            if (vx * nx + vy * ny) > v_allowed + 1e-4:
                vx, vy = 0.0, 0.0
                cbf_active = True
                break
        if any(clearance <= cfg.cbf_d_stop_m * 0.5 for _, _, clearance, _ in active_obstacles):
            wz *= 0.25
            cbf_active = True

        if abs(vx - orig_vx) > 1e-9 or abs(vy - orig_vy) > 1e-9 or abs(wz - orig_wz) > 1e-9:
            cbf_active = True
        return vx, vy, wz, cbf_active, min_clearance

    def filter(
        self,
        frame: ActuatorFrame,
        sensor_bundle: SensorBundle,
        now_mono_ns: int,
        *,
        obstacles_3d: Sequence[tuple[float, float, float]] = (),
        capsule_pairs: Sequence[tuple[CapsuleSpec, CapsuleSpec]] | None = None,
        doorway_context: DoorwayApproachContext | None = None,
        joint_temps_c: Mapping[str, float] | None = None,
        force_hold: bool = False,
        hold_reason: str = "",
    ) -> ControlCommand:
        """Apply all deterministic safety stages to ``frame`` and emit a filtered ``ControlCommand``."""
        cfg = self._config
        # Stage S0: Hard check per-joint drive_mode contract.
        if cfg.expected_drive_modes:
            for jname, mode in zip(frame.joint_names, frame.drive_modes, strict=True):
                expected = cfg.expected_drive_modes.get(jname)
                if expected is not None and mode != expected:
                    raise ValueError(
                        f"DriveMode mismatch on joint {jname!r}: expected {expected.value!r}, got {mode.value!r}"
                    )

        q_meas: dict[str, float] = {
            name: float(pos)
            for name, pos in zip(sensor_bundle.joint_names, sensor_bundle.joint_positions_rad, strict=False)
        }
        q_target = list(frame.q_target_rad)
        qd_target = list(frame.qd_target_rad_s)
        tau_ff = list(frame.tau_ff_nm)
        kp = list(frame.kp)
        kd = list(frame.kd)
        vx, vy, wz = frame.base_twist_cmd
        wheel_indices = [idx for idx, mode in enumerate(frame.drive_modes) if mode == DriveMode.VELOCITY_WHEEL]
        inferred_wheel_twist: tuple[float, float, float] | None = None
        wheel_inferred_primary = False
        wheel_unmappable = False
        if wheel_indices:
            raw_wheel_qd = [qd_target[idx] for idx in wheel_indices]
            wheel_nonzero = any(abs(w) > 1e-9 for w in raw_wheel_qd)
            if wheel_nonzero:
                inferred_wheel_twist = twist_from_wheel_velocities(
                    raw_wheel_qd,
                    wheel_radius_m=cfg.wheel_radius_m,
                    wheel_track_m=cfg.wheel_track_m,
                    non_holonomic=cfg.non_holonomic,
                )
                if inferred_wheel_twist is None:
                    wheel_unmappable = True
                elif (abs(vx) + abs(vy) + abs(wz)) <= 1e-9:
                    # Direct joint_vel wheel command with zero base_twist_cmd: infer physical twist.
                    vx, vy, wz = inferred_wheel_twist
                    wheel_inferred_primary = True

        deadman_ttl_ns = int(round(cfg.deadman_ttl_ms * 1_000_000))
        clamped_joints: list[str] = []

        with self._shield_lock:
            # Stage S1: < 1 cycle deadman watchdog.
            frame_lag_ns = max(0, now_mono_ns - frame.timestamp_ns)
            hb_lag_ns = (
                max(0, now_mono_ns - self._last_heartbeat_ns)
                if self._last_heartbeat_ns is not None
                else 0
            )
            deadman_lag_ns = max(frame_lag_ns, hb_lag_ns)
            deadman_triggered = deadman_lag_ns > deadman_ttl_ns
            active_hold = bool(force_hold or deadman_triggered)
            reason = hold_reason or ("deadman_ttl_expired" if deadman_triggered else "")

            # Stage S2: 3D obstacle CBF velocity clamping.
            pre_filter_twist = (vx, vy, wz)
            cbf_active = False
            cbf_min_clear: float | None = None
            wheel_cbf_triggered = False
            if not active_hold:
                vx, vy, wz, cbf_active, cbf_min_clear = self._apply_3d_cbf(vx, vy, wz, obstacles_3d)
                # Also guard against spoofed base_twist_cmd hiding hazardous wheel joint_vel.
                if inferred_wheel_twist is not None and not wheel_inferred_primary and obstacles_3d:
                    _wvx, _wvy, _wwz, w_cbf, w_min = self._apply_3d_cbf(
                        inferred_wheel_twist[0],
                        inferred_wheel_twist[1],
                        inferred_wheel_twist[2],
                        obstacles_3d,
                    )
                    if w_cbf:
                        wheel_cbf_triggered = True
                        cbf_active = True
                        if cbf_min_clear is None or (w_min is not None and w_min < cbf_min_clear):
                            cbf_min_clear = w_min
            else:
                vx, vy, wz = 0.0, 0.0, 0.0

            # Stage S3: Narrow-doorway stow-width gate (0.72 m bathroom door).
            doorway_blocked = False
            doorway_margin: float | None = None
            if doorway_context is not None and doorway_context.approaching_doorway:
                effective_width = max(cfg.robot_base_width_m, doorway_context.current_swept_width_m)
                doorway_margin = 0.5 * (doorway_context.doorway_width_m - effective_width)
                if (not doorway_context.arms_stowed) or doorway_margin < cfg.min_doorway_margin_per_side_m:
                    doorway_blocked = True
                    # Block forward corridor entry; allow retreating backward (vx < 0) safely.
                    if vx > 0.0:
                        vx = 0.0
                    vy = 0.0
                    wz = 0.0

            # Exact wheel-space re-projection from CBF/doorway-filtered (vx, vy, wz).
            # Never use scalar scaling (which leaves residual inward wheel velocity when vy/wz != 0).
            twist_modified = (
                abs(vx - pre_filter_twist[0]) > 1e-9
                or abs(vy - pre_filter_twist[1]) > 1e-9
                or abs(wz - pre_filter_twist[2]) > 1e-9
            )
            if wheel_indices:
                has_hazard = bool(active_hold or cbf_active or doorway_blocked or twist_modified or wheel_cbf_triggered)
                if active_hold or (
                    wheel_unmappable
                    and (bool(obstacles_3d) or (doorway_context is not None and doorway_context.approaching_doorway))
                ):
                    for idx in wheel_indices:
                        qd_target[idx] = 0.0
                        clamped_joints.append(frame.joint_names[idx])
                    if wheel_unmappable:
                        vx, vy, wz = 0.0, 0.0, 0.0
                        cbf_active = cbf_active or bool(obstacles_3d)
                elif has_hazard:
                    reproj = wheel_velocities_from_twist(
                        (vx, vy, wz),
                        num_wheels=len(wheel_indices),
                        wheel_radius_m=cfg.wheel_radius_m,
                        wheel_track_m=cfg.wheel_track_m,
                        non_holonomic=cfg.non_holonomic,
                    )
                    if reproj is None:
                        # Fail-closed when wheel topology cannot be inverted cleanly.
                        for idx in wheel_indices:
                            qd_target[idx] = 0.0
                            clamped_joints.append(frame.joint_names[idx])
                        vx, vy, wz = 0.0, 0.0, 0.0
                    else:
                        for idx, new_w in zip(wheel_indices, reproj, strict=True):
                            if abs(new_w - qd_target[idx]) > 1e-9:
                                qd_target[idx] = new_w
                                clamped_joints.append(frame.joint_names[idx])

            # Stage S4: Self-collision capsule-pair guard.
            active_capsules = self._capsule_pairs if capsule_pairs is None else tuple(capsule_pairs)
            min_cap_clear: float | None = None
            clamped_pairs: list[tuple[str, str]] = []
            blocked_capsule_joints: set[str] = set()
            warn_scale = 1.0
            for cap_a, cap_b in active_capsules:
                clr = capsule_clearance_3d(cap_a, cap_b)
                if min_cap_clear is None or clr < min_cap_clear:
                    min_cap_clear = clr
                if clr < cfg.self_collision_min_clearance_m:
                    clamped_pairs.append((cap_a.name, cap_b.name))
                    blocked_capsule_joints.update(cap_a.affected_joints)
                    blocked_capsule_joints.update(cap_b.affected_joints)
                elif clr < cfg.self_collision_warn_clearance_m:
                    span = max(1e-6, cfg.self_collision_warn_clearance_m - cfg.self_collision_min_clearance_m)
                    warn_scale = min(warn_scale, max(0.0, (clr - cfg.self_collision_min_clearance_m) / span))
            self_collision_blocked = len(clamped_pairs) > 0

            # Stage S5: Thermal derating / cutoff + joint pos / vel / torque clamps.
            thermal_scale = 1.0
            thermal_cutoff = False
            if joint_temps_c:
                raw_temps = [float(t) for t in joint_temps_c.values()]
                if any(not math.isfinite(t) for t in raw_temps):
                    thermal_scale = 0.0
                    thermal_cutoff = True
                    active_hold = True
                    reason = reason or "thermal_sensor_non_finite"
                    vx, vy, wz = 0.0, 0.0, 0.0
                else:
                    max_temp = max(raw_temps)
                    if max_temp >= cfg.thermal_hard_limit_c:
                        thermal_scale = 0.0
                        thermal_cutoff = True
                        active_hold = True
                        reason = reason or "thermal_hard_limit"
                        vx, vy, wz = 0.0, 0.0, 0.0
                    elif max_temp > cfg.thermal_soft_limit_c:
                        span = cfg.thermal_hard_limit_c - cfg.thermal_soft_limit_c
                        thermal_scale = max(0.0, min(1.0, 1.0 - (max_temp - cfg.thermal_soft_limit_c) / span))

            dt = cfg.control_dt_s
            for idx, (jname, mode) in enumerate(zip(frame.joint_names, frame.drive_modes, strict=True)):
                prev_q = self._prev_q_target.get(jname, q_meas.get(jname, 0.0))
                if active_hold or (self_collision_blocked and (not blocked_capsule_joints or jname in blocked_capsule_joints)):
                    if mode == DriveMode.VELOCITY_WHEEL:
                        q_target[idx] = math.nan
                        qd_target[idx] = 0.0
                    else:
                        hold_q = q_meas.get(jname, prev_q)
                        q_target[idx] = hold_q
                        qd_target[idx] = 0.0
                        tau_ff[idx] = 0.0
                    clamped_joints.append(jname)
                    continue

                # Apply thermal and self-collision warn scaling to velocity/torque.
                eff_scale = thermal_scale * (warn_scale if warn_scale < 1.0 else 1.0)
                if eff_scale < 1.0:
                    qd_target[idx] *= eff_scale
                    tau_ff[idx] *= eff_scale
                    if mode != DriveMode.VELOCITY_WHEEL and not math.isnan(q_target[idx]):
                        q_target[idx] = prev_q + eff_scale * (q_target[idx] - prev_q)
                    clamped_joints.append(jname)

                # Velocity clamp & position slew clamp.
                v_lim = cfg.velocity_limits.get(jname)
                if v_lim is not None and v_lim > 0.0:
                    if abs(qd_target[idx]) > v_lim:
                        qd_target[idx] = math.copysign(v_lim, qd_target[idx])
                        clamped_joints.append(jname)
                    if mode != DriveMode.VELOCITY_WHEEL and not math.isnan(q_target[idx]):
                        max_step = v_lim * dt
                        delta = q_target[idx] - prev_q
                        if abs(delta) > max_step:
                            q_target[idx] = prev_q + math.copysign(max_step, delta)
                            clamped_joints.append(jname)

                # Position limit clamp.
                q_lim = cfg.joint_limits.get(jname)
                if q_lim is not None and mode != DriveMode.VELOCITY_WHEEL and not math.isnan(q_target[idx]):
                    lo, hi = q_lim
                    if q_target[idx] < lo or q_target[idx] > hi:
                        q_target[idx] = max(lo, min(hi, q_target[idx]))
                        clamped_joints.append(jname)

                # Torque clamp.
                t_lim = cfg.torque_limits.get(jname)
                if t_lim is not None and t_lim >= 0.0 and abs(tau_ff[idx]) > t_lim:
                    tau_ff[idx] = math.copysign(t_lim, tau_ff[idx])
                    clamped_joints.append(jname)

                if mode != DriveMode.VELOCITY_WHEEL and not math.isnan(q_target[idx]):
                    self._prev_q_target[jname] = q_target[idx]

            telemetry = SafetyShieldTelemetry(
                timestamp_ns=now_mono_ns,
                deadman_triggered=deadman_triggered,
                deadman_lag_ns=deadman_lag_ns,
                cbf_active=cbf_active,
                cbf_min_obstacle_clearance_m=cbf_min_clear,
                self_collision_blocked=self_collision_blocked,
                min_capsule_clearance_m=min_cap_clear,
                clamped_capsule_pairs=tuple(clamped_pairs),
                doorway_blocked=doorway_blocked,
                doorway_margin_per_side_m=doorway_margin,
                thermal_derate_scale=thermal_scale,
                thermal_cutoff=thermal_cutoff,
                clamped_joints=tuple(dict.fromkeys(clamped_joints)),
                hold_active=active_hold,
                hold_reason=reason,
            )
            self._last_telemetry = telemetry

        safe_frame = ActuatorFrame(
            timestamp_ns=now_mono_ns,
            control_generation=frame.control_generation,
            joint_names=frame.joint_names,
            drive_modes=frame.drive_modes,
            q_target_rad=q_target,
            qd_target_rad_s=qd_target,
            tau_ff_nm=tau_ff,
            kp=kp,
            kd=kd,
            source_leases=dict(frame.source_leases),
            base_twist_cmd=(vx, vy, wz),
        )
        return ControlCommand(
            timestamp_ns=now_mono_ns,
            control_generation=frame.control_generation,
            actuator_frame=safe_frame,
            safety_filtered=True,
            hold_active=active_hold,
            source_id="kernel:safety_shield",
            lease_ids=dict(frame.source_leases),
        )
