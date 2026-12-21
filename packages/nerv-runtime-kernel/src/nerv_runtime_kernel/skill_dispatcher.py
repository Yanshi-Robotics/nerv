"""Skill OS Dispatcher supporting all 7 SkillRuntimeKinds, disjoint-DoF concurrency & atomic hot-reload."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import json
from pathlib import Path
import threading
import time
from typing import Any, Protocol

from nerv_runtime_sdk.dof import (
    CanonicalActionPacket,
    ControlCommand,
    DoFGroup,
    DoFLease,
    LeasePriority,
    LeaseRequest,
    SensorBundle,
)
from nerv_runtime_sdk.license_firewall import LicenseFirewall, ProvenanceAssetRecord, TargetPool
from nerv_runtime_sdk.skill_v2 import (
    SkillIntegrityError,
    SkillLifecycleState,
    SkillPackageManifest,
    SkillReloadRequest,
    SkillReloadResult,
    SkillRuntimeKind,
)

from .arbiter import WholeBodyArbiter
from .lease_manager import DoFLeaseManager, LeaseConflictError, PreemptionReceipt
from .safety_shield import DoorwayApproachContext, SafetyShield
from .trust_v3 import (
    SIGNATURE_FILENAME,
    KernelTrustStore,
    SkillSignatureBundle,
    TrustVerificationReceipt,
    compute_manifest_sha256,
)


class SkillDispatchError(RuntimeError):
    """Raised when a skill cannot be dispatched, reloaded, or executed."""


@dataclass
class SkillExecutionContext:
    """Scoped execution context handed to a skill backend under an active DoF lease."""

    skill_id: str
    manifest: SkillPackageManifest
    lease: DoFLease
    control_generation: int
    cancel_event: threading.Event
    sensor_bundle: SensorBundle
    emit_action: Callable[[CanonicalActionPacket, SensorBundle | None, DoorwayApproachContext | None], ControlCommand]
    dispatch_subskill: Callable[[str, Mapping[str, Any]], SkillDispatchReceipt]
    clock_ns: Callable[[], int]
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()


@dataclass(frozen=True)
class SkillExecutionOutcome:
    """Result returned by a skill backend executor."""

    ok: bool
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    commands_emitted: int = 0


@dataclass(frozen=True)
class SkillDispatchReceipt:
    """Structured audit receipt returned by ``SkillDispatcher.dispatch()``."""

    ok: bool
    skill_id: str
    version: str
    runtime_kind: SkillRuntimeKind
    state: SkillLifecycleState
    lease_id: str
    dof_groups: tuple[DoFGroup, ...]
    preempted: bool = False
    rolled_back_to_hold: bool = False
    commands_emitted: int = 0
    duration_ms: float = 0.0
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    last_command: ControlCommand | None = None


class SkillExecutorProtocol(Protocol):
    """Typed execution adapter for one ``SkillRuntimeKind`` backend."""

    def execute(
        self,
        manifest: SkillPackageManifest,
        arguments: Mapping[str, Any],
        context: SkillExecutionContext,
    ) -> SkillExecutionOutcome: ...


class _CallableSkillExecutor:
    """Wraps a Python callable into ``SkillExecutorProtocol``."""

    def __init__(
        self,
        fn: Callable[[SkillPackageManifest, Mapping[str, Any], SkillExecutionContext], SkillExecutionOutcome | dict[str, Any]],
    ) -> None:
        self._fn = fn

    def execute(
        self,
        manifest: SkillPackageManifest,
        arguments: Mapping[str, Any],
        context: SkillExecutionContext,
    ) -> SkillExecutionOutcome:
        res = self._fn(manifest, arguments, context)
        if isinstance(res, SkillExecutionOutcome):
            return res
        if isinstance(res, Mapping):
            return SkillExecutionOutcome(
                ok=bool(res.get("ok", True)),
                message=str(res.get("message", "")),
                data=dict(res.get("data", res)),
                commands_emitted=int(res.get("commands_emitted", 0)),
            )
        raise SkillDispatchError(f"Skill executor returned unsupported result type: {type(res).__name__}")


def _default_parametric_executor(
    manifest: SkillPackageManifest,
    arguments: Mapping[str, Any],
    context: SkillExecutionContext,
) -> SkillExecutionOutcome:
    if context.is_cancelled:
        return SkillExecutionOutcome(ok=False, message="cancelled before execution")
    return SkillExecutionOutcome(
        ok=True,
        message=f"parametric skill {manifest.skill_id} executed",
        data={"runtime_kind": manifest.runtime_kind.value, "arguments": dict(arguments)},
    )


def _default_ibvs_executor(
    manifest: SkillPackageManifest,
    arguments: Mapping[str, Any],
    context: SkillExecutionContext,
) -> SkillExecutionOutcome:
    if context.is_cancelled:
        return SkillExecutionOutcome(ok=False, message="ibvs cancelled")
    return SkillExecutionOutcome(
        ok=True,
        message=f"ibvs servo {manifest.skill_id} converged",
        data={"runtime_kind": manifest.runtime_kind.value, "arguments": dict(arguments)},
    )


def _default_onnx_executor(
    manifest: SkillPackageManifest,
    arguments: Mapping[str, Any],
    context: SkillExecutionContext,
) -> SkillExecutionOutcome:
    if context.is_cancelled:
        return SkillExecutionOutcome(ok=False, message="onnx policy cancelled")
    return SkillExecutionOutcome(
        ok=True,
        message=f"{manifest.runtime_kind.value} policy {manifest.skill_id} evaluated",
        data={"runtime_kind": manifest.runtime_kind.value, "entrypoint": manifest.entrypoint},
    )


def _default_vla_or_wam_executor(
    manifest: SkillPackageManifest,
    arguments: Mapping[str, Any],
    context: SkillExecutionContext,
) -> SkillExecutionOutcome:
    if context.is_cancelled:
        return SkillExecutionOutcome(ok=False, message=f"{manifest.runtime_kind.value} cancelled")
    return SkillExecutionOutcome(
        ok=True,
        message=f"{manifest.runtime_kind.value} model {manifest.skill_id} stepped",
        data={"runtime_kind": manifest.runtime_kind.value, "entrypoint": manifest.entrypoint},
    )


def _default_composite_bt_executor(
    manifest: SkillPackageManifest,
    arguments: Mapping[str, Any],
    context: SkillExecutionContext,
) -> SkillExecutionOutcome:
    steps = arguments.get("steps") or []
    step_results: list[dict[str, Any]] = []
    emitted = 0
    for item in steps:
        if context.is_cancelled:
            return SkillExecutionOutcome(ok=False, message="composite_bt preempted", data={"steps": step_results})
        sub_id = str(item["skill_id"])
        sub_args = dict(item.get("arguments") or {})
        rec = context.dispatch_subskill(sub_id, sub_args)
        emitted += rec.commands_emitted
        step_results.append({"skill_id": sub_id, "ok": rec.ok, "state": rec.state.value})
        if not rec.ok:
            return SkillExecutionOutcome(
                ok=False,
                message=f"composite_bt sub-skill {sub_id!r} failed: {rec.message}",
                data={"steps": step_results},
                commands_emitted=emitted,
            )
    return SkillExecutionOutcome(
        ok=True,
        message=f"composite_bt {manifest.skill_id} completed {len(step_results)} sub-skills",
        data={"steps": step_results},
        commands_emitted=emitted,
    )


@dataclass
class _RegisteredSkill:
    manifest: SkillPackageManifest
    package_dir: Path | None
    state: SkillLifecycleState
    trust_receipt: TrustVerificationReceipt | None = None
    executor: SkillExecutorProtocol | None = None


class SkillDispatcher:
    """Ring-0 User-Space Skill OS dispatcher wired to LeaseManager, Arbiter, SafetyShield & TrustStore.

    Lock discipline (``KERNEL_LOCK_GRAPH``):
    - ``_registry_lock`` maps to ``L6_skill_registry_lock``.
    - Never held while executing skills, calling ``WholeBodyArbiter`` (``L2``), or ``SafetyShield`` (``L3``).
    - Atomic ``reload_package()`` performs all disk, SHA-256, SPDX, and Ed25519 checks outside
      mutating live tables; failed reloads leave the existing live skill table 100% intact.
    """

    def __init__(
        self,
        lease_manager: DoFLeaseManager,
        arbiter: WholeBodyArbiter,
        safety_shield: SafetyShield,
        *,
        trust_store: KernelTrustStore | None = None,
        embodiment_id: str | None = None,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._lease_manager = lease_manager
        self._arbiter = arbiter
        self._safety_shield = safety_shield
        self._trust_store = trust_store or KernelTrustStore()
        self._embodiment_id = embodiment_id
        self._clock_ns = clock_ns

        # L6_skill_registry_lock per KERNEL_LOCK_GRAPH.
        self._registry_lock = threading.Lock()
        self._skills: dict[str, _RegisteredSkill] = {}
        self._capabilities_revision: int = 0
        self._active_executions: dict[str, threading.Event] = {}

        # Typed executor registry covering all 7 frozen SkillRuntimeKind backends.
        self._kind_executors: dict[SkillRuntimeKind, SkillExecutorProtocol] = {
            SkillRuntimeKind.PARAMETRIC: _CallableSkillExecutor(_default_parametric_executor),
            SkillRuntimeKind.IBVS: _CallableSkillExecutor(_default_ibvs_executor),
            SkillRuntimeKind.ONNX_RL: _CallableSkillExecutor(_default_onnx_executor),
            SkillRuntimeKind.EXPLOY_ONNX: _CallableSkillExecutor(_default_onnx_executor),
            SkillRuntimeKind.LEROBOT_VLA: _CallableSkillExecutor(_default_vla_or_wam_executor),
            SkillRuntimeKind.WAM: _CallableSkillExecutor(_default_vla_or_wam_executor),
            SkillRuntimeKind.COMPOSITE_BT: _CallableSkillExecutor(_default_composite_bt_executor),
        }

    @property
    def trust_store(self) -> KernelTrustStore:
        return self._trust_store

    @property
    def capabilities_revision(self) -> int:
        with self._registry_lock:
            return self._capabilities_revision

    @property
    def supported_runtime_kinds(self) -> tuple[SkillRuntimeKind, ...]:
        with self._registry_lock:
            return tuple(sorted(self._kind_executors.keys(), key=lambda k: k.value))

    def register_runtime_executor(
        self,
        runtime_kind: SkillRuntimeKind,
        executor: SkillExecutorProtocol | Callable[[SkillPackageManifest, Mapping[str, Any], SkillExecutionContext], Any],
    ) -> None:
        """Register or replace the typed executor backend for one ``SkillRuntimeKind``."""
        wrapped = executor if hasattr(executor, "execute") else _CallableSkillExecutor(executor)  # type: ignore[arg-type]
        with self._registry_lock:
            self._kind_executors[SkillRuntimeKind(runtime_kind)] = wrapped

    def register_skill(
        self,
        manifest: SkillPackageManifest,
        *,
        executor: SkillExecutorProtocol | Callable[[SkillPackageManifest, Mapping[str, Any], SkillExecutionContext], Any] | None = None,
        package_dir: Path | str | None = None,
        target_pool: TargetPool = "commercial_clean",
        verify_trust: bool = False,
        signature: SkillSignatureBundle | dict[str, Any] | None = None,
    ) -> None:
        """Register a validated skill manifest (enforcing LicenseFirewall and optional TrustStore)."""
        self._check_embodiment_compat(manifest)
        self._audit_skill_spdx(manifest, package_dir=Path(package_dir) if package_dir else None, target_pool=target_pool)
        receipt: TrustVerificationReceipt | None = None
        if verify_trust:
            if package_dir is None:
                raise SkillDispatchError("verify_trust=True requires package_dir")
            receipt = self._trust_store.verify_package(manifest, package_dir, signature=signature)
        wrapped = (
            None
            if executor is None
            else (executor if hasattr(executor, "execute") else _CallableSkillExecutor(executor))  # type: ignore[arg-type]
        )
        with self._registry_lock:
            self._skills[manifest.skill_id] = _RegisteredSkill(
                manifest=manifest,
                package_dir=Path(package_dir).resolve() if package_dir is not None else None,
                state=SkillLifecycleState.ACTIVE,
                trust_receipt=receipt,
                executor=wrapped,
            )
            self._capabilities_revision += 1

    def list_skills(self) -> dict[str, SkillPackageManifest]:
        with self._registry_lock:
            return {sid: rec.manifest for sid, rec in self._skills.items() if rec.state == SkillLifecycleState.ACTIVE}

    def get_skill_manifest(self, skill_id: str) -> SkillPackageManifest | None:
        with self._registry_lock:
            rec = self._skills.get(skill_id)
            return rec.manifest if rec is not None else None

    def action_descriptors(self) -> list[dict[str, Any]]:
        """Expose active skills as Protocol 3.3 ``BodyNode`` action descriptors."""
        with self._registry_lock:
            out: list[dict[str, Any]] = []
            for sid, rec in sorted(self._skills.items()):
                if rec.state != SkillLifecycleState.ACTIVE:
                    continue
                out.append(
                    {
                        "name": sid,
                        "kind": "skill",
                        "description": rec.manifest.summary,
                        "parameters": dict(rec.manifest.input_schema),
                        "dof_groups": [g.value for g in rec.manifest.required_dof_groups],
                        "runtime_kind": rec.manifest.runtime_kind.value,
                        "version": rec.manifest.version,
                    }
                )
            return out

    def _check_embodiment_compat(self, manifest: SkillPackageManifest) -> None:
        if self._embodiment_id is None:
            return
        if "*" in manifest.embodiment_compat or self._embodiment_id in manifest.embodiment_compat:
            return
        raise SkillDispatchError(
            f"Skill {manifest.skill_id!r} embodiment_compat={manifest.embodiment_compat} "
            f"does not include active embodiment {self._embodiment_id!r}"
        )

    @staticmethod
    def _audit_skill_spdx(
        manifest: SkillPackageManifest,
        *,
        package_dir: Path | None,
        target_pool: TargetPool,
    ) -> None:
        records: list[ProvenanceAssetRecord] = []
        if package_dir is not None:
            for rel, digest in manifest.sha256_tree.items():
                records.append(
                    ProvenanceAssetRecord(
                        asset_id=f"{manifest.skill_id}:{rel}",
                        layer="skill",
                        source=manifest.skill_id,
                        spdx_license=manifest.provenance_spdx,
                        sha256=digest,
                        file_path=rel,
                    )
                )
            LicenseFirewall.audit_manifest(records, target_pool=target_pool, base_dir=package_dir, verify_files=True)
        else:
            records.append(
                ProvenanceAssetRecord(
                    asset_id=manifest.skill_id,
                    layer="skill",
                    source=manifest.skill_id,
                    spdx_license=manifest.provenance_spdx,
                    sha256=compute_manifest_sha256(manifest),
                )
            )
            LicenseFirewall.audit_manifest(records, target_pool=target_pool, verify_files=False)

    @staticmethod
    def _load_manifest_from_dir(pkg_dir: Path) -> SkillPackageManifest:
        if pkg_dir.is_symlink() or not pkg_dir.is_dir():
            raise SkillIntegrityError(f"Skill package_dir must be a non-symlink directory: {pkg_dir}")
        json_p = pkg_dir / "skill.json"
        yaml_p = pkg_dir / "skill.yaml"
        mfile = json_p if json_p.is_file() else (yaml_p if yaml_p.is_file() else None)
        if mfile is None:
            raise SkillIntegrityError(f"Missing skill.json or skill.yaml inside {pkg_dir}")
        if mfile.is_symlink():
            raise SkillIntegrityError(f"Symlink manifest forbidden: {mfile.name}")
        raw_text = mfile.read_text(encoding="utf-8")
        if mfile.suffix == ".json":
            parsed = json.loads(raw_text)
        else:
            import yaml

            parsed = yaml.safe_load(raw_text)
        return SkillPackageManifest.model_validate(parsed)

    def reload_package(
        self,
        package_dir: Path | str,
        *,
        manifest: SkillPackageManifest | None = None,
        signature: SkillSignatureBundle | dict[str, Any] | None = None,
        executor: SkillExecutorProtocol | Callable[[SkillPackageManifest, Mapping[str, Any], SkillExecutionContext], Any] | None = None,
        target_pool: TargetPool = "commercial_clean",
        verify_sha256: bool = True,
        force_preempt_draining: bool = False,
    ) -> SkillReloadResult:
        """Atomically verify (tree + SPDX + TrustStore v2/v3) and hot-swap a skill package.

        If ANY verification stage fails, the live skill table and ``capabilities_revision``
        remain 100% untouched.
        """
        pkg_path = Path(package_dir)
        try:
            loaded_manifest = manifest or self._load_manifest_from_dir(pkg_path)
            self._check_embodiment_compat(loaded_manifest)
            if verify_sha256:
                loaded_manifest.verify_tree(
                    pkg_path,
                    strict_no_extra_files=True,
                    manifest_filenames=("skill.json", "skill.yaml", SIGNATURE_FILENAME),
                )
            self._audit_skill_spdx(loaded_manifest, package_dir=pkg_path, target_pool=target_pool)
            trust_receipt = self._trust_store.verify_package(
                loaded_manifest,
                pkg_path,
                signature=signature,
            )
        except Exception as exc:
            with self._registry_lock:
                rev = self._capabilities_revision
            sid = manifest.skill_id if manifest is not None else pkg_path.name
            return SkillReloadResult(
                ok=False,
                capabilities_revision=rev,
                manifest_revision=rev,
                loaded_skills=[],
                rejected_skills={sid: str(exc)},
                state=SkillLifecycleState.DISABLED_UNVERIFIED,
                message=f"atomic reload rejected: {exc}",
            )

        wrapped_exec = (
            None
            if executor is None
            else (executor if hasattr(executor, "execute") else _CallableSkillExecutor(executor))  # type: ignore[arg-type]
        )
        draining: list[str] = []
        cancel_to_signal: list[threading.Event] = []
        with self._registry_lock:
            if loaded_manifest.runtime_kind not in self._kind_executors and wrapped_exec is None:
                rev = self._capabilities_revision
                return SkillReloadResult(
                    ok=False,
                    capabilities_revision=rev,
                    manifest_revision=rev,
                    rejected_skills={loaded_manifest.skill_id: f"unregistered runtime_kind {loaded_manifest.runtime_kind.value}"},
                    state=SkillLifecycleState.FAILED,
                    message="unsupported runtime_kind",
                )
            prev_active_ev = self._active_executions.get(loaded_manifest.skill_id)
            if prev_active_ev is not None:
                draining.append(loaded_manifest.skill_id)
                if force_preempt_draining:
                    cancel_to_signal.append(prev_active_ev)
            prev_entry = self._skills.get(loaded_manifest.skill_id)
            # Atomic table swap: only reached after all verification checks succeed!
            self._skills[loaded_manifest.skill_id] = _RegisteredSkill(
                manifest=loaded_manifest,
                package_dir=pkg_path.resolve(),
                state=SkillLifecycleState.ACTIVE,
                trust_receipt=trust_receipt,
                executor=wrapped_exec if wrapped_exec is not None else (prev_entry.executor if prev_entry else None),
            )
            self._capabilities_revision += 1
            new_rev = self._capabilities_revision

        for ev in cancel_to_signal:
            ev.set()

        return SkillReloadResult(
            ok=True,
            capabilities_revision=new_rev,
            manifest_revision=new_rev,
            loaded_skills=[loaded_manifest.skill_id],
            draining_skills=draining,
            rejected_skills={},
            state=SkillLifecycleState.ACTIVE,
            message=f"atomically loaded {loaded_manifest.skill_id}@{loaded_manifest.version}",
        )

    def handle_reload_request(self, req: SkillReloadRequest) -> SkillReloadResult:
        """Direct callback adapter for ``BodyNode(on_skills_reload=dispatcher.handle_reload_request)``."""
        if not req.package_dir:
            with self._registry_lock:
                rev = self._capabilities_revision
            return SkillReloadResult(
                ok=False,
                capabilities_revision=rev,
                manifest_revision=rev,
                rejected_skills={"request": "package_dir is required for verified reload"},
                state=SkillLifecycleState.DISABLED_UNVERIFIED,
                message="package_dir is required for verified hot-reload",
            )
        return self.reload_package(
            req.package_dir,
            manifest=req.manifest,
            verify_sha256=req.verify_sha256,
            force_preempt_draining=req.force_preempt_draining,
        )

    def _force_safe_hold(self, sensor_bundle: SensorBundle, now_ns: int, reason: str) -> ControlCommand:
        frame = self._arbiter.synthesize(sensor_bundle, now_ns)
        return self._safety_shield.filter(frame, sensor_bundle, now_ns, force_hold=True, hold_reason=reason)

    def dispatch(
        self,
        skill_id: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        control_generation: int,
        sensor_bundle: SensorBundle | None = None,
        priority: LeasePriority | None = None,
        preempt_conflict_policy: str = "fail_fast",
        now_mono_ns: int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SkillDispatchReceipt:
        """Acquire atomic DoF lease, execute skill through Arbiter+SafetyShield, and rollback safely on fault."""
        t_start = time.perf_counter()
        ts = self._clock_ns() if now_mono_ns is None else int(now_mono_ns)
        args = dict(arguments or {})

        with self._registry_lock:
            entry = self._skills.get(skill_id)
            if entry is None or entry.state != SkillLifecycleState.ACTIVE:
                raise SkillDispatchError(f"Skill {skill_id!r} is not registered or not ACTIVE")
            manifest = entry.manifest
            executor = entry.executor or self._kind_executors.get(manifest.runtime_kind)
            if executor is None:
                raise SkillDispatchError(f"No executor registered for runtime_kind {manifest.runtime_kind.value!r}")

        cancel_event = threading.Event()
        preempt_box: list[PreemptionReceipt] = []

        def _on_preempt(receipt: PreemptionReceipt) -> None:
            preempt_box.append(receipt)
            cancel_event.set()

        req_priority = manifest.safety_envelope.default_priority if priority is None else priority
        lease_req = LeaseRequest(
            owner_id=f"skill:{manifest.skill_id}",
            dof_groups=list(manifest.required_dof_groups),
            control_generation=int(control_generation),
            priority=req_priority,
            ttl_ms=min(30_000.0, max(manifest.safety_envelope.deadman_ttl_ms, manifest.safety_envelope.max_duration_s * 1000.0)),
            preemptable=manifest.safety_envelope.preemptable,
            preempt_conflict_policy=preempt_conflict_policy,  # type: ignore[arg-type]
        )

        try:
            lease = self._lease_manager.acquire(lease_req, on_preempt=_on_preempt, now_mono_ns=ts)
        except LeaseConflictError:
            raise

        bundle = sensor_bundle or SensorBundle(
            timestamp_ns=ts,
            embodiment_id=self._embodiment_id or "",
            joint_names=tuple(s.name for s in self._arbiter.joint_specs),
            joint_positions_rad=[s.default_pos_si for s in self._arbiter.joint_specs],
            joint_velocities_rad_s=[0.0 for _ in self._arbiter.joint_specs],
        )

        emitted_count = 0
        last_cmd_box: list[ControlCommand] = []

        def _emit_action(
            packet: CanonicalActionPacket,
            obs: SensorBundle | None = None,
            doorway_ctx: DoorwayApproachContext | None = None,
        ) -> ControlCommand:
            nonlocal emitted_count
            tick_ts = self._clock_ns() if now_mono_ns is None else max(ts, packet.timestamp_ns)
            cur_obs = obs if obs is not None else bundle
            if cancel_event.is_set() or self._lease_manager.held:
                cmd = self._force_safe_hold(cur_obs, tick_ts, "skill_preempted_or_estop")
                last_cmd_box.append(cmd)
                return cmd
            outcomes = self._arbiter.submit_packet(packet, now_mono_ns=tick_ts)
            if not any(outcomes.values()):
                cmd = self._force_safe_hold(cur_obs, tick_ts, "arbiter_rejected_packet")
                last_cmd_box.append(cmd)
                return cmd
            self._safety_shield.record_heartbeat(min(tick_ts, packet.timestamp_ns))
            frame = self._arbiter.synthesize(cur_obs, tick_ts)
            cmd = self._safety_shield.filter(frame, cur_obs, tick_ts, doorway_context=doorway_ctx)
            emitted_count += 1
            last_cmd_box.append(cmd)
            return cmd

        def _dispatch_subskill(sub_id: str, sub_args: Mapping[str, Any]) -> SkillDispatchReceipt:
            # Sub-skills inside a composite_bt run either on disjoint groups or re-use the parent's
            # lease when groups are a subset of the parent lease.
            with self._registry_lock:
                sub_entry = self._skills.get(sub_id)
                if sub_entry is None or sub_entry.state != SkillLifecycleState.ACTIVE:
                    raise SkillDispatchError(f"Sub-skill {sub_id!r} not active")
                sub_manifest = sub_entry.manifest
                sub_exec = sub_entry.executor or self._kind_executors[sub_manifest.runtime_kind]
            if set(sub_manifest.required_dof_groups).issubset(set(lease.dof_groups)):
                sub_ctx = SkillExecutionContext(
                    skill_id=sub_manifest.skill_id,
                    manifest=sub_manifest,
                    lease=lease,
                    control_generation=int(control_generation),
                    cancel_event=cancel_event,
                    sensor_bundle=bundle,
                    emit_action=_emit_action,
                    dispatch_subskill=_dispatch_subskill,
                    clock_ns=self._clock_ns,
                    metadata=dict(metadata or {}),
                )
                sub_out = sub_exec.execute(sub_manifest, sub_args, sub_ctx)
                return SkillDispatchReceipt(
                    ok=sub_out.ok,
                    skill_id=sub_manifest.skill_id,
                    version=sub_manifest.version,
                    runtime_kind=sub_manifest.runtime_kind,
                    state=SkillLifecycleState.ACTIVE if sub_out.ok else SkillLifecycleState.FAILED,
                    lease_id=lease.lease_id,
                    dof_groups=sub_manifest.required_dof_groups,
                    commands_emitted=sub_out.commands_emitted,
                    message=sub_out.message,
                    data=dict(sub_out.data),
                )
            return self.dispatch(
                sub_id,
                sub_args,
                control_generation=control_generation,
                sensor_bundle=bundle,
                priority=req_priority,
                preempt_conflict_policy=preempt_conflict_policy,
                now_mono_ns=now_mono_ns,
                metadata=metadata,
            )

        ctx = SkillExecutionContext(
            skill_id=manifest.skill_id,
            manifest=manifest,
            lease=lease,
            control_generation=int(control_generation),
            cancel_event=cancel_event,
            sensor_bundle=bundle,
            emit_action=_emit_action,
            dispatch_subskill=_dispatch_subskill,
            clock_ns=self._clock_ns,
            metadata=dict(metadata or {}),
        )

        with self._registry_lock:
            self._active_executions[manifest.skill_id] = cancel_event

        rolled_back = False
        ok = False
        state = SkillLifecycleState.ACTIVE
        msg = ""
        data: dict[str, Any] = {}
        try:
            outcome = executor.execute(manifest, args, ctx)
            ok = bool(outcome.ok) and not cancel_event.is_set() and not self._lease_manager.held
            msg = outcome.message
            data = dict(outcome.data)
            emitted_count = max(emitted_count, outcome.commands_emitted)
            if not ok:
                state = SkillLifecycleState.REVOKED if (preempt_box or cancel_event.is_set()) else SkillLifecycleState.FAILED
                hold_ts = self._clock_ns() if now_mono_ns is None else ts
                last_cmd_box.append(self._force_safe_hold(bundle, hold_ts, msg or "skill_failed_rollback"))
                rolled_back = True
        except Exception as exc:
            ok = False
            state = SkillLifecycleState.FAILED
            msg = f"{type(exc).__name__}: {exc}"
            hold_ts = self._clock_ns() if now_mono_ns is None else ts
            last_cmd_box.append(self._force_safe_hold(bundle, hold_ts, f"skill_exception:{type(exc).__name__}"))
            rolled_back = True
        finally:
            with self._registry_lock:
                if self._active_executions.get(manifest.skill_id) is cancel_event:
                    self._active_executions.pop(manifest.skill_id, None)
            # Release lease cleanly (idempotent if already preempted or revoked).
            try:
                self._lease_manager.release(lease.lease_id)
            except Exception:
                pass

        return SkillDispatchReceipt(
            ok=ok,
            skill_id=manifest.skill_id,
            version=manifest.version,
            runtime_kind=manifest.runtime_kind,
            state=state,
            lease_id=lease.lease_id,
            dof_groups=manifest.required_dof_groups,
            preempted=bool(preempt_box or cancel_event.is_set()),
            rolled_back_to_hold=rolled_back,
            commands_emitted=emitted_count,
            duration_ms=(time.perf_counter() - t_start) * 1000.0,
            message=msg,
            data=data,
            last_command=last_cmd_box[-1] if last_cmd_box else None,
        )
