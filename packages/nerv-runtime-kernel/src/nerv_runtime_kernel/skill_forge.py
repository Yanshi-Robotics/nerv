"""Deterministic Offline Skill Forge (F0-F4) certifying and packaging upstream skill artifacts."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nerv_runtime_sdk.dof import (
    ActuatorFrame,
    DoFGroup,
    DoFPartitionSpec,
    DriveMode,
    SensorBundle,
    canonical_dof_order,
)
from nerv_runtime_sdk.license_firewall import (
    LicenseFirewall,
    LicenseViolationError,
    ProvenanceAssetRecord,
    TargetPool,
)
from nerv_runtime_sdk.skill_v2 import (
    SkillIntegrityError,
    SkillPackageManifest,
    SkillRuntimeKind,
    SkillSafetyEnvelope,
    compute_tree_sha256,
)

from .safety_shield import SafetyShield, SafetyShieldConfig, twist_from_wheel_velocities, wheel_velocities_from_twist
from .trust_v3 import SIGNATURE_FILENAME, SkillSignatureBundle, sign_skill_manifest

_FORBIDDEN_WEIGHT_EXTS = frozenset({".pt", ".pth", ".pkl", ".pickle", ".ckpt"})


class ForgeSkillSpec(BaseModel):
    """Input specification for an external/upstream skill artifact entering Forge F0-F4."""

    model_config = ConfigDict(extra="forbid")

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
    source_name: str = Field(default="nerv-official", min_length=1)
    upstream_url: str = ""
    tags: list[str] = Field(default_factory=list)
    affordance_objects: list[str] = Field(default_factory=list)
    max_linear_vel_m_s: float = Field(default=0.5, ge=0.0, le=3.0)
    max_decel_m_s2: float = Field(default=1.5, gt=0.0, le=10.0)

    @field_validator("required_dof_groups", mode="before")
    @classmethod
    def _norm_groups(cls, value: Any) -> tuple[DoFGroup, ...]:
        ordered = canonical_dof_order(value)
        if not ordered:
            raise ValueError("required_dof_groups must be non-empty")
        return ordered


@dataclass(frozen=True)
class ForgeStageResult:
    """Outcome of a single Offline Skill Forge stage (F0..F4)."""

    stage: Literal["F0", "F1", "F2", "F3", "F4"]
    passed: bool
    message: str
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RolloutEvalResult:
    """Per-seed evaluation outcome produced by an F2 headless WorldSim/MuJoCo rollout."""

    seed: int
    success: bool
    steps: int
    max_penetration_m: float = 0.0
    nan_free: bool = True
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ForgePipelineReport:
    """Complete F0-F4 qualification and packaging receipt (manifest is None if any gate fails)."""

    ok: bool
    failed_stage: str | None
    stages: tuple[ForgeStageResult, ...]
    manifest: SkillPackageManifest | None = None
    signature: SkillSignatureBundle | None = None
    package_dir: Path | None = None
    qualification_sha256: str = ""


def _validate_safe_rel_path(rel_path: str) -> Path:
    if not rel_path or "\\" in rel_path:
        raise SkillIntegrityError(f"Artifact path must be a non-empty POSIX relative path: {rel_path!r}")
    p = Path(rel_path)
    if p.is_absolute() or ".." in p.parts:
        raise SkillIntegrityError(f"Artifact path escapes package root: {rel_path!r}")
    if p.suffix.lower() in _FORBIDDEN_WEIGHT_EXTS:
        raise SkillIntegrityError(f"Unsafe pickle artifact extension forbidden: {rel_path!r}")
    return p


def _ensure_safe_output_root(output_dir: Path) -> Path:
    if output_dir.is_symlink():
        raise SkillIntegrityError(f"Refusing to package into symlink output_dir: {output_dir}")
    for parent in output_dir.parents:
        if parent.is_symlink():
            raise SkillIntegrityError(f"Refusing to traverse symlink parent of output_dir: {parent}")
    output_dir.mkdir(parents=True, exist_ok=True)
    for cur_root, dirs, files in os.walk(output_dir, followlinks=False):
        base = Path(cur_root)
        for name in (*dirs, *files):
            if (base / name).is_symlink():
                raise SkillIntegrityError(f"Existing symlink forbidden inside output_dir: {base / name}")
    return output_dir.resolve()


def _safe_write_bytes(root: Path, rel_path: Path, data: bytes) -> Path:
    cur = root
    for part in rel_path.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise SkillIntegrityError(f"Symlink directory forbidden inside output_dir: {cur}")
        cur.mkdir(exist_ok=True)
    target = cur / rel_path.parts[-1]
    if target.is_symlink():
        raise SkillIntegrityError(f"Symlink file forbidden inside output_dir: {target}")
    resolved_parent = cur.resolve()
    try:
        resolved_parent.relative_to(root)
    except ValueError as exc:
        raise SkillIntegrityError(f"Output path escapes package root: {rel_path}") from exc
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return target


class OfflineSkillForge:
    """Fail-closed F0-F4 offline certification and packaging pipeline for upstream skill artifacts.

    Never trains custom RL policies; strictly validates, dry-runs, evaluates, certifies
    stopping envelopes via Ring-0 ``SafetyShield``, and emits signed/hashed ``SkillPackageManifest``s.
    """

    def __init__(
        self,
        *,
        target_pool: TargetPool = "commercial_clean",
        min_success_rate: float = 0.80,
        max_allowed_penetration_m: float = 0.015,
    ) -> None:
        self._target_pool: TargetPool = target_pool
        self._min_success_rate = float(min_success_rate)
        self._max_allowed_penetration_m = float(max_allowed_penetration_m)

    def run_f0_spec_and_spdx(
        self,
        spec: ForgeSkillSpec,
        artifact_files: Mapping[str, bytes],
        *,
        partition_spec: DoFPartitionSpec | None = None,
    ) -> ForgeStageResult:
        """F0: Validate spec, artifact paths, zero-pickle rule, LicenseFirewall SPDX & DoF schema."""
        if not artifact_files:
            return ForgeStageResult("F0", False, "artifact_files must contain at least one payload")
        records: list[ProvenanceAssetRecord] = []
        try:
            for rel, payload in sorted(artifact_files.items()):
                _validate_safe_rel_path(rel)
                digest = hashlib.sha256(bytes(payload)).hexdigest()
                records.append(
                    ProvenanceAssetRecord(
                        asset_id=f"{spec.skill_id}:{rel}",
                        layer="skill",
                        source=spec.source_name,
                        spdx_license=spec.provenance_spdx,
                        sha256=digest,
                        upstream_url=spec.upstream_url,
                    )
                )
            if spec.entrypoint not in artifact_files and Path(spec.entrypoint).suffix.lower() in _FORBIDDEN_WEIGHT_EXTS:
                raise SkillIntegrityError(f"Forbidden pickle entrypoint: {spec.entrypoint!r}")
            LicenseFirewall.audit_manifest(records, target_pool=self._target_pool, verify_files=False)
            if partition_spec is not None:
                missing = [g.value for g in spec.required_dof_groups if g not in partition_spec.groups]
                if missing:
                    return ForgeStageResult("F0", False, f"DoF groups missing from embodiment partition: {missing}")
                protected = [g.value for g in spec.required_dof_groups if g in partition_spec.always_on_groups]
                if protected:
                    return ForgeStageResult(
                        "F0",
                        False,
                        f"User skill cannot request exclusive ownership of always_on groups: {protected}",
                    )
        except (LicenseViolationError, SkillIntegrityError, ValueError) as exc:
            return ForgeStageResult("F0", False, str(exc), {"spdx": spec.provenance_spdx, "source": spec.source_name})

        return ForgeStageResult(
            "F0",
            True,
            "F0 spec, SPDX LicenseFirewall, and DoF schema passed",
            {"artifact_count": len(records), "target_pool": self._target_pool, "spdx": spec.provenance_spdx},
        )

    def run_f1_dry_run_contract(
        self,
        spec: ForgeSkillSpec,
        dry_run_fn: Callable[[SensorBundle], Mapping[str, float]],
        *,
        sample_bundles: Sequence[SensorBundle] = (),
        max_tick_latency_ms: float | None = None,
    ) -> ForgeStageResult:
        """F1: Execute isolated dry-run contract checks (finite outputs, bounds, tick latency budget)."""
        budget_ms = (1000.0 / spec.control_rate_hz) if max_tick_latency_ms is None else float(max_tick_latency_ms)
        bundles = list(sample_bundles) or [
            SensorBundle(timestamp_ns=1_000_000_000 + i * 20_000_000, step_index=i, embodiment_id=spec.embodiment_compat[0])
            for i in range(5)
        ]
        max_lat_ms = 0.0
        checked = 0
        for idx, bundle in enumerate(bundles):
            t0 = time.perf_counter()
            try:
                out = dry_run_fn(bundle)
            except Exception as exc:
                return ForgeStageResult("F1", False, f"dry_run raised on sample[{idx}]: {type(exc).__name__}: {exc}")
            lat_ms = (time.perf_counter() - t0) * 1000.0
            max_lat_ms = max(max_lat_ms, lat_ms)
            if not isinstance(out, Mapping):
                return ForgeStageResult("F1", False, f"dry_run must return a numeric mapping, got {type(out).__name__}")
            for k, raw_val in out.items():
                if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)) or not math.isfinite(float(raw_val)):
                    return ForgeStageResult("F1", False, f"Non-finite dry_run output {k!r}={raw_val!r}")
                val = float(raw_val)
                if k in spec.safety_envelope.command_ranges:
                    lo, hi = spec.safety_envelope.command_ranges[k]
                    if val < lo or val > hi:
                        return ForgeStageResult(
                            "F1",
                            False,
                            f"dry_run output {k!r}={val} outside safety_envelope.command_ranges [{lo}, {hi}]",
                        )
            checked += 1

        if max_lat_ms > budget_ms:
            return ForgeStageResult(
                "F1",
                False,
                f"dry_run max tick latency {max_lat_ms:.3f} ms exceeds budget {budget_ms:.3f} ms",
                {"max_latency_ms": round(max_lat_ms, 4), "budget_ms": round(budget_ms, 4)},
            )
        return ForgeStageResult(
            "F1",
            True,
            f"F1 dry-run contract passed across {checked} samples",
            {"samples": checked, "max_latency_ms": round(max_lat_ms, 4), "budget_ms": round(budget_ms, 4)},
        )

    def run_f2_headless_eval(
        self,
        spec: ForgeSkillSpec,
        eval_rollout_fn: Callable[[int], RolloutEvalResult],
        *,
        seeds: Sequence[int] = (0, 1, 2),
    ) -> ForgeStageResult:
        """F2: Execute headless deterministic WorldSim/MuJoCo rollouts and enforce success & stability."""
        if not seeds:
            return ForgeStageResult("F2", False, "F2 requires at least one evaluation seed")
        results: list[RolloutEvalResult] = []
        for seed in seeds:
            try:
                res = eval_rollout_fn(int(seed))
            except Exception as exc:
                return ForgeStageResult("F2", False, f"F2 rollout seed={seed} crashed: {type(exc).__name__}: {exc}")
            results.append(res)
            if not res.nan_free:
                return ForgeStageResult("F2", False, f"F2 rollout seed={seed} produced NaN/Inf physics state")
            if res.max_penetration_m > self._max_allowed_penetration_m:
                return ForgeStageResult(
                    "F2",
                    False,
                    f"F2 rollout seed={seed} penetration {res.max_penetration_m:.4f} m > {self._max_allowed_penetration_m:.4f} m",
                )

        success_count = sum(1 for r in results if r.success)
        success_rate = success_count / float(len(results))
        mean_steps = sum(r.steps for r in results) / float(len(results))
        metrics = {
            "rollouts": len(results),
            "success_count": success_count,
            "success_rate": round(success_rate, 4),
            "min_required_success_rate": self._min_success_rate,
            "mean_steps": round(mean_steps, 2),
        }
        if success_rate < self._min_success_rate:
            return ForgeStageResult(
                "F2",
                False,
                f"F2 success_rate {success_rate:.2%} below threshold {self._min_success_rate:.2%}",
                metrics,
            )
        return ForgeStageResult("F2", True, f"F2 headless eval passed ({success_count}/{len(results)})", metrics)

    def run_f3_safety_certification(
        self,
        spec: ForgeSkillSpec,
        *,
        shield_config: SafetyShieldConfig | None = None,
    ) -> ForgeStageResult:
        """F3: Certify stopping distance, deadman expiry, 3D obstacle CBF, and thermal cutoff."""
        # Kinematic stopping envelope check: d_stop = v^2 / (2a).
        v_max = spec.max_linear_vel_m_s
        a_brake = spec.max_decel_m_s2
        stopping_dist_m = (v_max * v_max) / (2.0 * a_brake)
        if stopping_dist_m > spec.safety_envelope.brake_margin_m + 1e-9:
            return ForgeStageResult(
                "F3",
                False,
                f"Unsafe stopping envelope: physical stopping distance {stopping_dist_m:.3f} m "
                f"exceeds safety_envelope.brake_margin_m {spec.safety_envelope.brake_margin_m:.3f} m",
                {"stopping_dist_m": round(stopping_dist_m, 4), "brake_margin_m": spec.safety_envelope.brake_margin_m},
            )

        cfg = shield_config or SafetyShieldConfig(
            deadman_ttl_ms=spec.safety_envelope.deadman_ttl_ms,
            control_dt_s=1.0 / spec.control_rate_hz,
            wheel_track_m=0.40,
            wheel_radius_m=0.08,
            non_holonomic=True,
        )
        shield = SafetyShield(cfg)
        t0 = 1_000_000_000
        w_cmd = wheel_velocities_from_twist(
            (max(0.25, v_max), 0.0, 0.2), num_wheels=2, wheel_radius_m=cfg.wheel_radius_m, wheel_track_m=cfg.wheel_track_m
        )
        assert w_cmd is not None
        frame = ActuatorFrame(
            timestamp_ns=t0,
            control_generation=1,
            joint_names=("base_left_wheel", "base_right_wheel", "arm_j1"),
            drive_modes=(DriveMode.VELOCITY_WHEEL, DriveMode.VELOCITY_WHEEL, DriveMode.POSITION_ACTUATOR),
            q_target_rad=[math.nan, math.nan, 0.2],
            qd_target_rad_s=[w_cmd[0], w_cmd[1], 0.5],
            tau_ff_nm=[0.0, 0.0, 5.0],
            kp=[0.0, 0.0, 100.0],
            kd=[12.0, 12.0, 8.0],
            base_twist_cmd=(max(0.25, v_max), 0.0, 0.2),
        )
        bundle = SensorBundle(
            timestamp_ns=t0,
            joint_names=("base_left_wheel", "base_right_wheel", "arm_j1"),
            joint_positions_rad=[0.0, 0.0, 0.0],
            joint_velocities_rad_s=[0.0, 0.0, 0.0],
        )

        # Probe 1: Deadman watchdog expiry (< 1 cycle stop).
        t_dead = t0 + int((cfg.deadman_ttl_ms + 50.0) * 1_000_000)
        cmd_dead = shield.filter(frame, bundle, t_dead)
        if not cmd_dead.hold_active or cmd_dead.actuator_frame.qd_target_rad_s != [0.0, 0.0, 0.0]:
            return ForgeStageResult("F3", False, "F3 failed deadman expiry certification")

        # Probe 2: 3D obstacle inside d_stop cancels inward wheel velocity.
        shield.record_heartbeat(t0)
        cmd_obs = shield.filter(frame, bundle, t0, obstacles_3d=[(cfg.robot_radius_m + 0.05, 0.0, 0.5)])
        inferred = twist_from_wheel_velocities(
            cmd_obs.actuator_frame.qd_target_rad_s[:2],
            wheel_radius_m=cfg.wheel_radius_m,
            wheel_track_m=cfg.wheel_track_m,
            non_holonomic=True,
        )
        if inferred is None or inferred[0] > 1e-6:
            return ForgeStageResult("F3", False, f"F3 failed 3D obstacle CBF wheel stop: inferred={inferred}")

        # Probe 3: Thermal hard cutoff latches hold.
        cmd_therm = shield.filter(frame, bundle, t0, joint_temps_c={"arm_j1": cfg.thermal_hard_limit_c + 5.0})
        if not cmd_therm.hold_active or cmd_therm.actuator_frame.qd_target_rad_s != [0.0, 0.0, 0.0]:
            return ForgeStageResult("F3", False, "F3 failed thermal hard cutoff certification")

        return ForgeStageResult(
            "F3",
            True,
            "F3 stopping envelope, deadman, 3D CBF wheel stop & thermal cutoff certified",
            {"stopping_dist_m": round(stopping_dist_m, 4), "brake_margin_m": spec.safety_envelope.brake_margin_m},
        )

    def run_pipeline(
        self,
        spec: ForgeSkillSpec,
        artifact_files: Mapping[str, bytes],
        *,
        output_dir: Path | str,
        dry_run_fn: Callable[[SensorBundle], Mapping[str, float]],
        eval_rollout_fn: Callable[[int], RolloutEvalResult],
        partition_spec: DoFPartitionSpec | None = None,
        eval_seeds: Sequence[int] = (0, 1, 2),
        ed25519_private_key: bytes | None = None,
        key_id: str | None = None,
    ) -> ForgePipelineReport:
        """Execute full fail-closed F0 -> F1 -> F2 -> F3 -> F4 pipeline.

        Writes zero files to ``output_dir`` if any of F0..F3 fails.
        """
        stages: list[ForgeStageResult] = []

        r0 = self.run_f0_spec_and_spdx(spec, artifact_files, partition_spec=partition_spec)
        stages.append(r0)
        if not r0.passed:
            return ForgePipelineReport(False, "F0", tuple(stages))

        r1 = self.run_f1_dry_run_contract(spec, dry_run_fn)
        stages.append(r1)
        if not r1.passed:
            return ForgePipelineReport(False, "F1", tuple(stages))

        r2 = self.run_f2_headless_eval(spec, eval_rollout_fn, seeds=eval_seeds)
        stages.append(r2)
        if not r2.passed:
            return ForgePipelineReport(False, "F2", tuple(stages))

        r3 = self.run_f3_safety_certification(spec)
        stages.append(r3)
        if not r3.passed:
            return ForgePipelineReport(False, "F3", tuple(stages))

        # F4: Deterministic packaging + optional Ed25519 signature bundle.
        try:
            out_root = _ensure_safe_output_root(Path(output_dir))
            for rel, payload in sorted(artifact_files.items()):
                _safe_write_bytes(out_root, _validate_safe_rel_path(rel), bytes(payload))

            qual_payload = {
                "skill_id": spec.skill_id,
                "version": spec.version,
                "stages": [
                    {"stage": s.stage, "passed": s.passed, "message": s.message, "metrics": s.metrics}
                    for s in stages
                ],
            }
            qual_bytes = json.dumps(qual_payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
            qual_sha = hashlib.sha256(qual_bytes).hexdigest()
            _safe_write_bytes(out_root, Path("qualification.json"), qual_bytes)

            tree = compute_tree_sha256(out_root, exclude=("skill.json", "skill.yaml", SIGNATURE_FILENAME))
            manifest = SkillPackageManifest(
                skill_id=spec.skill_id,
                version=spec.version,
                display_name=spec.display_name,
                summary=spec.summary,
                runtime_kind=spec.runtime_kind,
                entrypoint=spec.entrypoint,
                control_rate_hz=spec.control_rate_hz,
                required_dof_groups=spec.required_dof_groups,
                embodiment_compat=spec.embodiment_compat,
                required_sensors=spec.required_sensors,
                requires_metric_depth=spec.requires_metric_depth,
                max_depth_uncertainty_m=spec.max_depth_uncertainty_m,
                input_schema=spec.input_schema,
                preconditions=spec.preconditions,
                postconditions=spec.postconditions,
                safety_envelope=spec.safety_envelope,
                provenance_spdx=spec.provenance_spdx,
                sha256_tree=tree,
                qualification_sha256=qual_sha,
                tags=spec.tags,
                affordance_objects=spec.affordance_objects,
            )
            manifest_bytes = json.dumps(
                manifest.model_dump(mode="json"), indent=2, sort_keys=True, allow_nan=False
            ).encode("utf-8")
            _safe_write_bytes(out_root, Path("skill.json"), manifest_bytes)

            sig_bundle: SkillSignatureBundle | None = None
            if ed25519_private_key is not None:
                if not key_id:
                    raise ValueError("key_id is required when ed25519_private_key is provided")
                sig_bundle = sign_skill_manifest(manifest, ed25519_private_key, key_id=key_id, package_dir=out_root)
                sig_bytes = json.dumps(
                    sig_bundle.model_dump(mode="json"), indent=2, sort_keys=True, allow_nan=False
                ).encode("utf-8")
                _safe_write_bytes(out_root, Path(SIGNATURE_FILENAME), sig_bytes)
        except Exception as exc:
            stages.append(ForgeStageResult("F4", False, f"F4 packaging failed: {type(exc).__name__}: {exc}"))
            return ForgePipelineReport(False, "F4", tuple(stages))

        stages.append(
            ForgeStageResult(
                "F4",
                True,
                f"F4 packaged {manifest.skill_id}@{manifest.version} ({len(tree)} hashed files)",
                {"signed_v3": sig_bundle is not None, "qualification_sha256": qual_sha},
            )
        )
        return ForgePipelineReport(
            ok=True,
            failed_stage=None,
            stages=tuple(stages),
            manifest=manifest,
            signature=sig_bundle,
            package_dir=out_root,
            qualification_sha256=qual_sha,
        )
