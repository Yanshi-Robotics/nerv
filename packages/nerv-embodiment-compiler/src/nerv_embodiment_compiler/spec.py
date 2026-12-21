"""Parametric, slot-decoupled EmbodimentSpec v2 schema for NERV 2.0.0."""
from __future__ import annotations

from collections.abc import Mapping
import copy
import hashlib
import math
import os
from pathlib import Path
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import yaml

from nerv_runtime_sdk.dof import (
    CameraOpticalFrame,
    DoFGroup,
    DoFPartitionSpec,
    DriveMode,
    normalize_quat_wxyz,
)
from nerv_runtime_sdk.license_firewall import (
    LicenseAuditReport,
    LicenseFirewall,
    ProvenanceAssetRecord,
    TargetPool,
)

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
_JOINT_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


def _finite_vec(values: tuple[float, ...], label: str) -> tuple[float, ...]:
    for i, val in enumerate(values):
        if isinstance(val, bool) or not math.isfinite(float(val)):
            raise ValueError(f"{label}[{i}] must be finite, got {val!r}")
    return tuple(float(v) for v in values)


class JointDefSpec(BaseModel):
    """Canonical joint, physical limit, and actuator drive specification."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2)
    joint_type: Literal["hinge", "slide", "continuous"] = "hinge"
    axis: tuple[float, float, float] = (0.0, 0.0, 1.0)
    pos_m: tuple[float, float, float] = (0.0, 0.0, 0.0)
    limits_si: tuple[float, float] = (-3.14159, 3.14159)
    velocity_limit_si: float = Field(gt=0.0, default=3.0)
    effort_limit_si: float = Field(gt=0.0, default=30.0)
    default_pos_si: float = 0.0
    damping: float = Field(ge=0.0, default=1.0)
    armature: float = Field(ge=0.0, default=0.01)
    frictionloss: float = Field(ge=0.0, default=0.1)
    drive_mode: DriveMode = DriveMode.POSITION_ACTUATOR
    kp: float = Field(ge=0.0, default=120.0)
    kd: float = Field(ge=0.0, default=8.0)
    link_name: str = ""
    link_length_m: float = Field(gt=0.0, default=0.16)
    link_radius_m: float = Field(gt=0.0, default=0.038)
    link_mass_kg: float = Field(gt=0.0, default=0.85)
    link_dir: tuple[float, float, float] = (0.0, 0.0, -1.0)
    color_rgba: tuple[float, float, float, float] = (0.76, 0.78, 0.81, 1.0)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not _JOINT_RE.fullmatch(value):
            raise ValueError(f"Joint name must be snake_case: {value!r}")
        return value

    @model_validator(mode="after")
    def _check_joint(self) -> JointDefSpec:
        ax = _finite_vec(self.axis, f"{self.name}.axis")
        norm = math.sqrt(sum(c * c for c in ax))
        if norm <= 1e-9:
            raise ValueError(f"Joint {self.name!r} axis must be non-zero")
        self.axis = (ax[0] / norm, ax[1] / norm, ax[2] / norm)
        ld = _finite_vec(self.link_dir, f"{self.name}.link_dir")
        ld_norm = math.sqrt(sum(c * c for c in ld))
        if ld_norm <= 1e-9:
            raise ValueError(f"Joint {self.name!r} link_dir must be non-zero")
        self.link_dir = (ld[0] / ld_norm, ld[1] / ld_norm, ld[2] / ld_norm)
        _finite_vec(self.pos_m, f"{self.name}.pos_m")
        lo, hi = self.limits_si
        if self.joint_type != "continuous" and lo >= hi:
            raise ValueError(f"Joint {self.name!r} limits_si lower ({lo}) must be < upper ({hi})")
        if not self.link_name:
            self.link_name = f"{self.name}_link"
        return self


class LegChainSpec(BaseModel):
    """Articulated leg chain for bipedal embodiments."""

    model_config = ConfigDict(extra="forbid")

    side: Literal["left", "right"]
    hip_mount_pos_m: tuple[float, float, float]
    joints: list[JointDefSpec] = Field(min_length=1)
    foot_size_lwh_m: tuple[float, float, float] = (0.18, 0.075, 0.028)
    foot_mass_kg: float = Field(gt=0.0, default=0.65)
    foot_friction: tuple[float, float, float] = (0.95, 0.005, 0.0005)


class BaseSlotSpec(BaseModel):
    """Chassis & mobility base slot (wheeled, bipedal, or fixed pedestal)."""

    model_config = ConfigDict(extra="forbid")

    module: str = Field(min_length=1)
    kinematic_class: Literal[
        "fixed_base",
        "diff_drive",
        "holonomic_omni",
        "swerve_omni",
        "bipedal_wbc",
        "quadrotor",
    ]
    root_link_name: str = "base_link"
    floating_base: bool = True
    start_height_m: float = Field(ge=0.0, default=0.0)
    length_m: float = Field(gt=0.0)
    width_m: float = Field(gt=0.0)
    height_m: float = Field(gt=0.0)
    mass_kg: float = Field(gt=0.0)
    com_z_m: float = Field(ge=-0.25, le=1.5)
    wheel_radius_m: float | None = Field(default=None, gt=0.0)
    wheel_track_m: float | None = Field(default=None, gt=0.0)
    wheel_width_m: float = Field(gt=0.0, default=0.045)
    wheel_friction: tuple[float, float, float] = (0.95, 0.005, 0.0005)
    caster_positions_xy_m: list[tuple[float, float]] = Field(default_factory=list)
    caster_radius_m: float = Field(gt=0.0, default=0.03)
    caster_friction: tuple[float, float, float] = (0.02, 0.001, 0.0005)
    wheel_joints: list[JointDefSpec] = Field(default_factory=list)
    legs: list[LegChainSpec] = Field(default_factory=list)
    max_linear_x_m_s: float = Field(ge=0.0, default=0.8)
    max_linear_y_m_s: float = Field(ge=0.0, default=0.0)
    max_angular_z_rad_s: float = Field(ge=0.0, default=1.2)
    visual_color_rgba: tuple[float, float, float, float] = (0.86, 0.88, 0.90, 1.0)
    accent_color_rgba: tuple[float, float, float, float] = (0.16, 0.22, 0.30, 1.0)


class TorsoSlotSpec(BaseModel):
    """Torso / vertical lift column / waist articulation slot."""

    model_config = ConfigDict(extra="forbid")

    module: str = Field(min_length=1)
    kind: Literal["fixed", "prismatic_lift", "articulated_4dof", "articulated_6dof", "humanoid_waist"]
    mount_pos_m: tuple[float, float, float]
    dimensions_lwh_m: tuple[float, float, float]
    mass_kg: float = Field(gt=0.0)
    max_payload_kg: float = Field(gt=0.0, default=35.0)
    lift_stroke_m: float = Field(ge=0.0, default=0.0)
    joints: list[JointDefSpec] = Field(default_factory=list)
    arm_mount_left_pos_m: tuple[float, float, float]
    arm_mount_right_pos_m: tuple[float, float, float]
    head_mount_pos_m: tuple[float, float, float]
    visual_color_rgba: tuple[float, float, float, float] = (0.82, 0.84, 0.87, 1.0)


class ForceTorqueSensorSpec(BaseModel):
    """6-axis wrist force/torque (F/T) sensor descriptor."""

    model_config = ConfigDict(extra="forbid")

    sensor_id: str = "ft:wrist_right"
    site_name: str = "right_wrist_ft_site"
    pos_m: tuple[float, float, float] = (0.0, 0.0, 0.055)
    rate_hz: float = Field(gt=0.0, default=500.0)
    max_force_n: float = Field(gt=0.0, default=50.0)
    max_torque_nm: float = Field(gt=0.0, default=10.0)


class ArmSlotSpec(BaseModel):
    """Manipulator arm slot mounted onto torso left/right flange."""

    model_config = ConfigDict(extra="forbid")

    module: str = Field(min_length=1)
    side: Literal["left", "right"]
    prefix: str = Field(min_length=1)
    mount_flange: str = Field(min_length=1)
    rated_payload_kg: float = Field(gt=0.0)
    ee_site_name: str = Field(min_length=1)
    ee_site_offset_m: tuple[float, float, float] = (0.0, 0.0, -0.08)
    joints: list[JointDefSpec] = Field(min_length=1)
    wrist_ft_sensor: ForceTorqueSensorSpec | None = None


class EndEffectorSlotSpec(BaseModel):
    """End-effector slot (parallel jaw gripper or multi-DoF dexterous hand)."""

    model_config = ConfigDict(extra="forbid")

    module: str = Field(min_length=1)
    side: Literal["left", "right"]
    kind: Literal["parallel_gripper", "dexterous_hand"] = "parallel_gripper"
    prefix: str = Field(min_length=1)
    mount_flange: str = Field(min_length=1)
    joints: list[JointDefSpec] = Field(min_length=1)
    closed_q_rad: float = 0.0
    open_q_rad: float = 0.04
    max_opening_m: float = Field(gt=0.0, default=0.085)
    finger_length_m: float = Field(gt=0.0, default=0.08)
    grip_friction: tuple[float, float, float] = (1.15, 0.008, 0.0005)
    condim: int = Field(ge=3, le=6, default=6)
    tactile_taxels: int = Field(ge=0, default=0)


class Lidar3DSpec(BaseModel):
    """3D LiDAR sensor descriptor (zero 2D planar LiDAR dependency)."""

    model_config = ConfigDict(extra="forbid")

    sensor_id: str = "lidar:points_3d"
    module: str = "sensor/lidar_3d_generic"
    parent_link: str = "base_link"
    pos_m: tuple[float, float, float] = (0.16, 0.0, 0.30)
    range_m: tuple[float, float] = (0.10, 40.0)
    scan_hz: float = Field(gt=0.0, default=10.0)
    channels: int = Field(ge=16, default=32)


class ImuSpec(BaseModel):
    """6-axis IMU sensor descriptor."""

    model_config = ConfigDict(extra="forbid")

    sensor_id: str = "imu:base"
    parent_link: str = "base_link"
    pos_m: tuple[float, float, float] = (0.0, 0.0, 0.05)
    rate_hz: float = Field(gt=0.0, default=200.0)


class HeadSensorSlotSpec(BaseModel):
    """Articulated or fixed head sensor suite (RGB-D + optional 3D LiDAR + IMU)."""

    model_config = ConfigDict(extra="forbid")

    module: str = Field(min_length=1)
    mount_flange: str = "torso:head_mount"
    dimensions_lwh_m: tuple[float, float, float] = (0.18, 0.22, 0.16)
    mass_kg: float = Field(gt=0.0, default=1.4)
    eye_height_z_m: float = Field(gt=0.0)
    joints: list[JointDefSpec] = Field(default_factory=list)
    lidar_3d: Lidar3DSpec | None = None
    imu: ImuSpec = Field(default_factory=ImuSpec)


class CameraSlotSpec(BaseModel):
    """Explicit camera sensor slot with optical-frame and modality-honesty invariants."""

    model_config = ConfigDict(extra="forbid")

    sensor_id: str = Field(min_length=1)
    stream_key: str = Field(min_length=1)
    mjcf_camera: str = Field(min_length=1)
    parent_link: str = Field(min_length=1)
    is_articulated_mount: bool = True
    optical_frame: CameraOpticalFrame = CameraOpticalFrame.OPENCV_RDF
    native_sim_optical_frame: CameraOpticalFrame = CameraOpticalFrame.OPENGL_RUB
    resolution_px: tuple[int, int] = (640, 480)
    fps: int = Field(gt=0, default=30)
    fovy_deg: float = Field(gt=10.0, lt=160.0, default=62.0)
    pos_m: tuple[float, float, float] = (0.08, 0.0, 0.02)
    quat_wxyz: tuple[float, float, float, float] = (0.5, -0.5, 0.5, -0.5)
    has_hardware_depth: bool = True
    depth_range_m: tuple[float, float] | None = (0.20, 6.0)

    @model_validator(mode="after")
    def _validate_camera(self) -> CameraSlotSpec:
        self.quat_wxyz = normalize_quat_wxyz(self.quat_wxyz, canonical_hemisphere=True)
        w, h = self.resolution_px
        if w <= 0 or h <= 0:
            raise ValueError(f"Camera {self.sensor_id!r} resolution must be positive")
        if not self.has_hardware_depth and self.depth_range_m is not None:
            raise ValueError(
                f"Camera {self.sensor_id!r} cannot declare depth_range_m when has_hardware_depth=False"
            )
        return self


class KinematicsSpec(BaseModel):
    """Named postures and whole-body kinematic capability parameters."""

    model_config = ConfigDict(extra="forbid")

    stow_posture_rad: dict[str, float] = Field(default_factory=dict)
    default_posture_rad: dict[str, float] = Field(default_factory=dict)
    standing_height_m: float = Field(gt=0.0)
    arm_reach_nominal_m: float = Field(gt=0.0)
    workspace_samples: int = Field(ge=64, le=8192, default=512)
    supports_wbc_squat: bool = False
    squat_z_drop_m: float = Field(ge=0.0, default=0.0)


class ClearanceEnvelopeSpec(BaseModel):
    """Physical footprint, doorway passage, and mass budget envelope."""

    model_config = ConfigDict(extra="forbid")

    nominal_lwh_m: tuple[float, float, float]
    swept_width_m: float = Field(gt=0.0)
    stowed_arm_max_width_m: float = Field(gt=0.0)
    inscribed_radius_m: float = Field(gt=0.0)
    circumscribed_radius_m: float = Field(gt=0.0)
    min_doorway_straight_m: float = Field(gt=0.0)
    estimated_total_mass_kg: float = Field(gt=0.0)


class UpstreamSourceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    commit: str = "canonical-v2"
    spdx_license: str = Field(min_length=1)


class PerMeshLicenseRecord(BaseModel):
    """Per-mesh Gate 1 SPDX provenance record (mandatory for audited third-party mesh fleets)."""

    model_config = ConfigDict(extra="forbid")

    mesh_id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    spdx_license: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    file_path: str | None = None
    attach_link: str | None = None
    upstream_url: str = ""
    audited_by: str = "gate1_spdx_audit"


class UpstreamIngestSpec(BaseModel):
    """Official upstream vendor URDF/MJCF source ingestion configuration."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["upstream_urdf", "upstream_mjcf", "hybrid_urdf_mjcf"] = "hybrid_urdf_mjcf"
    mjcf_source: str | None = None
    urdf_source: str | None = None
    require_official_cad: bool = True
    passive_mimic_joints: dict[str, dict[str, Any]] = Field(default_factory=dict)


class EmbodimentProvenanceSpec(BaseModel):
    """Cryptographic provenance block audited via ``nerv_runtime_sdk.license_firewall``."""

    model_config = ConfigDict(extra="forbid")

    spdx_license: str = Field(min_length=1)
    license_tier: TargetPool = "commercial_clean"
    license_file: str = "LICENSE"
    physical_calibration_status: str = "datasheet_kinematics_verified"
    upstream_sources: list[UpstreamSourceSpec] = Field(min_length=1)
    per_mesh_licenses: list[PerMeshLicenseRecord] = Field(default_factory=list)


class ConventionsSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_frame: Literal["base_link", "pelvis"] = "base_link"
    axes: Literal["FLU"] = "FLU"
    quaternion_order: Literal["wxyz"] = "wxyz"
    units: dict[str, str] = Field(
        default_factory=lambda: {
            "length": "m",
            "angle": "rad",
            "force": "N",
            "torque": "N*m",
            "mass": "kg",
        }
    )


class EmbodimentSpecV2(BaseModel):
    """Canonical slot-decoupled NERV 2.0.0 robot embodiment specification."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2] = 2
    embodiment_id: str
    family: Literal[
        "mobile_bimanual",
        "wheeled_humanoid",
        "bipedal_humanoid",
        "fixed_bimanual",
        "fixed_arm",
        "quadruped",
        "aerial",
    ]
    label: str = Field(min_length=1)
    label_zh: str = ""
    version: str = "2.0.0"
    tier: Literal["tier0", "tier1", "tier2", "tier3"] = "tier0"
    tagline: str = ""
    tagline_zh: str = ""
    description: str = ""
    description_zh: str = ""
    conventions: ConventionsSpec = Field(default_factory=ConventionsSpec)

    base: BaseSlotSpec
    torso: TorsoSlotSpec
    arms: dict[Literal["left", "right"], ArmSlotSpec]
    end_effectors: dict[Literal["left", "right"], EndEffectorSlotSpec]
    head_sensor_slot: HeadSensorSlotSpec
    cameras: list[CameraSlotSpec] = Field(min_length=1)
    dof_partitions: DoFPartitionSpec
    kinematics: KinematicsSpec
    clearance_envelope: ClearanceEnvelopeSpec
    provenance: EmbodimentProvenanceSpec
    upstream_ingest: UpstreamIngestSpec | None = None

    @field_validator("embodiment_id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        if not _ID_RE.fullmatch(value):
            raise ValueError(f"Invalid embodiment_id: {value!r}")
        return value

    def all_joints(self) -> list[tuple[DoFGroup, JointDefSpec]]:
        """Return every articulated joint paired with its canonical DoFGroup."""
        out: list[tuple[DoFGroup, JointDefSpec]] = []
        for leg in self.base.legs:
            for j in leg.joints:
                out.append((DoFGroup.LEGS_WBC, j))
        for j in self.base.wheel_joints:
            out.append((DoFGroup.BASE, j))
        for j in self.torso.joints:
            out.append((DoFGroup.TORSO, j))
        if "left" in self.arms:
            for j in self.arms["left"].joints:
                out.append((DoFGroup.LEFT_ARM, j))
        if "left" in self.end_effectors:
            for j in self.end_effectors["left"].joints:
                out.append((DoFGroup.LEFT_GRIPPER, j))
        if "right" in self.arms:
            for j in self.arms["right"].joints:
                out.append((DoFGroup.RIGHT_ARM, j))
        if "right" in self.end_effectors:
            for j in self.end_effectors["right"].joints:
                out.append((DoFGroup.RIGHT_GRIPPER, j))
        for j in self.head_sensor_slot.joints:
            out.append((DoFGroup.HEAD, j))
        return out

    @model_validator(mode="after")
    def _validate_cross_slot_invariants(self) -> EmbodimentSpecV2:
        if self.dof_partitions.embodiment_id != self.embodiment_id:
            raise ValueError(
                f"dof_partitions.embodiment_id ({self.dof_partitions.embodiment_id!r}) "
                f"must match embodiment_id ({self.embodiment_id!r})"
            )
        if self.dof_partitions.kinematic_class != self.base.kinematic_class:
            raise ValueError(
                f"dof_partitions.kinematic_class ({self.dof_partitions.kinematic_class!r}) "
                f"must match base.kinematic_class ({self.base.kinematic_class!r})"
            )

        # FLU handedness check: left arm mount Y > 0, right arm mount Y < 0.
        if "left" in self.arms and "right" in self.arms:
            if self.torso.arm_mount_left_pos_m[1] <= 0.0:
                raise ValueError(
                    f"FLU handedness violation: left arm mount Y must be > 0, got {self.torso.arm_mount_left_pos_m[1]}"
                )
            if self.torso.arm_mount_right_pos_m[1] >= 0.0:
                raise ValueError(
                    f"FLU handedness violation: right arm mount Y must be < 0, got {self.torso.arm_mount_right_pos_m[1]}"
                )

        # Unique joint names & exact parity with dof_partitions.
        declared = self.all_joints()
        joint_names = [j.name for _, j in declared]
        if len(joint_names) != len(set(joint_names)):
            raise ValueError("Duplicate joint names across embodiment slots")

        declared_by_group: dict[DoFGroup, list[str]] = {}
        for grp, j in declared:
            declared_by_group.setdefault(grp, []).append(j.name)

        partition_joints: set[str] = set()
        for grp, entry in self.dof_partitions.groups.items():
            partition_joints.update(entry.joints)
            if grp in declared_by_group and set(entry.joints) != set(declared_by_group[grp]):
                raise ValueError(
                    f"dof_partitions.groups[{grp.value!r}] joints {entry.joints} "
                    f"do not match slot joints {declared_by_group[grp]}"
                )

        if set(joint_names) != partition_joints:
            missing = sorted(set(joint_names) - partition_joints)
            extra = sorted(partition_joints - set(joint_names))
            raise ValueError(
                f"Mismatch between slot joints and dof_partitions: missing={missing}, extra={extra}"
            )

        # Unique camera sensor_id and stream_key.
        sids = [c.sensor_id for c in self.cameras]
        skeys = [c.stream_key for c in self.cameras]
        if len(sids) != len(set(sids)):
            raise ValueError("Duplicate camera sensor_id values")
        if len(skeys) != len(set(skeys)):
            raise ValueError("Duplicate camera stream_key values")

        # Structural payload budget on torso flange.
        upper_mass = self.head_sensor_slot.mass_kg
        for arm in self.arms.values():
            upper_mass += sum(j.link_mass_kg for j in arm.joints)
        for ee in self.end_effectors.values():
            upper_mass += sum(j.link_mass_kg for j in ee.joints)
        if upper_mass > self.torso.max_payload_kg:
            raise ValueError(
                f"Upper-body subtree mass ({upper_mass:.2f} kg) exceeds "
                f"torso.max_payload_kg ({self.torso.max_payload_kg:.2f} kg)"
            )

        return self

    def audit_provenance(
        self,
        *,
        target_pool: TargetPool = "commercial_clean",
        extra_records: list[ProvenanceAssetRecord] | None = None,
        base_dir: Path | str | None = None,
        verify_files: bool = False,
    ) -> LicenseAuditReport:
        """Audit embodiment upstream and per-mesh provenance through frozen ``LicenseFirewall``."""
        records: list[ProvenanceAssetRecord] = []
        for src in self.provenance.upstream_sources:
            src_digest = hashlib.sha256(
                f"{src.name}@{src.commit}:{src.spdx_license}:{src.repo}".encode("utf-8")
            ).hexdigest()
            records.append(
                ProvenanceAssetRecord(
                    asset_id=f"{self.embodiment_id}:{src.name}",
                    layer="robot",
                    source=src.name,
                    spdx_license=src.spdx_license,
                    sha256=src_digest,
                    upstream_url=src.repo,
                )
            )
        for mesh_rec in self.provenance.per_mesh_licenses:
            records.append(
                ProvenanceAssetRecord(
                    asset_id=f"{self.embodiment_id}:mesh:{mesh_rec.mesh_id}",
                    layer="robot",
                    source=mesh_rec.source,
                    spdx_license=mesh_rec.spdx_license,
                    sha256=mesh_rec.sha256,
                    file_path=mesh_rec.file_path,
                    upstream_url=mesh_rec.upstream_url,
                )
            )
        if extra_records:
            records.extend(extra_records)
        return LicenseFirewall.audit_manifest(
            records,
            target_pool=target_pool,
            base_dir=base_dir,
            verify_files=verify_files,
        )


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def _assert_no_symlink_under_root(
    lex_target: Path,
    root_lex: Path,
    root_res: Path,
    label: str,
) -> Path:
    """Ensure ``lex_target`` stays strictly inside ``root`` with zero symlink segments."""
    try:
        rel_from_root = lex_target.relative_to(root_lex)
    except ValueError as exc:
        raise ValueError(f"{label} escapes allowed embodiments root {root_res}: {lex_target}") from exc
    if ".." in rel_from_root.parts:
        raise ValueError(f"{label} traversal escapes allowed embodiments root {root_res}: {lex_target}")

    cur = root_res
    for part in rel_from_root.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"{label} contains forbidden symlink segment: {cur}")

    if not cur.exists() or not cur.is_file():
        raise FileNotFoundError(f"{label} file not found: {cur}")

    resolved = cur.resolve()
    try:
        resolved.relative_to(root_res)
    except ValueError as exc:
        raise ValueError(f"{label} resolved path escapes allowed embodiments root {root_res}: {resolved}") from exc
    return resolved


def _load_embodiment_raw_recursive(
    lex_path: Path,
    root_lex: Path,
    root_res: Path,
    visited: set[Path],
    label: str,
) -> dict[str, Any]:
    resolved = _assert_no_symlink_under_root(lex_path, root_lex, root_res, label)
    if resolved in visited:
        raise ValueError(f"Cyclic embodiment extends detected at {resolved}")
    visited.add(resolved)

    raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {resolved}")

    extends_rel = raw.pop("extends", None)
    if extends_rel is not None:
        if not isinstance(extends_rel, str) or not extends_rel.strip():
            raise ValueError(f"Invalid extends value in {resolved}: {extends_rel!r}")
        ext_path = Path(extends_rel)
        if ext_path.is_absolute():
            raise ValueError(f"Absolute extends path is forbidden in {resolved}: {extends_rel!r}")
        parent_lex = Path(os.path.normpath(str(lex_path.parent / ext_path)))
        parent_raw = _load_embodiment_raw_recursive(
            parent_lex,
            root_lex,
            root_res,
            visited,
            label=f"extends ({extends_rel!r})",
        )
        raw = _deep_merge(parent_raw, raw)
    return raw


def load_embodiment_spec(
    path: Path | str,
    *,
    allowed_root: Path | str | None = None,
) -> EmbodimentSpecV2:
    """Load an ``embodiment.yaml`` (supporting hardened, cycle-free ``extends`` inheritance)."""
    raw_input = Path(path)
    if raw_input.is_symlink():
        raise ValueError(f"Embodiment YAML path cannot be a symlink: {raw_input}")
    abs_input = raw_input if raw_input.is_absolute() else (Path.cwd() / raw_input)
    lex_input = Path(os.path.normpath(str(abs_input)))

    if allowed_root is None:
        root_lex = lex_input.parent.parent
    else:
        raw_root = Path(allowed_root)
        abs_root = raw_root if raw_root.is_absolute() else (Path.cwd() / raw_root)
        root_lex = Path(os.path.normpath(str(abs_root)))
    root_res = root_lex.resolve()

    raw = _load_embodiment_raw_recursive(
        lex_input,
        root_lex,
        root_res,
        visited=set(),
        label="embodiment.yaml",
    )
    return EmbodimentSpecV2.model_validate(raw)
