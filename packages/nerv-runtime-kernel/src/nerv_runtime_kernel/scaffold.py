"""Ring-0 Zero-ROS kernel spine wiring DoFLeaseManager, KernelRingTap, and Ring-0 subsystem hooks."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from enum import StrEnum
import math
import threading
import time
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nerv_runtime_sdk.dof import (
    MCAP_TOPIC_ACTION_CMD,
    MCAP_TOPIC_EPISODE_EVENTS,
    MCAP_TOPIC_JOINT_STATES,
    ActuatorFrame,
    CanonicalActionPacket,
    ControlCommand,
    DoFGroup,
    DoFPartitionSpec,
    LeaseGrant,
    LeasePriority,
    LeaseRequest,
    SensorBundle,
)

from .arbiter import WholeBodyArbiter
from .lease_manager import DoFLeaseManager, LeaseConflictError, PreemptCallback, PreemptionReceipt
from .ring_tap import KernelRingTap, OverflowPolicy, _is_power_of_two
from .safety_shield import DoorwayApproachContext, SafetyShield


class KernelState(StrEnum):
    """Deterministic lifecycle state machine for Ring-0 Kernel Space."""

    BOOTING = "booting"
    DISARMED = "disarmed"
    ARMED = "armed"
    RUNNING = "running"
    ESTOP = "estop"
    SHUTDOWN = "shutdown"


class KernelStateError(RuntimeError):
    """Raised on an illegal KernelState transition or control operation while disarmed/estopped."""


class KernelConfig(BaseModel):
    """Immutable configuration for a Ring-0 Zero-ROS kernel runtime instance."""

    model_config = ConfigDict(extra="forbid")

    embodiment_id: str = Field(min_length=1)
    arbiter_hz: float = Field(default=50.0, gt=0.0, le=500.0)
    ring_tap_capacity: int = Field(default=1024, ge=2)
    ring_tap_overflow_policy: OverflowPolicy = "drop_newest"
    default_deadman_ttl_ms: float = Field(default=400.0, gt=0.0, le=30_000.0)
    always_on_ttl_ms: float = Field(default=30_000.0, gt=0.0, le=30_000.0)
    zero_ros: Literal[True] = True

    @field_validator("arbiter_hz", "default_deadman_ttl_ms", "always_on_ttl_ms")
    @classmethod
    def _validate_finite(cls, value: float) -> float:
        if isinstance(value, bool) or not math.isfinite(value):
            raise ValueError("numeric kernel configuration parameters must be finite")
        return float(value)

    @field_validator("ring_tap_capacity")
    @classmethod
    def _validate_power_of_two(cls, value: int) -> int:
        if not _is_power_of_two(value):
            raise ValueError(f"ring_tap_capacity must be a power of two >= 2, got {value!r}")
        return value


class WholeBodyArbiterHook(Protocol):
    """Extension contract implemented by WholeBodyArbiter."""

    def submit_packet(self, packet: CanonicalActionPacket) -> dict[DoFGroup, bool]: ...
    def synthesize(self, sensor_bundle: SensorBundle, now_mono_ns: int) -> ActuatorFrame: ...


class SafetyShieldHook(Protocol):
    """Extension contract implemented by SafetyShield."""

    def filter(self, frame: ActuatorFrame, sensor_bundle: SensorBundle, now_mono_ns: int) -> ControlCommand: ...


class SpatialCoreHook(Protocol):
    """Extension contract implemented by the Zero-ROS 3D L0/L1 Spatial Core."""

    def update(self, sensor_bundle: SensorBundle) -> dict[str, Any]: ...


class HalTransportHook(Protocol):
    """Extension contract implemented by Zero-ROS HAL transports."""

    def read_sensor_bundle(self) -> SensorBundle: ...
    def write_actuator_frame(self, command: ControlCommand) -> dict[str, Any]: ...
    def emergency_stop_hardware(self, reason: str) -> dict[str, Any]: ...
    def close(self) -> None: ...


class KernelSpineScaffold:
    """Ring-0 Zero-ROS spine combining ``DoFLeaseManager``, ``KernelRingTap``, and ``DoFPartitionSpec``.

    Lock hierarchy invariant:
    - ``_lifecycle_lock`` maps to ``L0_lifecycle_lock`` in ``KERNEL_LOCK_GRAPH`` and
      strictly precedes ``DoFLeaseManager._table_lock`` (``L1_lease_table_lock``).
    - ``KernelRingTap`` has zero lock interaction with ``L0`` or ``L1``.
    """

    def __init__(
        self,
        config: KernelConfig,
        partition_spec: DoFPartitionSpec,
        *,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        if partition_spec.embodiment_id != config.embodiment_id:
            raise ValueError(
                f"KernelConfig embodiment_id {config.embodiment_id!r} does not match "
                f"DoFPartitionSpec embodiment_id {partition_spec.embodiment_id!r}"
            )
        self._config = config
        self._partition_spec = partition_spec
        self._clock_ns = clock_ns
        self._lifecycle_lock = threading.Lock()
        # Isolated L4-tier HAL actuation serializer (never acquired inside L0, never acquires L0).
        self._hal_actuation_lock = threading.Lock()
        self._state: KernelState = KernelState.BOOTING
        self._control_generation: int = 0
        self._capabilities_revision: int = 0
        self._estop_epoch: int = 0
        self._hal_estop_active: bool = False
        self._hal_stopped_epoch: int = 0
        self._hal_closed: bool = False
        self._estop_reason: str = ""
        self._always_on_lease_ids: dict[DoFGroup, str] = {}

        self._lease_manager = DoFLeaseManager(
            partition_spec=partition_spec,
            always_on_groups=partition_spec.always_on_groups,
            clock_ns=clock_ns,
        )
        self._ring_tap = KernelRingTap(
            capacity=config.ring_tap_capacity,
            overflow_policy=config.ring_tap_overflow_policy,
        )

        # Pluggable Ring-0 subsystem attachment slots.
        self._arbiter: WholeBodyArbiterHook | None = None
        self._safety_shield: SafetyShieldHook | None = None
        self._spatial_core: SpatialCoreHook | None = None
        self._hal: HalTransportHook | None = None

    @property
    def config(self) -> KernelConfig:
        return self._config

    @property
    def partition_spec(self) -> DoFPartitionSpec:
        return self._partition_spec

    @property
    def lease_manager(self) -> DoFLeaseManager:
        return self._lease_manager

    @property
    def ring_tap(self) -> KernelRingTap:
        return self._ring_tap

    @property
    def state(self) -> KernelState:
        with self._lifecycle_lock:
            return self._state

    @property
    def control_generation(self) -> int:
        with self._lifecycle_lock:
            return self._control_generation

    @property
    def capabilities_revision(self) -> int:
        with self._lifecycle_lock:
            return self._capabilities_revision

    @property
    def arbiter(self) -> WholeBodyArbiterHook | None:
        return self._arbiter

    @property
    def safety_shield(self) -> SafetyShieldHook | None:
        return self._safety_shield

    @property
    def spatial_core(self) -> SpatialCoreHook | None:
        return self._spatial_core

    @property
    def hal(self) -> HalTransportHook | None:
        return self._hal

    def register_arbiter(self, arbiter: WholeBodyArbiterHook) -> None:
        with self._lifecycle_lock:
            self._arbiter = arbiter

    def register_safety_shield(self, shield: SafetyShieldHook) -> None:
        with self._lifecycle_lock:
            self._safety_shield = shield

    def register_spatial_core(self, spatial_core: SpatialCoreHook) -> None:
        with self._lifecycle_lock:
            self._spatial_core = spatial_core

    def register_hal(self, hal: HalTransportHook) -> None:
        with self._lifecycle_lock:
            self._hal = hal
        with self._hal_actuation_lock:
            self._hal_closed = False

    def _bind_always_on_leases_locked(
        self,
        now_ns: int,
        deferred: list[tuple[PreemptCallback, PreemptionReceipt]],
    ) -> None:
        self._always_on_lease_ids.clear()
        for group in self._partition_spec.always_on_groups:
            grant = self._lease_manager.acquire(
                LeaseRequest(
                    owner_id=f"kernel:always_on:{group.value}",
                    dof_groups=[group],
                    control_generation=self._control_generation,
                    priority=LeasePriority.SYSTEM_BALANCE,
                    ttl_ms=self._config.always_on_ttl_ms,
                    preemptable=False,
                    preempt_conflict_policy="preempt_lower",
                ),
                now_mono_ns=now_ns,
                deferred_callbacks=deferred,
            )
            self._always_on_lease_ids[group] = grant.lease_id

    def boot(self, *, now_mono_ns: int | None = None) -> dict[str, Any]:
        """Verify lock-graph acyclicity, bind always-on system leases, and enter ``DISARMED``."""
        ts = self._clock_ns() if now_mono_ns is None else now_mono_ns
        deferred: list[tuple[PreemptCallback, PreemptionReceipt]] = []
        with self._lifecycle_lock:
            if self._state != KernelState.BOOTING:
                raise KernelStateError(f"boot() requires BOOTING state, currently {self._state.value!r}")
            topo = self._lease_manager.verify_lock_graph()
            self._bind_always_on_leases_locked(ts, deferred)
            self._state = KernelState.DISARMED
            self._ring_tap.try_push(
                MCAP_TOPIC_EPISODE_EVENTS,
                {"event": "kernel_booted", "embodiment_id": self._config.embodiment_id},
                timestamp_ns=ts,
                control_generation=self._control_generation,
            )
            res = {
                "ok": True,
                "state": self._state.value,
                "lock_graph_nodes": len(topo),
                "always_on_leases": dict(self._always_on_lease_ids),
            }
        DoFLeaseManager.dispatch_callbacks(deferred)
        return res

    def arm(self, *, now_mono_ns: int | None = None) -> dict[str, Any]:
        """Transition ``DISARMED -> ARMED`` and increment ``control_generation``."""
        ts = self._clock_ns() if now_mono_ns is None else now_mono_ns
        with self._lifecycle_lock:
            if self._state != KernelState.DISARMED:
                raise KernelStateError(f"arm() requires DISARMED state, currently {self._state.value!r}")
            self._control_generation += 1
            self._lease_manager.advance_control_generation(self._control_generation)
            self._state = KernelState.ARMED
            self._ring_tap.try_push(
                MCAP_TOPIC_EPISODE_EVENTS,
                {"event": "kernel_armed", "control_generation": self._control_generation},
                timestamp_ns=ts,
                control_generation=self._control_generation,
            )
            return {"ok": True, "state": self._state.value, "control_generation": self._control_generation}

    def start(self, *, now_mono_ns: int | None = None) -> dict[str, Any]:
        """Transition ``ARMED -> RUNNING``."""
        ts = self._clock_ns() if now_mono_ns is None else now_mono_ns
        with self._lifecycle_lock:
            if self._state != KernelState.ARMED:
                raise KernelStateError(f"start() requires ARMED state, currently {self._state.value!r}")
            self._state = KernelState.RUNNING
            self._ring_tap.try_push(
                MCAP_TOPIC_EPISODE_EVENTS,
                {"event": "kernel_running", "control_generation": self._control_generation},
                timestamp_ns=ts,
                control_generation=self._control_generation,
            )
            return {"ok": True, "state": self._state.value, "control_generation": self._control_generation}

    def disarm(self, reason: str = "operator_disarm", *, now_mono_ns: int | None = None) -> dict[str, Any]:
        """Revoke all user leases (preserving always-on balance leases) and enter ``DISARMED``."""
        ts = self._clock_ns() if now_mono_ns is None else now_mono_ns
        deferred: list[tuple[PreemptCallback, PreemptionReceipt]] = []
        with self._lifecycle_lock:
            if self._state in (KernelState.BOOTING, KernelState.ESTOP, KernelState.SHUTDOWN):
                raise KernelStateError(f"disarm() not permitted from {self._state.value!r}")
            self._control_generation += 1
            gen = self._control_generation
            rev = self._lease_manager.revoke_all(
                new_control_generation=gen,
                reason=reason,
                hold=False,
                preserve_always_on=True,
                now_mono_ns=ts,
                deferred_callbacks=deferred,
            )
            self._state = KernelState.DISARMED
            self._ring_tap.try_push(
                MCAP_TOPIC_EPISODE_EVENTS,
                {"event": "kernel_disarmed", "reason": reason},
                timestamp_ns=ts,
                control_generation=gen,
            )
        DoFLeaseManager.dispatch_callbacks(deferred)
        return {
            "ok": True,
            "state": KernelState.DISARMED.value,
            "control_generation": gen,
            "revoked_lease_ids": rev["revoked_lease_ids"],
        }

    def estop(self, reason: str = "estop", *, now_mono_ns: int | None = None) -> dict[str, Any]:
        """Immediately revoke all leases, latch ``ESTOP``, trigger HAL stop, then dispatch callbacks."""
        ts = self._clock_ns() if now_mono_ns is None else now_mono_ns
        deferred: list[tuple[PreemptCallback, PreemptionReceipt]] = []
        with self._lifecycle_lock:
            if self._state == KernelState.SHUTDOWN:
                raise KernelStateError("estop() called after kernel SHUTDOWN")
            self._control_generation += 1
            gen = self._control_generation
            self._estop_epoch += 1
            estop_epoch = self._estop_epoch
            estop_reason = str(reason or "estop")
            self._estop_reason = estop_reason
            rev = self._lease_manager.revoke_all(
                new_control_generation=gen,
                reason=estop_reason,
                hold=True,
                preserve_always_on=False,
                now_mono_ns=ts,
                deferred_callbacks=deferred,
            )
            self._always_on_lease_ids.clear()
            self._state = KernelState.ESTOP
            hal = self._hal
            self._ring_tap.try_push(
                MCAP_TOPIC_ACTION_CMD,
                {"event": "estop", "reason": estop_reason},
                timestamp_ns=ts,
                control_generation=gen,
            )

        hal_ack: dict[str, Any] | None = None
        with self._hal_actuation_lock:
            self._hal_estop_active = True
            self._hal_stopped_epoch = max(self._hal_stopped_epoch, estop_epoch)
            if hal is not None and not self._hal_closed:
                hal_ack = hal.emergency_stop_hardware(estop_reason)
        DoFLeaseManager.dispatch_callbacks(deferred)
        return {
            "ok": True,
            "state": KernelState.ESTOP.value,
            "held": True,
            "reason": estop_reason,
            "control_generation": gen,
            "revoked_lease_ids": rev["revoked_lease_ids"],
            "hal_ack": hal_ack,
        }

    def release_estop(self, *, now_mono_ns: int | None = None) -> dict[str, Any]:
        """Release ``ESTOP`` into ``DISARMED`` (never directly into ``ARMED`` or ``RUNNING``)."""
        ts = self._clock_ns() if now_mono_ns is None else now_mono_ns
        deferred: list[tuple[PreemptCallback, PreemptionReceipt]] = []
        with self._lifecycle_lock:
            if self._state != KernelState.ESTOP:
                raise KernelStateError(
                    f"release_estop() requires ESTOP state, currently {self._state.value!r}"
                )
            self._lease_manager.release_hold()
            self._estop_reason = ""
            self._control_generation += 1
            gen = self._control_generation
            rel_epoch = self._estop_epoch
            self._lease_manager.advance_control_generation(gen)
            self._bind_always_on_leases_locked(ts, deferred)
            self._state = KernelState.DISARMED
            hal = self._hal
            self._ring_tap.try_push(
                MCAP_TOPIC_EPISODE_EVENTS,
                {"event": "estop_released", "state": self._state.value},
                timestamp_ns=ts,
                control_generation=gen,
            )
        with self._hal_actuation_lock:
            if self._hal_stopped_epoch <= rel_epoch:
                self._hal_estop_active = False
                if hal is not None and not self._hal_closed and hasattr(hal, "clear_estop"):
                    hal.clear_estop()  # type: ignore[attr-defined]
        DoFLeaseManager.dispatch_callbacks(deferred)
        return {
            "ok": True,
            "state": KernelState.DISARMED.value,
            "held": False,
            "control_generation": gen,
        }

    def shutdown(self, reason: str = "shutdown", *, now_mono_ns: int | None = None) -> dict[str, Any]:
        """Revoke all leases, close HAL if registered, dispatch callbacks, and enter ``SHUTDOWN``."""
        ts = self._clock_ns() if now_mono_ns is None else now_mono_ns
        deferred: list[tuple[PreemptCallback, PreemptionReceipt]] = []
        with self._lifecycle_lock:
            if self._state == KernelState.SHUTDOWN:
                return {"ok": True, "state": KernelState.SHUTDOWN.value}
            self._control_generation += 1
            gen = self._control_generation
            self._lease_manager.revoke_all(
                new_control_generation=gen,
                reason=reason,
                hold=False,
                preserve_always_on=False,
                now_mono_ns=ts,
                deferred_callbacks=deferred,
            )
            self._always_on_lease_ids.clear()
            self._state = KernelState.SHUTDOWN
            hal = self._hal
            self._hal = None
            self._arbiter = None
            self._safety_shield = None
            self._spatial_core = None
            self._ring_tap.try_push(
                MCAP_TOPIC_EPISODE_EVENTS,
                {"event": "kernel_shutdown", "reason": reason},
                timestamp_ns=ts,
                control_generation=gen,
            )
        with self._hal_actuation_lock:
            self._hal_closed = True
            self._hal_estop_active = True
            if hal is not None:
                hal.close()
        DoFLeaseManager.dispatch_callbacks(deferred)
        return {"ok": True, "state": KernelState.SHUTDOWN.value}

    def acquire_lease(
        self,
        req: LeaseRequest,
        *,
        on_preempt: PreemptCallback | None = None,
        allow_preempt: bool | None = None,
        now_mono_ns: int | None = None,
    ) -> LeaseGrant:
        """Atomically gate and acquire a multi-group DoF lease under ``L0 -> L1`` lock ordering."""
        ts = self._clock_ns() if now_mono_ns is None else now_mono_ns
        deferred: list[tuple[PreemptCallback, PreemptionReceipt]] = []
        with self._lifecycle_lock:
            if self._state == KernelState.SHUTDOWN:
                raise KernelStateError("Cannot acquire leases after kernel SHUTDOWN")
            if req.priority < LeasePriority.SAFETY_ESTOP:
                if self._state not in (KernelState.ARMED, KernelState.RUNNING):
                    raise KernelStateError(
                        f"User lease acquisition requires ARMED or RUNNING state, currently {self._state.value!r}"
                    )
                if req.control_generation != self._control_generation:
                    raise LeaseConflictError(
                        f"Stale or mismatched control_generation: request has {req.control_generation}, "
                        f"kernel is at {self._control_generation}",
                        conflicting_groups=tuple(req.dof_groups),
                    )
            grant = self._lease_manager.acquire(
                req,
                on_preempt=on_preempt,
                allow_preempt=allow_preempt,
                now_mono_ns=ts,
                deferred_callbacks=deferred,
            )
        DoFLeaseManager.dispatch_callbacks(deferred)
        return grant

    def emit_telemetry(
        self,
        topic: str,
        payload: Any,
        *,
        timestamp_ns: int | None = None,
    ) -> bool:
        """Push one agent-visible telemetry frame through ``KernelRingTap`` (rejects ``/gt/*``)."""
        return self._ring_tap.try_push(
            topic,
            payload,
            timestamp_ns=timestamp_ns,
            control_generation=self._control_generation,
        )

    def step_control_cycle(
        self,
        *,
        sensor_bundle: SensorBundle | None = None,
        action_packet: CanonicalActionPacket | None = None,
        point_cloud: Any | None = None,
        doorway_context: DoorwayApproachContext | None = None,
        joint_temps_c: Mapping[str, float] | None = None,
        now_mono_ns: int | None = None,
    ) -> dict[str, Any]:
        """Run one deterministic Ring-0 control cycle across HAL, SpatialCore, Arbiter & SafetyShield.

        Strictly preserves ``KERNEL_LOCK_GRAPH`` discipline: ``_lifecycle_lock`` (``L0``) is never
        held across HAL I/O (``L4``), SLAM updates (``L5``), arbiter synthesis (``L1->L2``), or
        safety filtering (``L3``). Re-verifies kernel state before HAL actuation so a concurrent
        ``estop()`` or ``shutdown()`` can never be overwritten by an in-flight tick.
        """
        ts = self._clock_ns() if now_mono_ns is None else now_mono_ns
        with self._lifecycle_lock:
            state = self._state
            gen = self._control_generation
            arbiter = self._arbiter
            shield = self._safety_shield
            spatial = self._spatial_core
            hal = self._hal

        if state == KernelState.SHUTDOWN:
            raise KernelStateError("Cannot run step_control_cycle() after kernel SHUTDOWN")
        if arbiter is None:
            raise KernelStateError("step_control_cycle() requires a registered WholeBodyArbiterHook")

        # 1. Read Zero-GT SensorBundle (L4 isolated).
        if sensor_bundle is None:
            if hal is None:
                raise KernelStateError("step_control_cycle() requires sensor_bundle or a registered HAL")
            sensor_bundle = hal.read_sensor_bundle()

        # 2. Update 3D Spatial Core if attached (L5 isolated).
        spatial_out: dict[str, Any] | None = None
        obstacles_3d: list[tuple[float, float, float]] = []
        if spatial is not None:
            if point_cloud is not None:
                spatial_out = spatial.update(sensor_bundle, point_cloud=point_cloud)  # type: ignore[call-arg]
            else:
                spatial_out = spatial.update(sensor_bundle)
            if hasattr(spatial, "latest_obstacles_3d"):
                obstacles_3d = list(spatial.latest_obstacles_3d())  # type: ignore[attr-defined]

        # 3. Stage upstream CanonicalActionPacket only while RUNNING (L1 -> L2).
        submit_outcomes: dict[DoFGroup, bool] = {}
        if action_packet is not None:
            if state == KernelState.RUNNING:
                if isinstance(arbiter, WholeBodyArbiter):
                    submit_outcomes = arbiter.submit_packet(action_packet, now_mono_ns=ts)
                else:
                    submit_outcomes = arbiter.submit_packet(action_packet)
                if any(submit_outcomes.values()) and isinstance(shield, SafetyShield):
                    shield.record_heartbeat(min(ts, action_packet.timestamp_ns))
            else:
                submit_outcomes = {g: False for g in action_packet.group_commands}

        # 4. Synthesize full-body ActuatorFrame (L1 -> L2).
        frame = arbiter.synthesize(sensor_bundle, ts)

        # 5. Re-check lifecycle state atomically before safety filter & HAL write.
        with self._lifecycle_lock:
            post_state = self._state
            post_gen = self._control_generation

        force_hold = post_state != KernelState.RUNNING or post_gen != gen
        hold_reason = ""
        if post_state != KernelState.RUNNING:
            hold_reason = f"kernel_state_{post_state.value}"
        elif post_gen != gen:
            hold_reason = "control_generation_changed"

        # 6. Non-bypassable Ring-0 SafetyShield filter (L3 isolated).
        if isinstance(shield, SafetyShield):
            command = shield.filter(
                frame,
                sensor_bundle,
                ts,
                obstacles_3d=obstacles_3d,
                doorway_context=doorway_context,
                joint_temps_c=joint_temps_c,
                force_hold=force_hold,
                hold_reason=hold_reason,
            )
        elif shield is not None:
            command = shield.filter(frame, sensor_bundle, ts)
            if force_hold and not command.hold_active:
                command = command.model_copy(update={"hold_active": True})
        else:
            command = ControlCommand(
                timestamp_ns=ts,
                control_generation=frame.control_generation,
                actuator_frame=frame,
                safety_filtered=False,
                hold_active=force_hold,
                source_id="kernel:scaffold",
                lease_ids=dict(frame.source_leases),
            )

        # 7. Write filtered command to HAL unless ESTOP/SHUTDOWN latched concurrently (L4 isolated).
        hal_ack: dict[str, Any] | None = None
        if hal is not None:
            with self._hal_actuation_lock:
                if self._hal_closed or post_state == KernelState.SHUTDOWN:
                    hal_ack = {"ok": True, "skipped": "state_shutdown"}
                elif self._hal_estop_active or post_state == KernelState.ESTOP:
                    hal_ack = {"ok": True, "skipped": "state_estop"}
                else:
                    hal_ack = hal.write_actuator_frame(command)

        # 8. Emit lock-free Zero-GT telemetry onto KernelRingTap.
        self._ring_tap.try_push(
            MCAP_TOPIC_JOINT_STATES,
            {
                "joint_names": list(sensor_bundle.joint_names),
                "q": list(sensor_bundle.joint_positions_rad),
                "qd": list(sensor_bundle.joint_velocities_rad_s),
            },
            timestamp_ns=ts,
            control_generation=post_gen,
        )
        self._ring_tap.try_push(
            MCAP_TOPIC_ACTION_CMD,
            {
                "hold_active": command.hold_active,
                "safety_filtered": command.safety_filtered,
                "base_twist_cmd": list(command.actuator_frame.base_twist_cmd),
            },
            timestamp_ns=ts,
            control_generation=post_gen,
        )

        return {
            "ok": True,
            "state": post_state.value,
            "control_generation": post_gen,
            "timestamp_ns": ts,
            "submit_outcomes": {g.value: ok for g, ok in submit_outcomes.items()},
            "hold_active": command.hold_active,
            "safety_filtered": command.safety_filtered,
            "actuator_frame": frame,
            "control_command": command,
            "spatial": spatial_out,
            "hal_ack": hal_ack,
        }

    def health_snapshot(self, *, now_mono_ns: int | None = None) -> dict[str, Any]:
        """Return a consistent health and diagnostics snapshot for Ring-0 Kernel Space."""
        with self._lifecycle_lock:
            state = self._state
            gen = self._control_generation
            rev = self._capabilities_revision
            estop_reason = self._estop_reason
            hooks = {
                "arbiter": self._arbiter is not None,
                "safety_shield": self._safety_shield is not None,
                "spatial_core": self._spatial_core is not None,
                "hal": self._hal is not None,
            }
        active = self._lease_manager.snapshot_active_leases(now_mono_ns=now_mono_ns)
        tap_stats = self._ring_tap.stats()
        return {
            "ok": state != KernelState.SHUTDOWN,
            "embodiment_id": self._config.embodiment_id,
            "zero_ros": self._config.zero_ros,
            "state": state.value,
            "held": state == KernelState.ESTOP or self._lease_manager.held,
            "hold_reason": estop_reason,
            "control_generation": gen,
            "capabilities_revision": rev,
            "lease_epoch": self._lease_manager.lease_epoch,
            "active_leases": {g.value: lease.lease_id for g, lease in active.items()},
            "always_on_groups": [g.value for g in sorted(self._lease_manager.always_on_groups, key=lambda x: x.value)],
            "hooks": hooks,
            "ring_tap": {
                "capacity": tap_stats.capacity,
                "depth": tap_stats.depth,
                "published_count": tap_stats.published_count,
                "consumed_count": tap_stats.consumed_count,
                "dropped_count": tap_stats.dropped_count,
                "overwritten_count": tap_stats.overwritten_count,
                "last_seq": tap_stats.last_seq,
                "overflow_policy": tap_stats.overflow_policy,
            },
        }
