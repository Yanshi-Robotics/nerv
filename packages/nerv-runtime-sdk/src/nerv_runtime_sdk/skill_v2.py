"""Skill OS v2 manifest, SHA-256 package integrity verification, and atomic reload contracts."""
from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
import hashlib
import hmac
import math
from pathlib import Path
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .dof import DoFGroup, LeasePriority, canonical_dof_order

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_FORBIDDEN_PICKLE_EXTS = frozenset({".pt", ".pth", ".pkl", ".pickle", ".ckpt"})


class SkillIntegrityError(ValueError):
    """Raised when a skill package fails cryptographic SHA-256 or path hygiene verification."""


class SkillRuntimeKind(StrEnum):
    """Supported execution backends for User-Space Skill Packages."""

    PARAMETRIC = "parametric"
    IBVS = "ibvs"
    ONNX_RL = "onnx_rl"
    EXPLOY_ONNX = "exploy_onnx"
    LEROBOT_VLA = "lerobot_vla"
    WAM = "wam"
    COMPOSITE_BT = "composite_bt"


class SkillLifecycleState(StrEnum):
    """Lifecycle states of a hot-swappable skill package inside the runtime registry."""

    UNLOADED = "unloaded"
    STAGED = "staged"
    DISABLED_UNVERIFIED = "disabled_unverified"
    ACTIVE = "active"
    DRAINING = "draining"
    FAILED = "failed"
    REVOKED = "revoked"


class SkillSafetyEnvelope(BaseModel):
    """Authoritative safety, leasing, and qualification bounds for a skill package."""

    model_config = ConfigDict(extra="forbid")

    required_dof_groups: tuple[DoFGroup, ...] = ()
    default_priority: LeasePriority = LeasePriority.USER_SKILL
    preemptable: bool = True
    max_duration_s: float = Field(default=60.0, gt=0.0, le=600.0)
    deadman_ttl_ms: float = Field(default=400.0, ge=50.0, le=5000.0)
    command_ranges: dict[str, tuple[float, float]] = Field(default_factory=dict)
    max_joint_vel_rad_s: float = Field(default=3.0, gt=0.0)
    max_contact_force_n: float | None = Field(default=None, gt=0.0)
    brake_margin_m: float = Field(default=0.25, ge=0.0)
    hold_settle_s: float = Field(default=1.5, gt=0.0)
    verified_modes: list[Literal["sim", "real"]] = Field(default_factory=lambda: ["sim"])
    allowed_transitions_from: list[str] | Literal["any_stopped"] = "any_stopped"

    @field_validator("required_dof_groups", mode="before")
    @classmethod
    def _normalize_dof_groups(cls, value: Any) -> tuple[DoFGroup, ...]:
        if value is None or value == () or value == []:
            return ()
        return canonical_dof_order(value)

    @field_validator("command_ranges")
    @classmethod
    def _validate_ranges(cls, ranges: dict[str, tuple[float, float]]) -> dict[str, tuple[float, float]]:
        for key, (lo, hi) in ranges.items():
            if not (math.isfinite(lo) and math.isfinite(hi)):
                raise ValueError(f"command_ranges[{key!r}] bounds must be finite")
            if lo > hi:
                raise ValueError(f"command_ranges[{key!r}] lower bound {lo} exceeds upper bound {hi}")
        return ranges


def _validate_rel_posix_path(rel_path: str) -> str:
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise SkillIntegrityError("sha256_tree paths must be non-empty relative strings")
    if "\\" in rel_path:
        raise SkillIntegrityError(f"sha256_tree path must use POSIX '/' separators: {rel_path!r}")
    p = Path(rel_path)
    if p.is_absolute() or ".." in p.parts:
        raise SkillIntegrityError(f"sha256_tree path escapes package root: {rel_path!r}")
    if p.suffix.lower() in _FORBIDDEN_PICKLE_EXTS:
        raise SkillIntegrityError(f"Unsafe pickle weight format forbidden in skill package: {rel_path!r}")
    return p.as_posix()


def compute_tree_sha256(
    package_root: Path | str,
    *,
    exclude: Iterable[str] = ("skill.yaml", "skill.json"),
) -> dict[str, str]:
    """Compute a deterministic relative-path -> SHA-256 mapping for all files in a skill package."""
    root = Path(package_root).resolve()
    if not root.is_dir():
        raise SkillIntegrityError(f"Skill package root is not a directory: {root}")
    excluded = {Path(e).as_posix() for e in exclude}
    tree: dict[str, str] = {}
    for entry in sorted(root.rglob("*")):
        if entry.is_symlink():
            raise SkillIntegrityError(f"Symlinks are forbidden inside skill packages: {entry}")
        if entry.is_dir():
            continue
        rel = entry.relative_to(root).as_posix()
        if rel in excluded:
            continue
        _validate_rel_posix_path(rel)
        tree[rel] = hashlib.sha256(entry.read_bytes()).hexdigest()
    return tree


class SkillPackageManifest(BaseModel):
    """Canonical SkillPackage v2 manifest with SHA-256 tree verification and SPDX provenance."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2] = 2
    skill_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{1,63}$")
    version: str = Field(pattern=r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
    display_name: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=1, max_length=240)
    runtime_kind: SkillRuntimeKind
    entrypoint: str = Field(min_length=1)
    control_rate_hz: float = Field(default=50.0, gt=0.0, le=500.0)
    required_dof_groups: tuple[DoFGroup, ...] = Field(min_length=1)
    embodiment_compat: list[str] = Field(min_length=1)
    required_sensors: list[str] = Field(default_factory=list)
    requires_metric_depth: bool = False
    max_depth_uncertainty_m: float | None = Field(default=None, gt=0.0)
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "additionalProperties": False}
    )
    preconditions: list[str] = Field(default_factory=list)
    postconditions: list[str] = Field(default_factory=list)
    safety_envelope: SkillSafetyEnvelope
    provenance_spdx: str = Field(min_length=1)
    sha256_tree: dict[str, str] = Field(min_length=1)
    qualification_sha256: str = ""
    tags: list[str] = Field(default_factory=list)
    affordance_objects: list[str] = Field(default_factory=list)

    @field_validator("required_dof_groups", mode="before")
    @classmethod
    def _normalize_required_groups(cls, value: Any) -> tuple[DoFGroup, ...]:
        ordered = canonical_dof_order(value)
        if not ordered:
            raise ValueError("required_dof_groups must contain at least one DoFGroup")
        return ordered

    @field_validator("entrypoint")
    @classmethod
    def _validate_entrypoint(cls, value: str) -> str:
        ext = Path(value).suffix.lower()
        if ext in _FORBIDDEN_PICKLE_EXTS:
            raise ValueError(f"Unsafe pickle entrypoint forbidden: {value!r}")
        return value

    @field_validator("sha256_tree")
    @classmethod
    def _validate_sha256_tree(cls, tree: dict[str, str]) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for rel, digest in tree.items():
            clean_rel = _validate_rel_posix_path(rel)
            if not isinstance(digest, str) or not _SHA256_RE.match(digest.lower()):
                raise ValueError(f"Invalid SHA-256 hex digest for {clean_rel!r}: {digest!r}")
            normalized[clean_rel] = digest.lower()
        return normalized

    @field_validator("qualification_sha256")
    @classmethod
    def _validate_qual_sha(cls, value: str) -> str:
        if value and not _SHA256_RE.match(value.lower()):
            raise ValueError(f"Invalid qualification_sha256 digest: {value!r}")
        return value.lower()

    @model_validator(mode="after")
    def _cross_validate(self) -> SkillPackageManifest:
        if not self.safety_envelope.required_dof_groups:
            self.safety_envelope.required_dof_groups = self.required_dof_groups
        elif set(self.safety_envelope.required_dof_groups) != set(self.required_dof_groups):
            raise ValueError(
                "safety_envelope.required_dof_groups must match manifest required_dof_groups"
            )
        if "real" in self.safety_envelope.verified_modes and not self.qualification_sha256:
            raise ValueError("qualification_sha256 is required when verified_modes includes 'real'")
        return self

    def verify_tree(
        self,
        package_root: Path | str,
        *,
        strict_no_extra_files: bool = False,
        manifest_filenames: Iterable[str] = ("skill.yaml", "skill.json"),
    ) -> dict[str, str]:
        """Verify every declared file in ``sha256_tree`` against disk contents."""
        root = Path(package_root).resolve()
        if not root.is_dir():
            raise SkillIntegrityError(f"Skill package directory does not exist: {root}")

        verified: dict[str, str] = {}
        for rel, expected in self.sha256_tree.items():
            clean_rel = _validate_rel_posix_path(rel)
            cur = root
            for part in Path(clean_rel).parts:
                cur = cur / part
                if cur.is_symlink():
                    raise SkillIntegrityError(
                        f"Symlink forbidden in skill package: {cur.relative_to(root).as_posix()}"
                    )
            candidate = cur
            resolved = candidate.resolve()
            try:
                resolved.relative_to(root)
            except ValueError as exc:
                raise SkillIntegrityError(f"Path escapes package root: {clean_rel}") from exc
            if not resolved.is_file():
                raise SkillIntegrityError(f"Missing skill artifact: {clean_rel}")
            actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
            if not hmac.compare_digest(actual, expected):
                raise SkillIntegrityError(
                    f"SHA-256 mismatch for {clean_rel}: expected {expected}, got {actual}"
                )
            verified[clean_rel] = actual

        if strict_no_extra_files:
            allowed_meta = {Path(m).as_posix() for m in manifest_filenames}
            for entry in sorted(root.rglob("*")):
                if entry.is_symlink():
                    raise SkillIntegrityError(f"Symlink forbidden in skill package: {entry}")
                if entry.is_dir():
                    continue
                rel = entry.relative_to(root).as_posix()
                if rel not in verified and rel not in allowed_meta:
                    raise SkillIntegrityError(f"Unexpected unverified file in skill package: {rel}")

        return verified


class SkillReloadRequest(BaseModel):
    """Atomic skill hot-reload request accepted by ``POST /skills/reload``."""

    model_config = ConfigDict(extra="forbid")

    package_dir: str | None = None
    manifest: SkillPackageManifest | None = None
    verify_sha256: bool = True
    force_preempt_draining: bool = False
    reason: str = "operator_reload"
    requested_by: str = "operator"

    @model_validator(mode="after")
    def _require_target(self) -> SkillReloadRequest:
        if not self.package_dir and self.manifest is None:
            raise ValueError("SkillReloadRequest requires package_dir or manifest")
        if self.package_dir is not None and not self.package_dir.strip():
            raise ValueError("package_dir must be a non-empty string when provided")
        return self


class SkillReloadResult(BaseModel):
    """Atomic response returned by ``POST /skills/reload``."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    capabilities_revision: int = Field(ge=0)
    manifest_revision: int = Field(ge=0)
    loaded_skills: list[str] = Field(default_factory=list)
    draining_skills: list[str] = Field(default_factory=list)
    rejected_skills: dict[str, str] = Field(default_factory=dict)
    state: SkillLifecycleState = SkillLifecycleState.ACTIVE
    message: str = ""
