"""Protocol 3.3 RuntimeProvider entry point for the Zero-ROS Ring-0 kernel."""
from __future__ import annotations

from typing import Any

from nerv_runtime_sdk.contracts import (
    PROTOCOL_MAJOR,
    PROTOCOL_MINOR,
    EnvironmentBinding,
    RobotProfile,
    RuntimeManifest,
)
from nerv_runtime_sdk.dof import DoFGroup, DoFGroupEntry, DoFPartitionSpec
from nerv_runtime_sdk.skill_v2 import SkillReloadRequest, SkillReloadResult

from .arbiter import ArbiterConfig, WholeBodyArbiter
from .hal import WorldAdapterDirectHal, WorldAdapterIpcShmHal
from .lease_manager import LeaseConflictError
from .safety_shield import SafetyShield, SafetyShieldConfig
from .scaffold import KernelConfig, KernelSpineScaffold, KernelState
from .skill_dispatcher import SkillDispatcher, SkillDispatchError
from .spatial_core import ZeroRosSpatialCore
from .trust_v3 import STORE_VERSION_V2, STORE_VERSION_V3, KernelTrustStore

PROVIDER_ID = "kernel"
PROVIDER_VERSION = "1.2.3"


def _default_partition_for_profile(profile: RobotProfile) -> DoFPartitionSpec:
    cfg = dict(profile.configuration or {})
    raw_partition = cfg.get("dof_partitions")
    if isinstance(raw_partition, dict):
        return DoFPartitionSpec.model_validate(raw_partition)
    return DoFPartitionSpec(
        embodiment_id=profile.id,
        kinematic_class="fixed_base",
        groups={
            DoFGroup.AUX: DoFGroupEntry(joints=["aux_noop"], control_modes=["zero_hold"]),
        },
    )


class KernelRuntime:
    """Protocol 3.3 ``RobotRuntime`` adapter backed by ``KernelSpineScaffold``."""

    def __init__(self, profile: RobotProfile, binding: EnvironmentBinding) -> None:
        self.profile = profile
        self.binding = binding
        self.name = profile.id
        self.family = profile.family
        self.version = PROVIDER_VERSION

        cfg = dict(binding.configuration or {})
        partition = _default_partition_for_profile(profile)
        kcfg = KernelConfig(
            embodiment_id=partition.embodiment_id,
            arbiter_hz=float(cfg.get("arbiter_hz", 50.0)),
            ring_tap_capacity=int(cfg.get("ring_tap_capacity", 1024)),
            ring_tap_overflow_policy=str(cfg.get("ring_tap_overflow_policy", "drop_newest")),
            default_deadman_ttl_ms=float(cfg.get("default_deadman_ttl_ms", 400.0)),
        )
        self.scaffold = KernelSpineScaffold(kcfg, partition)
        arb_cfg = ArbiterConfig(control_dt_s=1.0 / max(1.0, kcfg.arbiter_hz))
        arbiter = WholeBodyArbiter(
            partition,
            self.scaffold.lease_manager,
            joint_map=profile.configuration.get("joint_map") if isinstance(profile.configuration, dict) else None,
            config=arb_cfg,
        )
        base_entry = partition.groups.get(DoFGroup.BASE)
        base_non_holonomic = (
            base_entry.non_holonomic
            if base_entry is not None
            else (partition.kinematic_class not in ("holonomic_omni", "swerve_omni"))
        )
        shield = SafetyShield(
            SafetyShieldConfig(
                deadman_ttl_ms=kcfg.default_deadman_ttl_ms,
                control_dt_s=1.0 / max(1.0, kcfg.arbiter_hz),
                wheel_track_m=arb_cfg.wheel_track_m,
                wheel_radius_m=arb_cfg.wheel_radius_m,
                non_holonomic=base_non_holonomic,
                joint_limits={s.name: (s.q_min, s.q_max) for s in arbiter.joint_specs},
                velocity_limits={s.name: s.velocity_limit_si for s in arbiter.joint_specs},
                torque_limits={s.name: s.torque_limit_si for s in arbiter.joint_specs},
                expected_drive_modes={s.name: s.drive_mode for s in arbiter.joint_specs},
            )
        )
        kinematics = "holonomic" if partition.kinematic_class in ("holonomic_omni", "swerve_omni") else "diff_drive"
        spatial = ZeroRosSpatialCore(kinematics=kinematics)
        self.scaffold.register_arbiter(arbiter)
        self.scaffold.register_safety_shield(shield)
        self.scaffold.register_spatial_core(spatial)
        raw_trust_ver = cfg.get("trust_store_version", STORE_VERSION_V2)
        if isinstance(raw_trust_ver, bool) or not isinstance(raw_trust_ver, int) or raw_trust_ver not in (STORE_VERSION_V2, STORE_VERSION_V3):
            raise ValueError(
                f"Unsupported trust_store_version={raw_trust_ver!r}; expected {STORE_VERSION_V2} or {STORE_VERSION_V3}"
            )
        self.trust_store = KernelTrustStore(store_version=raw_trust_ver)
        self.skill_dispatcher = SkillDispatcher(
            self.scaffold.lease_manager,
            arbiter,
            shield,
            trust_store=self.trust_store,
            embodiment_id=partition.embodiment_id,
        )

        hal_kind = str(cfg.get("hal_transport", "")).strip().lower()
        if hal_kind == "direct":
            self.scaffold.register_hal(
                WorldAdapterDirectHal(
                    embodiment_id=partition.embodiment_id,
                    joint_names=tuple(s.name for s in arbiter.joint_specs),
                )
            )
        elif hal_kind == "ipc_shm":
            self.scaffold.register_hal(
                WorldAdapterIpcShmHal(embodiment_id=partition.embodiment_id)
            )

    @property
    def held(self) -> bool:
        return self.scaffold.state == KernelState.ESTOP or self.scaffold.lease_manager.held

    def prepare(self) -> dict[str, Any]:
        if self.scaffold.state == KernelState.BOOTING:
            return self.scaffold.boot()
        return {"ok": True, "state": self.scaffold.state.value}

    def actions(self) -> list[dict[str, Any]]:
        base_actions: list[dict[str, Any]] = [
            {
                "name": "kernel_health",
                "kind": "read",
                "description": "Read Ring-0 kernel state, active DoF leases, and telemetry ring statistics.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            }
        ]
        base_actions.extend(self.skill_dispatcher.action_descriptors())
        return base_actions

    def reload_skills(self, req: SkillReloadRequest) -> SkillReloadResult:
        """Atomic Protocol 3.3 skill hot-reload handler consumed by ``BodyNode.reload_skills()``."""
        return self.skill_dispatcher.handle_reload_request(req)

    def sensor_names(self) -> list[str]:
        return []

    def observe(self) -> tuple[dict[str, Any], list[tuple[str, bytes]]]:
        return self.scaffold.health_snapshot(), []

    def invoke(self, name: str, *, _progress: Any = None, **arguments: Any) -> dict[str, Any]:
        if name == "kernel_health":
            return {"ok": True, "data": self.scaffold.health_snapshot()}
        if self.skill_dispatcher.get_skill_manifest(name) is not None:
            if self.held:
                return {
                    "ok": False,
                    "held": True,
                    "skill_id": name,
                    "message": f"Kernel is held/E-Stop; refusing to invoke skill {name!r}",
                }
            try:
                receipt = self.skill_dispatcher.dispatch(
                    name,
                    arguments,
                    control_generation=self.scaffold.control_generation,
                )
            except (LeaseConflictError, SkillDispatchError) as exc:
                return {"ok": False, "skill_id": name, "message": str(exc)}
            return {
                "ok": receipt.ok,
                "skill_id": receipt.skill_id,
                "version": receipt.version,
                "runtime_kind": receipt.runtime_kind.value,
                "state": receipt.state.value,
                "lease_id": receipt.lease_id,
                "preempted": receipt.preempted,
                "rolled_back_to_hold": receipt.rolled_back_to_hold,
                "commands_emitted": receipt.commands_emitted,
                "message": receipt.message,
                "data": receipt.data,
            }
        return {"ok": False, "message": f"Unknown kernel action: {name!r}"}

    def cancel_current(self, reason: str = "cancelled") -> dict[str, Any]:
        if self.scaffold.state in (KernelState.ARMED, KernelState.RUNNING):
            res = self.scaffold.disarm(reason=reason)
            return {**res, "stop_confirmed": True, "stop_state": "stopped"}
        return {"ok": True, "stop_confirmed": True, "stop_state": "stopped", "reason": reason}

    def hold(self, reason: str = "operator") -> dict[str, Any]:
        res = self.scaffold.estop(reason=reason)
        return {**res, "stop_confirmed": True, "stop_state": "held"}

    def release(self) -> dict[str, Any]:
        if self.scaffold.state == KernelState.ESTOP:
            return self.scaffold.release_estop()
        return {"ok": True, "held": False, "state": self.scaffold.state.value}

    def status(self) -> dict[str, Any]:
        snap = self.scaffold.health_snapshot()
        snap["stop_evidence"] = {"stop_confirmed": True}
        return snap

    def stream_jpeg(self) -> bytes | None:
        return None

    def config_options(self) -> list[dict[str, Any]]:
        return []

    def set_option(self, key: str, value: str) -> dict[str, Any]:
        return {"ok": False, "message": f"Unsupported kernel runtime option: {key!r}"}

    def set_armed(self, enabled: bool) -> dict[str, Any]:
        if enabled:
            if self.scaffold.state == KernelState.BOOTING:
                self.scaffold.boot()
            if self.scaffold.state == KernelState.DISARMED:
                return self.scaffold.arm()
            return {"ok": True, "state": self.scaffold.state.value}
        if self.scaffold.state in (KernelState.ARMED, KernelState.RUNNING):
            return self.scaffold.disarm("disarmed")
        return {"ok": True, "state": self.scaffold.state.value}

    def close(self) -> None:
        self.scaffold.shutdown(reason="close")


class KernelProvider:
    """Metadata-only Zero-ROS Ring-0 provider registered under ``nerv.runtime_providers``."""

    def describe(self) -> RuntimeManifest:
        return RuntimeManifest(
            id=PROVIDER_ID,
            version=PROVIDER_VERSION,
            protocol_major=PROTOCOL_MAJOR,
            protocol_minor=PROTOCOL_MINOR,
            features=[
                "zero_ros",
                "protocol_3_3",
                "dof_lease_manager",
                "spsc_ring_tap",
                "whole_body_arbiter",
                "safety_shield",
                "spatial_core_3d",
                "ipc_shm_hal",
                "zmq_hal",
                "zenoh_bus",
                "skill_os",
                "trust_store_v3_ed25519",
                "skill_forge_f0_f4",
                "sim",
                "real",
            ],
            configuration_schema={
                "type": "object",
                "properties": {
                    "arbiter_hz": {"type": "number", "exclusiveMinimum": 0, "maximum": 500},
                    "ring_tap_capacity": {"type": "integer", "minimum": 2},
                    "ring_tap_overflow_policy": {
                        "type": "string",
                        "enum": ["drop_newest", "overwrite_oldest"],
                    },
                    "default_deadman_ttl_ms": {"type": "number", "exclusiveMinimum": 0, "maximum": 30000},
                },
            },
            source={"adapter": "nerv-runtime-kernel", "zero_ros": True},
        )

    def create(self, profile: RobotProfile, binding: EnvironmentBinding) -> KernelRuntime:
        return KernelRuntime(profile, binding)
