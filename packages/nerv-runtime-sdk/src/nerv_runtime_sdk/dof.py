"""Canonical DoF partitions, lock hierarchy, control lowering chain, and MCAP topic contracts."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from enum import IntEnum, StrEnum
import math
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

UINT64_MAX = (1 << 64) - 1

FORBIDDEN_GT_KEYS: frozenset[str] = frozenset(
    {
        "world_xy",
        "yaw_world",
        "truth",
        "gt",
        "cat_gt_pos",
        "cam_xpos",
        "robot_base_pose_world",
        "privileged_gt",
        "object_poses_se3",
    }
)


def _validate_uint64_ns(value: Any, label: str = "timestamp_ns") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an unsigned 64-bit integer")
    if value < 0 or value > UINT64_MAX:
        raise ValueError(f"{label} out of uint64 bounds [0, {UINT64_MAX}]: {value}")
    return value


def _validate_finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{label} must be finite, got {value!r}")
    return out


class DoFGroup(StrEnum):
    """Canonical 9-rank orthogonal actuator partitions across wheeled, arm, and humanoid fleets."""

    LEGS_WBC = "legs_wbc"
    BASE = "base"
    TORSO = "torso"
    LEFT_ARM = "left_arm"
    LEFT_GRIPPER = "left_gripper"
    RIGHT_ARM = "right_arm"
    RIGHT_GRIPPER = "right_gripper"
    HEAD = "head"
    AUX = "aux"


DOF_LOCK_ORDER: tuple[DoFGroup, ...] = (
    DoFGroup.LEGS_WBC,
    DoFGroup.BASE,
    DoFGroup.TORSO,
    DoFGroup.LEFT_ARM,
    DoFGroup.LEFT_GRIPPER,
    DoFGroup.RIGHT_ARM,
    DoFGroup.RIGHT_GRIPPER,
    DoFGroup.HEAD,
    DoFGroup.AUX,
)

CANONICAL_LOCK_ORDER: tuple[DoFGroup, ...] = DOF_LOCK_ORDER

DOF_GROUP_RANK: dict[DoFGroup, int] = {group: idx for idx, group in enumerate(DOF_LOCK_ORDER)}


def canonical_dof_order(groups: Iterable[DoFGroup | str]) -> tuple[DoFGroup, ...]:
    """Validate, deduplicate, and sort DoF groups according to ``DOF_LOCK_ORDER``."""
    parsed: set[DoFGroup] = set()
    for item in groups:
        if isinstance(item, DoFGroup):
            parsed.add(item)
        elif isinstance(item, str):
            try:
                parsed.add(DoFGroup(item))
            except ValueError as exc:
                raise ValueError(f"Unknown DoFGroup: {item!r}") from exc
        else:
            raise ValueError(f"Invalid DoFGroup value: {item!r}")
    return tuple(sorted(parsed, key=lambda g: DOF_GROUP_RANK[g]))


KERNEL_LOCK_GRAPH: dict[str, tuple[str, ...]] = {
    "L0_lifecycle_lock": ("L1_lease_table_lock", "L2_arbiter_blend_lock", "L3_safety_shield_lock"),
    "L1_lease_table_lock": ("L2_arbiter_blend_lock",),
    "L2_arbiter_blend_lock": ("L3_safety_shield_lock",),
    "L3_safety_shield_lock": (),
    "L4_hal_io_lock": (),
    "L5_slam_map_lock": (),
    "L6_skill_registry_lock": ("L1_lease_table_lock",),
}


def assert_lock_graph_acyclic(graph: Mapping[str, Sequence[str]] = KERNEL_LOCK_GRAPH) -> list[str]:
    """Verify a lock acquisition DAG has zero cycles and return a valid topological order."""
    all_nodes: list[str] = list(graph.keys())
    seen_nodes = set(all_nodes)
    for targets in graph.values():
        for dst in targets:
            if dst not in seen_nodes:
                seen_nodes.add(dst)
                all_nodes.append(dst)

    state: dict[str, int] = {node: 0 for node in all_nodes}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []
    postorder: list[str] = []

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in graph.get(node, ()):
            if state[nxt] == 1:
                idx = stack.index(nxt)
                cycle = " -> ".join([*stack[idx:], nxt])
                raise ValueError(f"Cycle detected in lock graph: {cycle}")
            if state[nxt] == 0:
                dfs(nxt)
        stack.pop()
        state[node] = 2
        postorder.append(node)

    for node in all_nodes:
        if state[node] == 0:
            dfs(node)

    postorder.reverse()
    return postorder


class LeasePriority(IntEnum):
    """Strict total order governing DoF lease preemption eligibility."""

    IDLE_BACKGROUND = 0
    TELEOP_ASSIST = 10
    USER_SKILL = 20
    USER_TRACKER = 30
    HUMAN_TELEOP = 40
    SYSTEM_BALANCE = 80
    SAFETY_ESTOP = 100


class LeaseState(StrEnum):
    IDLE = "idle"
    ACTIVE = "active"
    PREEMPTING = "preempting"
    DRAINING = "draining"
    REVOKED = "revoked"
    EXPIRED = "expired"


class DriveMode(StrEnum):
    """Per-joint actuator drive modes supporting hybrid wheel and arm embodiments."""

    IMPLICIT = "implicit"
    EXPLICIT = "explicit"
    POSITION_ACTUATOR = "position_actuator"
    VELOCITY_WHEEL = "velocity_wheel"
    PHYSX_DRIVE = "physx_drive"
    SAPIEN_PD = "sapien_pd"


class CameraOpticalFrame(StrEnum):
    """Explicit camera optical frame convention."""

    OPENCV_RDF = "opencv_rdf"
    OPENGL_RUB = "opengl_rub"


_OPENGL_TO_OPENCV_MATRIX = np.diag([1.0, -1.0, -1.0, 1.0]).astype(np.float64)


def opengl_to_opencv_extrinsics(
    extrinsics: np.ndarray | Sequence[Sequence[float]] | None = None,
) -> np.ndarray:
    """Convert OpenGL RUB camera extrinsics to OpenCV RDF via ``T_rdf = T_rub @ diag(1, -1, -1, 1)``.

    When ``extrinsics`` is omitted, returns the constant ``(4, 4)`` basis conversion matrix
    ``diag(1, -1, -1, 1)``.
    """
    if extrinsics is None:
        return _OPENGL_TO_OPENCV_MATRIX.copy()
    arr = np.asarray(extrinsics, dtype=np.float64)
    if arr.shape != (4, 4):
        raise ValueError(f"extrinsics must have shape (4, 4), got {arr.shape}")
    if not np.all(np.isfinite(arr)):
        raise ValueError("extrinsics must contain only finite values")
    return arr @ _OPENGL_TO_OPENCV_MATRIX


def normalize_quat_wxyz(
    quat: Sequence[float] | np.ndarray,
    *,
    canonical_hemisphere: bool = False,
) -> tuple[float, float, float, float]:
    """Normalize a ``(w, x, y, z)`` quaternion to unit length, rejecting zero or non-finite inputs."""
    if isinstance(quat, np.ndarray):
        if quat.ndim != 1 or quat.shape[0] != 4:
            raise ValueError(f"quaternion must have 4 elements, got shape {quat.shape}")
        if quat.dtype == np.bool_:
            raise ValueError("quaternion elements must be numeric, not bool")
        raw = [float(v) for v in quat.tolist()]
    else:
        raw_seq = list(quat)
        if len(raw_seq) != 4:
            raise ValueError(f"quaternion must have 4 elements, got {len(raw_seq)}")
        raw = [_validate_finite_float(v, f"quat[{i}]") for i, v in enumerate(raw_seq)]

    for i, v in enumerate(raw):
        if not math.isfinite(v):
            raise ValueError(f"quat[{i}] must be finite")

    norm = math.sqrt(sum(v * v for v in raw))
    if not math.isfinite(norm) or norm <= 1e-12:
        raise ValueError("quaternion norm must be strictly positive")

    w, x, y, z = (v / norm for v in raw)
    if canonical_hemisphere and w < 0.0:
        w, x, y, z = -w, -x, -y, -z
    return (w, x, y, z)


class DoFGroupEntry(BaseModel):
    """Per-group actuator binding inside canonical ``dof_partitions.json``."""

    model_config = ConfigDict(extra="forbid")

    joints: list[str]
    control_modes: list[str] = Field(min_length=1)
    always_on: bool = False
    non_holonomic: bool = False
    ee_site: str | None = None
    closed_q_rad: float | None = None
    open_q_rad: float | None = None


class DoFPartitionSpec(BaseModel):
    """Canonical embodiment actuator partition schema (``schema_version = 2``)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2] = 2
    embodiment_id: str = Field(min_length=1)
    kinematic_class: Literal[
        "fixed_base",
        "diff_drive",
        "holonomic_omni",
        "swerve_omni",
        "bipedal_wbc",
        "quadrotor",
    ]
    always_on_groups: list[DoFGroup] = Field(default_factory=list)
    coupled_pairs: list[tuple[DoFGroup, DoFGroup, str]] = Field(default_factory=list)
    lock_order: list[DoFGroup] = Field(default_factory=lambda: list(DOF_LOCK_ORDER))
    groups: dict[DoFGroup, DoFGroupEntry]

    @model_validator(mode="after")
    def _validate_partitions(self) -> DoFPartitionSpec:
        seen_joints: dict[str, DoFGroup] = {}
        for group, entry in self.groups.items():
            for joint in entry.joints:
                if joint in seen_joints:
                    raise ValueError(
                        f"Joint {joint!r} assigned to multiple DoF groups: "
                        f"{seen_joints[joint].value!r} and {group.value!r}"
                    )
                seen_joints[joint] = group

        if len(set(self.lock_order)) != len(self.lock_order):
            raise ValueError("lock_order must not contain duplicate DoFGroup entries")
        ranks = [DOF_GROUP_RANK[g] for g in self.lock_order]
        if ranks != sorted(ranks):
            raise ValueError("lock_order must strictly preserve canonical DOF_LOCK_ORDER rank")

        for g in self.always_on_groups:
            if g not in self.groups:
                raise ValueError(f"always_on group {g.value!r} missing from groups")
            if not self.groups[g].always_on:
                raise ValueError(f"always_on group {g.value!r} must have entry.always_on=True")
        return self


class LeaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_id: str = Field(min_length=1)
    dof_groups: list[DoFGroup] = Field(min_length=1)
    control_generation: int = Field(ge=0)
    priority: LeasePriority = LeasePriority.USER_SKILL
    ttl_ms: float = Field(gt=0.0, le=30_000.0)
    preemptable: bool = True
    preempt_conflict_policy: Literal["fail_fast", "preempt_lower", "preempt_equal_or_lower"] = "fail_fast"

    @field_validator("dof_groups")
    @classmethod
    def _sort_groups(cls, value: list[DoFGroup]) -> list[DoFGroup]:
        return list(canonical_dof_order(value))


class DoFLease(BaseModel):
    """Revocable, TTL-bounded ownership lease over a canonically ordered set of DoF groups."""

    model_config = ConfigDict(extra="forbid")

    lease_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    dof_groups: tuple[DoFGroup, ...] = Field(min_length=1)
    control_generation: int = Field(ge=0)
    lease_epoch: int = Field(default=0, ge=0)
    priority: LeasePriority = LeasePriority.USER_SKILL
    ttl_ms: float = Field(gt=0.0, le=30_000.0)
    granted_mono_ns: int = Field(default=0, ge=0)
    deadline_mono_ns: int | None = None
    state: LeaseState = LeaseState.ACTIVE
    revoked: bool = False
    revoked_reason: str = ""
    revoked_mono_ns: int | None = None

    @field_validator("dof_groups", mode="before")
    @classmethod
    def _normalize_groups(cls, value: Any) -> tuple[DoFGroup, ...]:
        if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
            raise ValueError("dof_groups must be a non-empty sequence of DoFGroup values")
        ordered = canonical_dof_order(value)
        if not ordered:
            raise ValueError("dof_groups must contain at least one DoFGroup")
        return ordered

    @field_validator("ttl_ms")
    @classmethod
    def _finite_ttl(cls, value: float) -> float:
        return _validate_finite_float(value, "ttl_ms")

    @field_validator("granted_mono_ns", mode="before")
    @classmethod
    def _valid_granted_ns(cls, value: Any) -> int:
        return _validate_uint64_ns(value, "granted_mono_ns")

    @field_validator("deadline_mono_ns", mode="before")
    @classmethod
    def _valid_deadline_ns(cls, value: Any) -> int | None:
        if value is None:
            return None
        return _validate_uint64_ns(value, "deadline_mono_ns")

    @model_validator(mode="after")
    def _finalize_deadline(self) -> DoFLease:
        if self.deadline_mono_ns is None:
            self.deadline_mono_ns = self.granted_mono_ns + int(round(self.ttl_ms * 1_000_000))
        _validate_uint64_ns(self.deadline_mono_ns, "deadline_mono_ns")
        if self.deadline_mono_ns < self.granted_mono_ns:
            raise ValueError("deadline_mono_ns cannot precede granted_mono_ns")
        if self.revoked:
            self.state = LeaseState.REVOKED
        return self

    def covers(self, group: DoFGroup | str) -> bool:
        target = group if isinstance(group, DoFGroup) else DoFGroup(group)
        return target in self.dof_groups

    def is_expired(self, now_mono_ns: int) -> bool:
        now = _validate_uint64_ns(now_mono_ns, "now_mono_ns")
        if self.state == LeaseState.EXPIRED:
            return True
        assert self.deadline_mono_ns is not None
        return now > self.deadline_mono_ns

    def is_active(self, now_mono_ns: int) -> bool:
        return (
            not self.revoked
            and self.state == LeaseState.ACTIVE
            and not self.is_expired(now_mono_ns)
        )

    def revoke(self, reason: str = "revoked", now_mono_ns: int | None = None) -> DoFLease:
        if now_mono_ns is not None:
            _validate_uint64_ns(now_mono_ns, "now_mono_ns")
        self.revoked = True
        self.state = LeaseState.REVOKED
        self.revoked_reason = str(reason or "revoked")
        self.revoked_mono_ns = now_mono_ns
        return self

    def renew(self, ttl_ms: float, now_mono_ns: int) -> DoFLease:
        now = _validate_uint64_ns(now_mono_ns, "now_mono_ns")
        ttl = _validate_finite_float(ttl_ms, "ttl_ms")
        if ttl <= 0.0 or ttl > 30_000.0:
            raise ValueError("ttl_ms must be in (0.0, 30000.0]")
        if self.revoked or self.state != LeaseState.ACTIVE or self.is_expired(now):
            raise ValueError("cannot renew a revoked, inactive, or expired lease")
        self.ttl_ms = ttl
        self.deadline_mono_ns = now + int(round(ttl * 1_000_000))
        return self


LeaseGrant = DoFLease


class GroupCommand(BaseModel):
    """Per-DoF-group command emitted after slicing a ``CanonicalActionPacket``."""

    model_config = ConfigDict(extra="forbid")

    lease_id: str = Field(min_length=1)
    control_generation: int = Field(ge=0)
    lease_epoch: int = Field(default=0, ge=0)
    dof_group: DoFGroup
    timestamp_ns: int
    mode: Literal[
        "joint_pos",
        "joint_vel",
        "ee_pose_se3",
        "ee_delta_se3",
        "base_twist_2d",
        "torso_z",
        "gripper_norm",
        "dex_hand_q",
        "zero_hold",
    ]
    values: list[float]
    frame: Literal["base_link", "joint_space"] = "base_link"
    stiffness_scale: float = Field(default=1.0, ge=0.0, le=1.0)
    slew_profile: Literal["smooth", "crisp", "brake"] = "smooth"

    @field_validator("timestamp_ns", mode="before")
    @classmethod
    def _valid_ts(cls, value: Any) -> int:
        return _validate_uint64_ns(value, "timestamp_ns")

    @field_validator("values")
    @classmethod
    def _finite_values(cls, values: list[float]) -> list[float]:
        return [_validate_finite_float(v, f"values[{i}]") for i, v in enumerate(values)]

    @model_validator(mode="after")
    def _check_mode_values(self) -> GroupCommand:
        if self.mode == "gripper_norm":
            if not self.values:
                raise ValueError("gripper_norm requires at least one value in [0.0, 1.0]")
            for v in self.values:
                if v < 0.0 or v > 1.0:
                    raise ValueError(f"gripper_norm value {v} outside [0.0, 1.0]")
        elif self.mode == "base_twist_2d" and len(self.values) != 3:
            raise ValueError("base_twist_2d requires exactly 3 values (vx, vy, wz)")
        elif self.mode == "torso_z" and len(self.values) != 1:
            raise ValueError("torso_z requires exactly 1 scalar height value")
        return self


class CanonicalActionPacket(BaseModel):
    """Unified embodiment-agnostic multi-DoF command envelope."""

    model_config = ConfigDict(extra="forbid")

    timestamp_ns: int
    control_generation: int = Field(ge=0)
    source_id: str = Field(min_length=1)
    ttl_ms: float = Field(gt=0.0, le=30_000.0)
    group_commands: dict[DoFGroup, GroupCommand] = Field(min_length=1)

    @field_validator("timestamp_ns", mode="before")
    @classmethod
    def _valid_ts(cls, value: Any) -> int:
        return _validate_uint64_ns(value, "timestamp_ns")

    @field_validator("ttl_ms")
    @classmethod
    def _finite_ttl(cls, value: float) -> float:
        return _validate_finite_float(value, "ttl_ms")

    @model_validator(mode="after")
    def _check_group_keys(self) -> CanonicalActionPacket:
        for group, cmd in self.group_commands.items():
            if cmd.dof_group != group:
                raise ValueError(
                    f"group_commands key {group.value!r} does not match cmd.dof_group {cmd.dof_group.value!r}"
                )
        return self


class ActuatorFrame(BaseModel):
    """Full-body per-joint actuator target frame with explicit per-joint ``drive_modes``."""

    model_config = ConfigDict(extra="forbid")

    timestamp_ns: int
    control_generation: int = Field(ge=0)
    joint_names: tuple[str, ...] = Field(min_length=1)
    drive_modes: tuple[DriveMode, ...] = Field(min_length=1)
    q_target_rad: list[float]
    qd_target_rad_s: list[float]
    tau_ff_nm: list[float]
    kp: list[float]
    kd: list[float]
    source_leases: dict[DoFGroup, str] = Field(default_factory=dict)
    base_twist_cmd: tuple[float, float, float] = (0.0, 0.0, 0.0)

    @field_validator("timestamp_ns", mode="before")
    @classmethod
    def _valid_ts(cls, value: Any) -> int:
        return _validate_uint64_ns(value, "timestamp_ns")

    @field_validator("base_twist_cmd")
    @classmethod
    def _valid_twist(cls, value: tuple[float, float, float]) -> tuple[float, float, float]:
        return (
            _validate_finite_float(value[0], "base_twist_cmd[0]"),
            _validate_finite_float(value[1], "base_twist_cmd[1]"),
            _validate_finite_float(value[2], "base_twist_cmd[2]"),
        )

    @model_validator(mode="after")
    def _validate_vectors(self) -> ActuatorFrame:
        n = len(self.joint_names)
        if len(set(self.joint_names)) != n:
            raise ValueError("joint_names must not contain duplicates")
        for field_name, seq in (
            ("drive_modes", self.drive_modes),
            ("q_target_rad", self.q_target_rad),
            ("qd_target_rad_s", self.qd_target_rad_s),
            ("tau_ff_nm", self.tau_ff_nm),
            ("kp", self.kp),
            ("kd", self.kd),
        ):
            if len(seq) != n:
                raise ValueError(f"{field_name} length ({len(seq)}) must match joint_names length ({n})")

        for idx, (mode, q_val) in enumerate(zip(self.drive_modes, self.q_target_rad, strict=True)):
            if isinstance(q_val, bool):
                raise ValueError(f"q_target_rad[{idx}] must be float, not bool")
            if math.isinf(q_val):
                raise ValueError(f"q_target_rad[{idx}] must not be infinite")
            if math.isnan(q_val) and mode != DriveMode.VELOCITY_WHEEL:
                raise ValueError(f"q_target_rad[{idx}] may only be NaN for velocity_wheel joints")

        for field_name, seq in (
            ("qd_target_rad_s", self.qd_target_rad_s),
            ("tau_ff_nm", self.tau_ff_nm),
            ("kp", self.kp),
            ("kd", self.kd),
        ):
            for idx, val in enumerate(seq):
                _validate_finite_float(val, f"{field_name}[{idx}]")
                if field_name in ("kp", "kd") and val < 0.0:
                    raise ValueError(f"{field_name}[{idx}] must be non-negative")
        return self


class ControlCommand(BaseModel):
    """Final safety-filtered actuator command delivered to HAL or WorldAdapter."""

    model_config = ConfigDict(extra="forbid")

    timestamp_ns: int
    control_generation: int = Field(ge=0)
    actuator_frame: ActuatorFrame
    safety_filtered: bool = True
    hold_active: bool = False
    source_id: str = ""
    lease_ids: dict[DoFGroup, str] = Field(default_factory=dict)

    @field_validator("timestamp_ns", mode="before")
    @classmethod
    def _valid_ts(cls, value: Any) -> int:
        return _validate_uint64_ns(value, "timestamp_ns")


class CameraFrameMeta(BaseModel):
    """Per-camera sensor metadata inside ``SensorBundle`` enforcing modality honesty."""

    model_config = ConfigDict(extra="forbid")

    sensor_id: str = Field(min_length=1)
    stream_key: str = Field(min_length=1)
    optical_frame: CameraOpticalFrame = CameraOpticalFrame.OPENCV_RDF
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    has_hardware_depth: bool = False
    depth_present: bool = False
    intrinsics_k: tuple[float, float, float, float] | None = None
    transform_base_from_camera: list[list[float]] | None = None
    rgb_shm_key: str = ""
    depth_shm_key: str = ""

    @model_validator(mode="after")
    def _check_modality_honesty(self) -> CameraFrameMeta:
        if self.depth_present and not self.has_hardware_depth:
            raise ValueError(
                f"Modality violation on {self.sensor_id!r}: depth_present=True with has_hardware_depth=False"
            )
        if self.depth_shm_key and not self.has_hardware_depth:
            raise ValueError(
                f"Modality violation on {self.sensor_id!r}: depth_shm_key set with has_hardware_depth=False"
            )
        if self.intrinsics_k is not None:
            fx, fy, cx, cy = self.intrinsics_k
            for name, val in (("fx", fx), ("fy", fy), ("cx", cx), ("cy", cy)):
                _validate_finite_float(val, f"intrinsics_k.{name}")
            if fx <= 0.0 or fy <= 0.0:
                raise ValueError("intrinsics_k fx and fy must be positive")
        if self.transform_base_from_camera is not None:
            arr = np.asarray(self.transform_base_from_camera, dtype=np.float64)
            if arr.shape != (4, 4) or not np.all(np.isfinite(arr)):
                raise ValueError("transform_base_from_camera must be a finite 4x4 matrix")
        return self


def _scan_forbidden_gt_keys(obj: Any, path: str = "") -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_s = str(k)
            lower = key_s.lower()
            if lower in FORBIDDEN_GT_KEYS or lower.startswith("/gt/") or lower == "/gt":
                raise GroundTruthLeakageError(
                    f"Ground-truth key {key_s!r} is forbidden in SensorBundle at {path or 'root'}"
                )
            _scan_forbidden_gt_keys(v, f"{path}.{key_s}" if path else key_s)
    elif isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            _scan_forbidden_gt_keys(item, f"{path}[{i}]")


class SensorBundle(BaseModel):
    """Single canonical Agent-visible observation bundle (strictly zero ground truth)."""

    model_config = ConfigDict(extra="forbid")

    timestamp_ns: int
    sim_time_ns: int | None = None
    wall_time_ns: int | None = None
    step_index: int = Field(default=0, ge=0)
    episode_id: str = ""
    world_epoch: str = ""
    embodiment_id: str = ""
    joint_names: tuple[str, ...] = ()
    joint_positions_rad: list[float] = Field(default_factory=list)
    joint_velocities_rad_s: list[float] = Field(default_factory=list)
    joint_efforts_nm: list[float] = Field(default_factory=list)
    gripper_norm: dict[str, float] = Field(default_factory=dict)
    base_odom: dict[str, float] = Field(default_factory=dict)
    imu: dict[str, Any] = Field(default_factory=dict)
    cameras: dict[str, CameraFrameMeta] = Field(default_factory=dict)
    lidar_3d_present: bool = False
    tactile: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("timestamp_ns", mode="before")
    @classmethod
    def _valid_ts(cls, value: Any) -> int:
        return _validate_uint64_ns(value, "timestamp_ns")

    @field_validator("sim_time_ns", "wall_time_ns", mode="before")
    @classmethod
    def _valid_opt_ts(cls, value: Any) -> int | None:
        if value is None:
            return None
        return _validate_uint64_ns(value, "optional_timestamp_ns")

    @model_validator(mode="after")
    def _validate_bundle(self) -> SensorBundle:
        n = len(self.joint_names)
        for name, seq in (
            ("joint_positions_rad", self.joint_positions_rad),
            ("joint_velocities_rad_s", self.joint_velocities_rad_s),
            ("joint_efforts_nm", self.joint_efforts_nm),
        ):
            if seq and len(seq) != n:
                raise ValueError(f"{name} length ({len(seq)}) must match joint_names length ({n})")
            for idx, val in enumerate(seq):
                _validate_finite_float(val, f"{name}[{idx}]")

        for g_name, g_val in self.gripper_norm.items():
            val = _validate_finite_float(g_val, f"gripper_norm[{g_name!r}]")
            if val < 0.0 or val > 1.0:
                raise ValueError(f"gripper_norm[{g_name!r}]={val} outside [0.0, 1.0]")

        _scan_forbidden_gt_keys(self.base_odom, "base_odom")
        _scan_forbidden_gt_keys(self.imu, "imu")
        _scan_forbidden_gt_keys(self.tactile, "tactile")
        _scan_forbidden_gt_keys(self.metadata, "metadata")
        return self


# ---------------------------------------------------------------------------
# Frozen 16 canonical MCAP channels (12 DATA_PLANE + 1 META_PLANE + 3 GT_PLANE)
# ---------------------------------------------------------------------------
MCAP_TOPIC_CAMERA_VIDEO = "/sensor/camera/{stream_key}/video"
MCAP_TOPIC_CAMERA_DEPTH = "/sensor/camera/{stream_key}/depth"
MCAP_TOPIC_CAMERA_INFO = "/sensor/camera/{stream_key}/info"
MCAP_TOPIC_JOINT_STATES = "/sensor/joint_states"
MCAP_TOPIC_BASE_ODOM = "/sensor/base_odom"
MCAP_TOPIC_IMU = "/sensor/imu"
MCAP_TOPIC_LIDAR_POINTS = "/sensor/lidar/points"
MCAP_TOPIC_TACTILE = "/sensor/tactile/{hand}"
MCAP_TOPIC_ACTION_CMD = "/control/action_cmd"
MCAP_TOPIC_TELEOP_RAW_GOAL = "/teleop/raw_goal"
MCAP_TOPIC_TF_STATIC = "/tf_static"
MCAP_TOPIC_TF = "/tf"

MCAP_TOPIC_EPISODE_EVENTS = "/meta/episode_events"

MCAP_TOPIC_GT_WORLD_STATE = "/gt/world_state"
MCAP_TOPIC_GT_CONTACTS = "/gt/contacts"
MCAP_TOPIC_GT_TASK_PREDICATES = "/gt/task_predicates"

SENSOR_TOPICS: frozenset[str] = frozenset(
    {
        MCAP_TOPIC_CAMERA_VIDEO,
        MCAP_TOPIC_CAMERA_DEPTH,
        MCAP_TOPIC_CAMERA_INFO,
        MCAP_TOPIC_JOINT_STATES,
        MCAP_TOPIC_BASE_ODOM,
        MCAP_TOPIC_IMU,
        MCAP_TOPIC_LIDAR_POINTS,
        MCAP_TOPIC_TACTILE,
        MCAP_TOPIC_ACTION_CMD,
        MCAP_TOPIC_TELEOP_RAW_GOAL,
        MCAP_TOPIC_TF_STATIC,
        MCAP_TOPIC_TF,
    }
)

META_TOPICS: frozenset[str] = frozenset({MCAP_TOPIC_EPISODE_EVENTS})

GT_TOPICS: frozenset[str] = frozenset(
    {
        MCAP_TOPIC_GT_WORLD_STATE,
        MCAP_TOPIC_GT_CONTACTS,
        MCAP_TOPIC_GT_TASK_PREDICATES,
    }
)

ALL_MCAP_TOPICS: frozenset[str] = SENSOR_TOPICS | META_TOPICS | GT_TOPICS
assert len(ALL_MCAP_TOPICS) == 16


class GroundTruthLeakageError(ValueError):
    """Raised when privileged ``/gt/*`` topics or keys leak into a sensor/agent plane."""


def assert_no_gt_leakage(topic_list: Iterable[str]) -> None:
    """Fail closed if any topic in ``topic_list`` belongs to privileged ``/gt/*`` channels."""
    leaked: list[str] = []
    for raw in topic_list:
        if not isinstance(raw, str):
            raise TypeError(f"MCAP topic must be a string, got {type(raw).__name__}")
        norm = raw.strip().lower()
        segments = [seg for seg in norm.split("/") if seg]
        if (
            raw in GT_TOPICS
            or norm in GT_TOPICS
            or norm == "/gt"
            or norm.startswith("/gt/")
            or norm.startswith("gt/")
            or "gt" in segments
        ):
            leaked.append(raw)
    if leaked:
        raise GroundTruthLeakageError(
            "Privileged ground-truth topic leakage detected in sensor/agent plane: "
            + ", ".join(leaked)
        )
