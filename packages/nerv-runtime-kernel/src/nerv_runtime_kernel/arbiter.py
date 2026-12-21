"""Dual-regime WholeBodyArbiter lowering GroupCommands to per-joint ActuatorFrames."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import threading
from typing import Any, Protocol

from nerv_runtime_sdk.dof import (
    DOF_LOCK_ORDER,
    ActuatorFrame,
    CanonicalActionPacket,
    ControlCommand,
    DoFGroup,
    DoFPartitionSpec,
    DriveMode,
    GroupCommand,
    LeasePriority,
    SensorBundle,
)

from .lease_manager import DoFLeaseManager
from .safety_shield import wheel_velocities_from_twist


@dataclass(frozen=True, slots=True)
class ArbiterJointSpec:
    """Per-joint physical parameters loaded from compiled ``joint_map.json``."""

    name: str
    dof_group: DoFGroup
    drive_mode: DriveMode
    q_min: float
    q_max: float
    velocity_limit_si: float
    torque_limit_si: float
    default_pos_si: float
    kp: float
    kd: float


@dataclass(frozen=True, slots=True)
class ArbiterConfig:
    """Configuration governing wheeled hybrid and bipedal WBC synthesis."""

    engine: str = "nerv_mujoco"
    wheel_track_m: float = 0.40
    wheel_radius_m: float = 0.08
    control_dt_s: float = 0.02
    blend_duration_s: float = 0.10
    wbc_tilt_derate_start_rad: float = 0.25
    wbc_tilt_derate_end_rad: float = 0.55
    wbc_fall_tilt_rad: float = 0.80
    wbc_min_base_height_m: float = 0.18


class BalanceStabilizerProtocol(Protocol):
    """Always-on balance stabilization controller for bipedal/legged ``always_on_groups``."""

    def compute_targets(
        self,
        joint_specs: tuple[ArbiterJointSpec, ...],
        q_meas: Mapping[str, float],
        qd_meas: Mapping[str, float],
        base_twist_cmd: tuple[float, float, float],
        imu: Mapping[str, Any],
    ) -> tuple[list[float], list[float], list[float]]:
        """Return ``(q_target_rad, qd_target_rad_s, tau_ff_nm)`` for the always-on leg joints."""
        ...


class StandingBalanceStabilizer:
    """Deterministic PD standing posture stabilizer for always-on ``legs_wbc`` joints."""

    def __init__(self, *, damping_gain: float = 0.15) -> None:
        self._damping_gain = float(damping_gain)

    def compute_targets(
        self,
        joint_specs: tuple[ArbiterJointSpec, ...],
        q_meas: Mapping[str, float],
        qd_meas: Mapping[str, float],
        base_twist_cmd: tuple[float, float, float],
        imu: Mapping[str, Any],
    ) -> tuple[list[float], list[float], list[float]]:
        q_out: list[float] = []
        qd_out: list[float] = []
        tau_out: list[float] = []
        vx, _vy, _wz = base_twist_cmd
        for spec in joint_specs:
            # Nominal standing posture with bounded ankle/hip pitch lean feedforward.
            target = spec.default_pos_si
            if "ankle_pitch" in spec.name:
                target = max(spec.q_min, min(spec.q_max, spec.default_pos_si - 0.04 * vx))
            q_vel = float(qd_meas.get(spec.name, 0.0))
            tau_ff = max(-spec.torque_limit_si, min(spec.torque_limit_si, -self._damping_gain * q_vel))
            q_out.append(target)
            qd_out.append(0.0)
            tau_out.append(tau_ff)
        return q_out, qd_out, tau_out


def load_joint_specs_from_joint_map(
    joint_map: Mapping[str, Any],
    *,
    engine: str = "nerv_mujoco",
) -> tuple[ArbiterJointSpec, ...]:
    """Parse compiled ``joint_map.json`` into canonical ordered ``ArbiterJointSpec`` entries."""
    order = joint_map.get("canonical_order")
    joints_dict = joint_map.get("joints")
    if not isinstance(order, list) or not isinstance(joints_dict, Mapping) or not order:
        raise ValueError("joint_map must contain non-empty canonical_order and joints mapping")

    specs: list[ArbiterJointSpec] = []
    for name in order:
        entry = joints_dict.get(name)
        if not isinstance(entry, Mapping):
            raise ValueError(f"joint_map missing entry for canonical joint {name!r}")
        engines = entry.get("engines")
        if not isinstance(engines, Mapping) or engine not in engines:
            raise ValueError(f"joint_map joint {name!r} missing engine config {engine!r}")
        eng = engines[engine]
        limits = entry.get("limits_si", [-math.pi, math.pi])
        specs.append(
            ArbiterJointSpec(
                name=str(name),
                dof_group=DoFGroup(entry["dof_group"]),
                drive_mode=DriveMode(eng["drive_mode"]),
                q_min=float(limits[0]),
                q_max=float(limits[1]),
                velocity_limit_si=float(entry.get("velocity_limit_si", 4.0)),
                torque_limit_si=float(eng.get("tau_max", entry.get("torque_limit_si", 50.0))),
                default_pos_si=float(entry.get("default_pos_si", 0.0)),
                kp=float(eng.get("kp", 0.0)),
                kd=float(eng.get("kd", 0.0)),
            )
        )
    return tuple(specs)


def default_joint_specs_for_partition(partition: DoFPartitionSpec) -> tuple[ArbiterJointSpec, ...]:
    """Synthesize conservative default joint specs directly from a ``DoFPartitionSpec``."""
    specs: list[ArbiterJointSpec] = []
    for group in DOF_LOCK_ORDER:
        entry = partition.groups.get(group)
        if entry is None:
            continue
        for jname in entry.joints:
            is_wheel = group == DoFGroup.BASE and ("wheel" in jname or "base_twist_2d" in entry.control_modes)
            if is_wheel:
                drive_mode = DriveMode.VELOCITY_WHEEL
                kp, kd = 0.0, 12.0
                q_min, q_max = -1000.0, 1000.0
            elif group == DoFGroup.LEGS_WBC:
                drive_mode = DriveMode.IMPLICIT
                kp, kd = 200.0, 14.0
                q_min, q_max = -3.14, 3.14
            else:
                drive_mode = DriveMode.POSITION_ACTUATOR
                kp, kd = 120.0, 10.0
                q_min = entry.closed_q_rad if entry.closed_q_rad is not None else -3.14
                q_max = entry.open_q_rad if entry.open_q_rad is not None else 3.14
                if q_min > q_max:
                    q_min, q_max = q_max, q_min
            specs.append(
                ArbiterJointSpec(
                    name=jname,
                    dof_group=group,
                    drive_mode=drive_mode,
                    q_min=float(q_min),
                    q_max=float(q_max),
                    velocity_limit_si=6.0,
                    torque_limit_si=80.0,
                    default_pos_si=0.0,
                    kp=kp,
                    kd=kd,
                )
            )
    return tuple(specs)


def _imu_tilt_angle_rad(imu: Mapping[str, Any]) -> float:
    """Compute upright tilt angle (rad) from ``wxyz`` IMU orientation quaternion."""
    quat = imu.get("orientation_wxyz") or imu.get("quat_wxyz")
    if not isinstance(quat, (list, tuple)) or len(quat) != 4:
        return 0.0
    w, x, y, z = (float(v) for v in quat)
    norm = math.sqrt(w * w + x * x + y * y + z * z)
    if norm <= 1e-9 or not math.isfinite(norm):
        return 0.0
    w, x, y, z = w / norm, x / norm, y / norm, z / norm
    # R[2, 2] = 1 - 2*(x^2 + y^2) equals cos(tilt_angle) between body +Z and world +Z.
    cos_tilt = max(-1.0, min(1.0, 1.0 - 2.0 * (x * x + y * y)))
    return math.acos(cos_tilt)


class WholeBodyArbiter:
    """Fuses leased per-group commands and always-on stabilizers into full-body ``ActuatorFrame``s.

    Lock ordering invariant (per ``KERNEL_LOCK_GRAPH``):
    - ``_blend_lock`` maps to ``L2_arbiter_blend_lock``.
    - All ``DoFLeaseManager`` calls (``L1_lease_table_lock``) execute strictly
      *before* acquiring ``_blend_lock`` — never nested in reverse.
    """

    def __init__(
        self,
        partition_spec: DoFPartitionSpec,
        lease_manager: DoFLeaseManager,
        *,
        joint_specs: tuple[ArbiterJointSpec, ...] | None = None,
        joint_map: Mapping[str, Any] | None = None,
        config: ArbiterConfig | None = None,
        balance_stabilizer: BalanceStabilizerProtocol | None = None,
    ) -> None:
        self._partition = partition_spec
        self._lease_manager = lease_manager
        self._config = config or ArbiterConfig()
        if joint_specs is not None:
            self._joint_specs = joint_specs
        elif joint_map is not None:
            self._joint_specs = load_joint_specs_from_joint_map(joint_map, engine=self._config.engine)
        else:
            self._joint_specs = default_joint_specs_for_partition(partition_spec)

        self._joint_index: dict[str, int] = {spec.name: idx for idx, spec in enumerate(self._joint_specs)}
        self._group_joint_indices: dict[DoFGroup, tuple[int, ...]] = {}
        for group, entry in partition_spec.groups.items():
            idxs = []
            for jname in entry.joints:
                if jname not in self._joint_index:
                    raise ValueError(
                        f"Partition joint {jname!r} (group {group.value!r}) missing from joint_specs"
                    )
                idxs.append(self._joint_index[jname])
            self._group_joint_indices[group] = tuple(idxs)

        self._always_on_groups = frozenset(lease_manager.always_on_groups)
        self._stabilizer: BalanceStabilizerProtocol = balance_stabilizer or StandingBalanceStabilizer()

        # L2_arbiter_blend_lock (strictly after L1_lease_table_lock; never calls L1 inside).
        self._blend_lock = threading.Lock()
        self._pending: dict[DoFGroup, GroupCommand] = {}
        self._last_safe_q: dict[str, float] = {spec.name: spec.default_pos_si for spec in self._joint_specs}
        self._last_group_lease: dict[DoFGroup, str] = {}
        self._group_blend_start_ns: dict[DoFGroup, int] = {}
        self._last_fallen_detected: bool = False
        self._last_upper_body_scale: float = 1.0
        self._rejected_count: int = 0

    @property
    def joint_specs(self) -> tuple[ArbiterJointSpec, ...]:
        return self._joint_specs

    @property
    def rejected_count(self) -> int:
        with self._blend_lock:
            return self._rejected_count

    @property
    def fallen_detected(self) -> bool:
        with self._blend_lock:
            return self._last_fallen_detected

    @property
    def upper_body_scale(self) -> float:
        with self._blend_lock:
            return self._last_upper_body_scale

    def _is_command_authorized(self, cmd: GroupCommand, now_mono_ns: int | None) -> bool:
        group = cmd.dof_group
        entry = self._partition.groups.get(group)
        if entry is None:
            return False
        if cmd.mode != "zero_hold" and cmd.mode not in entry.control_modes:
            return False

        # Validate active ownership via L1 (strictly outside L2).
        if not self._lease_manager.validate_write(
            cmd.lease_id,
            cmd.control_generation,
            cmd.lease_epoch,
            group,
            now_mono_ns=now_mono_ns,
        ):
            return False

        # Always-on groups (e.g. legs_wbc) can NEVER be overridden by normal user skills.
        if group in self._always_on_groups:
            active = self._lease_manager.snapshot_active_leases(now_mono_ns=now_mono_ns)
            holder = active.get(group)
            if holder is None or holder.lease_id != cmd.lease_id:
                return False
            if holder.priority < LeasePriority.SYSTEM_BALANCE:
                return False
        return True

    def submit(self, cmd: GroupCommand, *, now_mono_ns: int | None = None) -> bool:
        """Validate lease ownership and stage a per-group command for the next synthesis tick."""
        if not self._is_command_authorized(cmd, now_mono_ns):
            with self._blend_lock:
                self._rejected_count += 1
            return False
        blend_ts = cmd.timestamp_ns if now_mono_ns is None else now_mono_ns
        with self._blend_lock:
            prev_lease = self._last_group_lease.get(cmd.dof_group)
            if prev_lease != cmd.lease_id:
                self._last_group_lease[cmd.dof_group] = cmd.lease_id
                self._group_blend_start_ns[cmd.dof_group] = blend_ts
            self._pending[cmd.dof_group] = cmd
        return True

    def submit_packet(
        self,
        packet: CanonicalActionPacket,
        *,
        now_mono_ns: int | None = None,
    ) -> dict[DoFGroup, bool]:
        """Validate and submit every per-group command inside a ``CanonicalActionPacket``."""
        outcomes: dict[DoFGroup, bool] = {}
        for group, cmd in packet.group_commands.items():
            if cmd.control_generation != packet.control_generation:
                with self._blend_lock:
                    self._rejected_count += 1
                outcomes[group] = False
                continue
            outcomes[group] = self.submit(cmd, now_mono_ns=now_mono_ns)
        return outcomes

    def synthesize(self, sensor_bundle: SensorBundle, now_mono_ns: int) -> ActuatorFrame:
        """Synthesize a single deterministic full-body ``ActuatorFrame`` for the current kernel tick."""
        # Step 1: Read lease state from L1 strictly BEFORE acquiring L2 (_blend_lock).
        held = self._lease_manager.held
        active_leases = self._lease_manager.snapshot_active_leases(now_mono_ns=now_mono_ns)
        with self._blend_lock:
            pending_snap = dict(self._pending)

        valid_commands: dict[DoFGroup, GroupCommand] = {}
        stale_groups: list[DoFGroup] = []
        for group, cmd in pending_snap.items():
            if not held and self._lease_manager.validate_write(
                cmd.lease_id,
                cmd.control_generation,
                cmd.lease_epoch,
                group,
                now_mono_ns=now_mono_ns,
            ):
                valid_commands[group] = cmd
            else:
                stale_groups.append(group)

        # Build measured joint maps from SensorBundle.
        q_meas: dict[str, float] = {
            name: float(pos)
            for name, pos in zip(sensor_bundle.joint_names, sensor_bundle.joint_positions_rad, strict=False)
        }
        qd_meas: dict[str, float] = {
            name: float(vel)
            for name, vel in zip(sensor_bundle.joint_names, sensor_bundle.joint_velocities_rad_s, strict=False)
        }

        n = len(self._joint_specs)
        joint_names = tuple(spec.name for spec in self._joint_specs)
        drive_modes = tuple(spec.drive_mode for spec in self._joint_specs)
        q_target = [0.0] * n
        qd_target = [0.0] * n
        tau_ff = [0.0] * n
        kp = [spec.kp for spec in self._joint_specs]
        kd = [spec.kd for spec in self._joint_specs]
        source_leases: dict[DoFGroup, str] = {}
        base_twist_cmd: tuple[float, float, float] = (0.0, 0.0, 0.0)

        # Evaluate bipedal tilt stability envelope when always_on legs_wbc is present.
        tilt_rad = _imu_tilt_angle_rad(sensor_bundle.imu)
        base_height_m = sensor_bundle.base_odom.get("z")
        fallen = False
        upper_scale = 1.0
        if DoFGroup.LEGS_WBC in self._always_on_groups:
            if tilt_rad >= self._config.wbc_fall_tilt_rad or (
                base_height_m is not None and float(base_height_m) < self._config.wbc_min_base_height_m
            ):
                fallen = True
                upper_scale = 0.0
            elif tilt_rad >= self._config.wbc_tilt_derate_start_rad:
                span = max(1e-6, self._config.wbc_tilt_derate_end_rad - self._config.wbc_tilt_derate_start_rad)
                upper_scale = max(0.0, min(1.0, 1.0 - (tilt_rad - self._config.wbc_tilt_derate_start_rad) / span))

        with self._blend_lock:
            for g in stale_groups:
                self._pending.pop(g, None)
            self._last_fallen_detected = fallen
            self._last_upper_body_scale = upper_scale

            # Initialize safe hold baselines for all joints.
            for idx, spec in enumerate(self._joint_specs):
                if spec.drive_mode == DriveMode.VELOCITY_WHEEL:
                    q_target[idx] = math.nan
                    qd_target[idx] = 0.0
                else:
                    hold_q = q_meas.get(spec.name, self._last_safe_q[spec.name])
                    q_target[idx] = hold_q
                    qd_target[idx] = 0.0

            # Extract high-level base_twist_cmd first so legs_wbc can read it if present.
            base_cmd = valid_commands.get(DoFGroup.BASE)
            if base_cmd is not None and base_cmd.mode == "base_twist_2d":
                entry_base = self._partition.groups[DoFGroup.BASE]
                vx, vy, wz = base_cmd.values[0], base_cmd.values[1], base_cmd.values[2]
                if entry_base.non_holonomic:
                    vy = 0.0
                base_twist_cmd = (float(vx), float(vy), float(wz))

            # Lower each DoF group deterministically in canonical rank order.
            for group in DOF_LOCK_ORDER:
                idxs = self._group_joint_indices.get(group)
                if not idxs:
                    continue
                entry = self._partition.groups[group]
                group_specs = tuple(self._joint_specs[i] for i in idxs)

                # Always-on stabilization regime (cannot be overwritten by user skills).
                if group in self._always_on_groups:
                    holder = active_leases.get(group)
                    if holder is not None:
                        source_leases[group] = holder.lease_id
                    if held or fallen:
                        for i, spec in zip(idxs, group_specs, strict=True):
                            hold_q = q_meas.get(spec.name, self._last_safe_q[spec.name])
                            q_target[i] = hold_q
                            qd_target[i] = 0.0
                            tau_ff[i] = 0.0
                            self._last_safe_q[spec.name] = hold_q
                    else:
                        gq, gqd, gtau = self._stabilizer.compute_targets(
                            group_specs, q_meas, qd_meas, base_twist_cmd, sensor_bundle.imu
                        )
                        for i, qv, qdv, tv in zip(idxs, gq, gqd, gtau, strict=True):
                            q_target[i] = qv
                            qd_target[i] = qdv
                            tau_ff[i] = tv
                            self._last_safe_q[self._joint_specs[i].name] = qv
                    continue

                cmd = valid_commands.get(group)
                if cmd is None or held or fallen:
                    # Unleased / expired / held -> zero velocity for wheels, measured-pose hold for position joints.
                    for i, spec in zip(idxs, group_specs, strict=True):
                        if spec.drive_mode == DriveMode.VELOCITY_WHEEL:
                            q_target[i] = math.nan
                            qd_target[i] = 0.0
                        else:
                            hold_q = q_meas.get(spec.name, self._last_safe_q[spec.name])
                            q_target[i] = hold_q
                            qd_target[i] = 0.0
                            self._last_safe_q[spec.name] = hold_q
                    continue

                source_leases[group] = cmd.lease_id
                blend_start = self._group_blend_start_ns.get(group, now_mono_ns)
                blend_s = max(0.0, (now_mono_ns - blend_start) / 1e9)
                blend_alpha = (
                    1.0
                    if self._config.blend_duration_s <= 0.0 or blend_s >= self._config.blend_duration_s
                    else (3.0 * (blend_s / self._config.blend_duration_s) ** 2
                          - 2.0 * (blend_s / self._config.blend_duration_s) ** 3)
                )

                if cmd.mode == "base_twist_2d":
                    wheel_targets = wheel_velocities_from_twist(
                        base_twist_cmd,
                        num_wheels=len(idxs),
                        wheel_radius_m=self._config.wheel_radius_m,
                        wheel_track_m=self._config.wheel_track_m,
                        non_holonomic=entry.non_holonomic,
                    )
                    if wheel_targets is None:
                        wheel_targets = [0.0] * len(idxs)
                    for k, (i, spec) in enumerate(zip(idxs, group_specs, strict=True)):
                        w_val = wheel_targets[k] if k < len(wheel_targets) else 0.0
                        if spec.drive_mode == DriveMode.VELOCITY_WHEEL:
                            q_target[i] = math.nan
                            qd_target[i] = w_val
                        else:
                            qd_target[i] = w_val
                elif cmd.mode == "torso_z":
                    i = idxs[0]
                    spec = group_specs[0]
                    raw_z = max(spec.q_min, min(spec.q_max, float(cmd.values[0])))
                    prev = self._last_safe_q[spec.name]
                    blended = prev + blend_alpha * upper_scale * (raw_z - prev)
                    q_target[i] = blended
                    qd_target[i] = 0.0
                    self._last_safe_q[spec.name] = blended
                    # Preserve remaining articulated torso joints at their safe posture.
                    for extra_i, extra_spec in zip(idxs[1:], group_specs[1:], strict=True):
                        q_target[extra_i] = self._last_safe_q[extra_spec.name]
                        qd_target[extra_i] = 0.0
                elif cmd.mode == "gripper_norm":
                    lo = entry.closed_q_rad if entry.closed_q_rad is not None else group_specs[0].q_min
                    hi = entry.open_q_rad if entry.open_q_rad is not None else group_specs[0].q_max
                    for k, (i, spec) in enumerate(zip(idxs, group_specs, strict=True)):
                        norm_val = float(cmd.values[k] if k < len(cmd.values) else cmd.values[0])
                        target_q = lo + norm_val * (hi - lo)
                        q_target[i] = target_q
                        qd_target[i] = 0.0
                        self._last_safe_q[spec.name] = target_q
                elif cmd.mode in ("joint_pos", "dex_hand_q"):
                    if len(cmd.values) != len(idxs):
                        # Malformed vector length -> fail safe to measured-pose hold.
                        for i, spec in zip(idxs, group_specs, strict=True):
                            hold_q = q_meas.get(spec.name, self._last_safe_q[spec.name])
                            q_target[i] = hold_q
                            qd_target[i] = 0.0
                            self._last_safe_q[spec.name] = hold_q
                        continue
                    for val, i, spec in zip(cmd.values, idxs, group_specs, strict=True):
                        clamped = max(spec.q_min, min(spec.q_max, float(val)))
                        prev = self._last_safe_q[spec.name]
                        eff = prev + blend_alpha * upper_scale * (clamped - prev)
                        q_target[i] = eff
                        qd_target[i] = 0.0
                        kp[i] = spec.kp * cmd.stiffness_scale
                        self._last_safe_q[spec.name] = eff
                elif cmd.mode == "joint_vel":
                    if len(cmd.values) != len(idxs):
                        continue
                    dt = self._config.control_dt_s
                    for val, i, spec in zip(cmd.values, idxs, group_specs, strict=True):
                        v_eff = float(val) * upper_scale
                        if spec.drive_mode == DriveMode.VELOCITY_WHEEL:
                            q_target[i] = math.nan
                            qd_target[i] = v_eff
                        else:
                            cur_q = q_meas.get(spec.name, self._last_safe_q[spec.name])
                            next_q = max(spec.q_min, min(spec.q_max, cur_q + v_eff * dt))
                            q_target[i] = next_q
                            qd_target[i] = v_eff
                            self._last_safe_q[spec.name] = next_q
                else:
                    # zero_hold or fallback damped hold.
                    for i, spec in zip(idxs, group_specs, strict=True):
                        if spec.drive_mode == DriveMode.VELOCITY_WHEEL:
                            q_target[i] = math.nan
                            qd_target[i] = 0.0
                        else:
                            cur_q = q_meas.get(spec.name, self._last_safe_q[spec.name])
                            q_target[i] = cur_q
                            qd_target[i] = 0.0
                            self._last_safe_q[spec.name] = cur_q

        # Determine active control generation and preserve staleness of active user commands.
        gen = max(
            (c.control_generation for c in valid_commands.values()),
            default=max((lease.control_generation for lease in active_leases.values()), default=0),
        )
        if valid_commands and not held and not fallen:
            frame_ts_ns = min(now_mono_ns, min(c.timestamp_ns for c in valid_commands.values()))
        else:
            frame_ts_ns = now_mono_ns
        return ActuatorFrame(
            timestamp_ns=frame_ts_ns,
            control_generation=gen,
            joint_names=joint_names,
            drive_modes=drive_modes,
            q_target_rad=q_target,
            qd_target_rad_s=qd_target,
            tau_ff_nm=tau_ff,
            kp=kp,
            kd=kd,
            source_leases=source_leases,
            base_twist_cmd=base_twist_cmd,
        )

    def synthesize_command(
        self,
        sensor_bundle: SensorBundle,
        now_mono_ns: int,
        *,
        safety_shield: Any | None = None,
        source_id: str = "kernel:arbiter",
    ) -> ControlCommand:
        """Synthesize an ``ActuatorFrame`` and pass it through ``safety_shield`` when provided."""
        frame = self.synthesize(sensor_bundle, now_mono_ns)
        if safety_shield is not None:
            return safety_shield.filter(frame, sensor_bundle, now_mono_ns)
        return ControlCommand(
            timestamp_ns=now_mono_ns,
            control_generation=frame.control_generation,
            actuator_frame=frame,
            safety_filtered=False,
            hold_active=self._lease_manager.held or self.fallen_detected,
            source_id=source_id,
            lease_ids=dict(frame.source_leases),
        )
