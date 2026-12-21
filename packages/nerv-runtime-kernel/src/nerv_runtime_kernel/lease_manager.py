"""Deadlock-free, atomic multi-group DoF lease manager built on frozen Protocol 3.3 contracts."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
import threading
import time
from typing import Any, Literal
import uuid

from nerv_runtime_sdk.dof import (
    DOF_GROUP_RANK,
    DOF_LOCK_ORDER,
    KERNEL_LOCK_GRAPH,
    DoFGroup,
    DoFLease,
    DoFPartitionSpec,
    LeaseGrant,
    LeasePriority,
    LeaseRequest,
    LeaseState,
    assert_lock_graph_acyclic,
    canonical_dof_order,
)

# Canonical priority aliases strictly aligned with frozen LeasePriority IntEnum.
PRIORITY_BACKGROUND = LeasePriority.IDLE_BACKGROUND
PRIORITY_NORMAL = LeasePriority.USER_SKILL
PRIORITY_HIGH = LeasePriority.USER_TRACKER
PRIORITY_TELEOP = LeasePriority.HUMAN_TELEOP
PRIORITY_KERNEL_ALWAYS_ON = LeasePriority.SYSTEM_BALANCE
PRIORITY_SAFETY_ESTOP = LeasePriority.SAFETY_ESTOP

PRIORITY_BY_NAME: dict[str, LeasePriority] = {
    "background": PRIORITY_BACKGROUND,
    "idle_background": PRIORITY_BACKGROUND,
    "teleop_assist": LeasePriority.TELEOP_ASSIST,
    "normal": PRIORITY_NORMAL,
    "user_skill": PRIORITY_NORMAL,
    "high": PRIORITY_HIGH,
    "user_tracker": PRIORITY_HIGH,
    "human_teleop": PRIORITY_TELEOP,
    "kernel_always_on": PRIORITY_KERNEL_ALWAYS_ON,
    "system_balance": PRIORITY_KERNEL_ALWAYS_ON,
    "safety_estop": PRIORITY_SAFETY_ESTOP,
}


def resolve_lease_priority(priority: LeasePriority | str | int) -> LeasePriority:
    """Resolve a ``LeasePriority`` enum, alias name, or integer rank."""
    if isinstance(priority, LeasePriority):
        return priority
    if isinstance(priority, bool):
        raise ValueError("priority must not be bool")
    if isinstance(priority, str):
        key = priority.strip().lower()
        if key in PRIORITY_BY_NAME:
            return PRIORITY_BY_NAME[key]
        raise ValueError(f"Unknown lease priority alias: {priority!r}")
    if isinstance(priority, int):
        return LeasePriority(priority)
    raise ValueError(f"Unsupported lease priority type: {type(priority).__name__}")


def build_full_kernel_lock_graph() -> dict[str, tuple[str, ...]]:
    """Extend ``KERNEL_LOCK_GRAPH`` with the 9-rank per-DoF-group lock chain for runtime DAG checks."""
    graph: dict[str, tuple[str, ...]] = dict(KERNEL_LOCK_GRAPH)
    group_nodes = [f"L1_dof_group_{DOF_GROUP_RANK[g]}_{g.value}" for g in DOF_LOCK_ORDER]
    graph["L1_lease_table_lock"] = (group_nodes[0], *graph["L1_lease_table_lock"])
    for idx, node_name in enumerate(group_nodes):
        if idx + 1 < len(group_nodes):
            graph[node_name] = (group_nodes[idx + 1],)
        else:
            graph[node_name] = ("L2_arbiter_blend_lock",)
    return graph


class LeaseConflictError(RuntimeError):
    """Raised when an atomic multi-group lease acquisition fails due to an unpreemptable conflict."""

    def __init__(
        self,
        message: str,
        *,
        conflicting_groups: tuple[DoFGroup, ...] = (),
        holder_lease_ids: tuple[str, ...] = (),
    ) -> None:
        self.conflicting_groups = conflicting_groups
        self.holder_lease_ids = holder_lease_ids
        super().__init__(message)


class AlwaysOnGroupProtectedError(LeaseConflictError):
    """Raised when a non-safety caller attempts to steal or preempt an ``always_on`` DoF group."""


@dataclass(frozen=True, slots=True)
class PreemptionReceipt:
    """Immutable audit receipt emitted whenever an active lease is preempted or evicted."""

    evicted_lease_id: str
    evicted_owner_id: str
    evicted_priority: LeasePriority
    evicted_groups: tuple[DoFGroup, ...]
    conflict_groups: tuple[DoFGroup, ...]
    preempted_by_lease_id: str
    preempted_by_owner_id: str
    preempted_by_priority: LeasePriority
    reason: str
    timestamp_mono_ns: int


PreemptCallback = Callable[[PreemptionReceipt], None]


@dataclass(slots=True)
class _ActiveRecord:
    lease: DoFLease
    preemptable: bool
    on_preempt: PreemptCallback | None


class DoFLeaseManager:
    """Thread-safe, deadlock-free atomic multi-DoF lease manager.

    Deadlock-freedom guarantee:
    - All internal lock acquisitions strictly obey the acyclic DAG checked by
      ``assert_lock_graph_acyclic(build_full_kernel_lock_graph())``:
      ``L1_lease_table_lock -> L1_dof_group_0 .. L1_dof_group_8``.
    - Multi-group requests are normalized via ``canonical_dof_order`` and per-group
      locks are always acquired in strictly ascending ``DOF_GROUP_RANK`` order.
    - All conflict validation runs to completion before mutating any group slot; any
      conflict aborts cleanly with zero partial grants and zero evictions.
    - Preemption callbacks execute strictly outside all locks, preventing re-entrancy
      and callback-induced ABBA deadlocks.
    """

    def __init__(
        self,
        *,
        partition_spec: DoFPartitionSpec | None = None,
        always_on_groups: Iterable[DoFGroup | str] = (),
        clock_ns: Callable[[], int] = time.monotonic_ns,
        max_receipt_history: int = 1024,
    ) -> None:
        if max_receipt_history < 1:
            raise ValueError("max_receipt_history must be >= 1")
        self._clock_ns = clock_ns
        self._partition_spec = partition_spec
        self._allowed_groups: frozenset[DoFGroup] = (
            frozenset(partition_spec.groups.keys())
            if partition_spec is not None
            else frozenset(DOF_LOCK_ORDER)
        )
        always_on_set: set[DoFGroup] = set(canonical_dof_order(always_on_groups))
        if partition_spec is not None:
            always_on_set.update(partition_spec.always_on_groups)
        self._always_on_groups: frozenset[DoFGroup] = frozenset(always_on_set)

        # Verify static and extended kernel lock graphs are strictly acyclic at startup.
        self._full_lock_graph = build_full_kernel_lock_graph()
        self.verify_lock_graph()

        # L1_lease_table_lock precedes all 9 canonical per-group locks (0..8).
        self._table_lock = threading.Lock()
        self._group_locks: dict[DoFGroup, threading.Lock] = {
            group: threading.Lock() for group in DOF_LOCK_ORDER
        }
        self._group_holders: dict[DoFGroup, str | None] = {group: None for group in DOF_LOCK_ORDER}
        self._records: dict[str, _ActiveRecord] = {}
        self._lease_epoch: int = 0
        self._control_generation: int = 0
        self._held: bool = False
        self._hold_reason: str = ""
        self._receipts: list[PreemptionReceipt] = []
        self._max_receipt_history = max_receipt_history

    @property
    def partition_spec(self) -> DoFPartitionSpec | None:
        return self._partition_spec

    @property
    def always_on_groups(self) -> frozenset[DoFGroup]:
        return self._always_on_groups

    @property
    def lease_epoch(self) -> int:
        with self._table_lock:
            return self._lease_epoch

    @property
    def held(self) -> bool:
        with self._table_lock:
            return self._held

    def verify_lock_graph(self) -> list[str]:
        """Run runtime acyclicity checks on both ``KERNEL_LOCK_GRAPH`` and the 9-rank DoF graph."""
        assert_lock_graph_acyclic(KERNEL_LOCK_GRAPH)
        return assert_lock_graph_acyclic(self._full_lock_graph)

    def _now_ns(self, now_mono_ns: int | None) -> int:
        ts = self._clock_ns() if now_mono_ns is None else now_mono_ns
        if isinstance(ts, bool) or not isinstance(ts, int) or ts < 0:
            raise ValueError(f"monotonic timestamp must be a non-negative integer, got {ts!r}")
        return ts

    def _acquire_group_locks_canonical(self, stack: ExitStack, groups: Iterable[DoFGroup]) -> tuple[DoFGroup, ...]:
        ordered = canonical_dof_order(groups)
        for group in ordered:
            stack.enter_context(self._group_locks[group])
        return ordered

    def _expire_record_locked(self, lease_id: str) -> DoFLease | None:
        rec = self._records.pop(lease_id, None)
        if rec is None:
            return None
        for g in rec.lease.dof_groups:
            if self._group_holders.get(g) == lease_id:
                self._group_holders[g] = None
        rec.lease.state = LeaseState.EXPIRED
        self._lease_epoch += 1
        return rec.lease.model_copy(deep=True)

    def _sweep_expired_locked(self, now_ns: int, groups: Iterable[DoFGroup] | None = None) -> list[DoFLease]:
        expired: list[DoFLease] = []
        candidate_ids: list[str]
        if groups is None:
            candidate_ids = list(self._records.keys())
        else:
            seen: set[str] = set()
            candidate_ids = []
            for g in groups:
                lid = self._group_holders.get(g)
                if lid is not None and lid not in seen:
                    seen.add(lid)
                    candidate_ids.append(lid)

        for lid in candidate_ids:
            rec = self._records.get(lid)
            if rec is not None and rec.lease.is_expired(now_ns):
                done = self._expire_record_locked(lid)
                if done is not None:
                    expired.append(done)
        return expired

    def _record_receipt_locked(self, receipt: PreemptionReceipt) -> None:
        self._receipts.append(receipt)
        if len(self._receipts) > self._max_receipt_history:
            del self._receipts[: len(self._receipts) - self._max_receipt_history]

    @staticmethod
    def dispatch_callbacks(callbacks: list[tuple[PreemptCallback, PreemptionReceipt]]) -> None:
        """Invoke collected preemption callbacks strictly outside all kernel locks."""
        for cb, receipt in callbacks:
            try:
                cb(receipt)
            except Exception:
                # Callback errors must never corrupt kernel lease invariants.
                pass

    _dispatch_callbacks = dispatch_callbacks

    def advance_control_generation(self, new_control_generation: int) -> int:
        """Monotonically advance the manager's fencing ``control_generation``."""
        if isinstance(new_control_generation, bool) or not isinstance(new_control_generation, int):
            raise ValueError("new_control_generation must be an integer")
        with self._table_lock:
            if new_control_generation < self._control_generation:
                raise ValueError(
                    f"new_control_generation ({new_control_generation}) cannot precede "
                    f"current control_generation ({self._control_generation})"
                )
            self._control_generation = new_control_generation
            return self._control_generation

    def acquire(
        self,
        req: LeaseRequest,
        *,
        on_preempt: PreemptCallback | None = None,
        allow_preempt: bool | None = None,
        now_mono_ns: int | None = None,
        deferred_callbacks: list[tuple[PreemptCallback, PreemptionReceipt]] | None = None,
    ) -> LeaseGrant:
        """Atomically acquire all requested DoF groups in canonical rank order.

        If any requested group cannot be acquired or preempted, zero state is mutated
        and ``LeaseConflictError`` (or ``AlwaysOnGroupProtectedError``) is raised.
        """
        ordered_groups = canonical_dof_order(req.dof_groups)
        for group in ordered_groups:
            if group not in self._allowed_groups:
                raise LeaseConflictError(
                    f"DoFGroup {group.value!r} is not supported by active embodiment partition",
                    conflicting_groups=(group,),
                )

        # Determine effective preemption policy:
        # - SAFETY_ESTOP always preempts strictly lower priorities.
        # - Explicit preempt_conflict_policy on LeaseRequest is honored.
        # - When preempt_conflict_policy was left implicit, default to priority-based
        #   preempt_lower (equal-or-higher active holders block and roll back atomically).
        if req.priority == LeasePriority.SAFETY_ESTOP:
            effective_policy: Literal["fail_fast", "preempt_lower", "preempt_equal_or_lower"] = "preempt_lower"
        elif allow_preempt is False:
            effective_policy = "fail_fast"
        elif allow_preempt is True:
            effective_policy = (
                req.preempt_conflict_policy
                if req.preempt_conflict_policy != "fail_fast"
                else "preempt_lower"
            )
        elif "preempt_conflict_policy" in req.model_fields_set:
            effective_policy = req.preempt_conflict_policy
        else:
            effective_policy = "preempt_lower"

        now_ns = self._now_ns(now_mono_ns)
        callbacks_to_fire: list[tuple[PreemptCallback, PreemptionReceipt]] = []

        with self._table_lock:
            if self._held and req.priority < LeasePriority.SAFETY_ESTOP:
                raise LeaseConflictError(
                    f"Kernel lease manager is held ({self._hold_reason or 'safety_hold'}); release required",
                    conflicting_groups=ordered_groups,
                )
            if req.priority < LeasePriority.SAFETY_ESTOP and req.control_generation < self._control_generation:
                raise LeaseConflictError(
                    f"Stale control_generation: request has {req.control_generation}, "
                    f"manager is at {self._control_generation}",
                    conflicting_groups=ordered_groups,
                )

            # Determine all groups touched, including sibling groups of any active holders
            # that may be atomically evicted if preemption succeeds.
            touched: set[DoFGroup] = set(ordered_groups)
            for g in ordered_groups:
                holder_id = self._group_holders.get(g)
                if holder_id is not None and holder_id in self._records:
                    touched.update(self._records[holder_id].lease.dof_groups)

            with ExitStack() as stack:
                self._acquire_group_locks_canonical(stack, touched)
                self._sweep_expired_locked(now_ns, touched)

                # Phase 1: Dry-run validation across ALL requested groups (zero mutation!).
                evict_map: dict[str, set[DoFGroup]] = {}
                for group in ordered_groups:
                    if group in self._always_on_groups and req.priority < LeasePriority.SYSTEM_BALANCE:
                        raise AlwaysOnGroupProtectedError(
                            f"always_on group {group.value!r} requires priority >= SYSTEM_BALANCE "
                            f"(got {req.priority.name})",
                            conflicting_groups=(group,),
                        )

                    holder_id = self._group_holders.get(group)
                    if holder_id is None:
                        continue
                    holder_rec = self._records[holder_id]
                    holder_lease = holder_rec.lease

                    if (
                        group in self._always_on_groups
                        or any(vg in self._always_on_groups for vg in holder_lease.dof_groups)
                    ) and req.priority < LeasePriority.SAFETY_ESTOP:
                        raise AlwaysOnGroupProtectedError(
                            f"always_on group {group.value!r} held by {holder_lease.owner_id!r} "
                            f"cannot be preempted by non-safety priority {req.priority.name}",
                            conflicting_groups=(group,),
                            holder_lease_ids=(holder_id,),
                        )

                    if effective_policy == "fail_fast":
                        raise LeaseConflictError(
                            f"Group {group.value!r} already leased by {holder_lease.owner_id!r} "
                            f"(priority={holder_lease.priority.name}, policy=fail_fast)",
                            conflicting_groups=(group,),
                            holder_lease_ids=(holder_id,),
                        )

                    if req.priority < LeasePriority.SAFETY_ESTOP and not holder_rec.preemptable:
                        raise LeaseConflictError(
                            f"Group {group.value!r} held by unpreemptable lease {holder_id!r}",
                            conflicting_groups=(group,),
                            holder_lease_ids=(holder_id,),
                        )

                    if effective_policy == "preempt_lower" and req.priority <= holder_lease.priority:
                        raise LeaseConflictError(
                            f"Group {group.value!r} held by equal-or-higher priority lease "
                            f"{holder_id!r} ({holder_lease.priority.name} >= {req.priority.name})",
                            conflicting_groups=(group,),
                            holder_lease_ids=(holder_id,),
                        )

                    if effective_policy == "preempt_equal_or_lower" and req.priority < holder_lease.priority:
                        raise LeaseConflictError(
                            f"Group {group.value!r} held by higher priority lease "
                            f"{holder_id!r} ({holder_lease.priority.name} > {req.priority.name})",
                            conflicting_groups=(group,),
                            holder_lease_ids=(holder_id,),
                        )

                    evict_map.setdefault(holder_id, set()).add(group)

                # Phase 2: All checks passed — atomically evict conflicting leases and grant new lease.
                new_lease_id = f"lease-{uuid.uuid4().hex[:16]}"
                for victim_id, conflict_set in evict_map.items():
                    victim_rec = self._records.pop(victim_id)
                    victim_lease = victim_rec.lease
                    for vg in victim_lease.dof_groups:
                        if self._group_holders.get(vg) == victim_id:
                            self._group_holders[vg] = None
                    victim_lease.revoke(reason=f"preempted_by:{req.owner_id}", now_mono_ns=now_ns)
                    receipt = PreemptionReceipt(
                        evicted_lease_id=victim_id,
                        evicted_owner_id=victim_lease.owner_id,
                        evicted_priority=victim_lease.priority,
                        evicted_groups=victim_lease.dof_groups,
                        conflict_groups=canonical_dof_order(conflict_set),
                        preempted_by_lease_id=new_lease_id,
                        preempted_by_owner_id=req.owner_id,
                        preempted_by_priority=req.priority,
                        reason=f"preempted_by:{req.owner_id}",
                        timestamp_mono_ns=now_ns,
                    )
                    self._record_receipt_locked(receipt)
                    if victim_rec.on_preempt is not None:
                        callbacks_to_fire.append((victim_rec.on_preempt, receipt))

                self._lease_epoch += 1
                self._control_generation = max(self._control_generation, req.control_generation)
                grant = DoFLease(
                    lease_id=new_lease_id,
                    owner_id=req.owner_id,
                    dof_groups=ordered_groups,
                    control_generation=req.control_generation,
                    lease_epoch=self._lease_epoch,
                    priority=req.priority,
                    ttl_ms=req.ttl_ms,
                    granted_mono_ns=now_ns,
                    state=LeaseState.ACTIVE,
                )
                self._records[new_lease_id] = _ActiveRecord(
                    lease=grant,
                    preemptable=req.preemptable,
                    on_preempt=on_preempt,
                )
                for group in ordered_groups:
                    self._group_holders[group] = new_lease_id
                grant_copy = grant.model_copy(deep=True)

        if deferred_callbacks is not None:
            deferred_callbacks.extend(callbacks_to_fire)
        else:
            self.dispatch_callbacks(callbacks_to_fire)
        return grant_copy

    def renew(
        self,
        lease_id: str,
        ttl_ms: float,
        *,
        control_generation: int | None = None,
        lease_epoch: int | None = None,
        now_mono_ns: int | None = None,
    ) -> LeaseGrant:
        """Extend the monotonic TTL deadline of an active lease."""
        now_ns = self._now_ns(now_mono_ns)
        with self._table_lock:
            rec = self._records.get(lease_id)
            if rec is None:
                raise KeyError(f"Unknown or inactive lease_id: {lease_id!r}")
            with ExitStack() as stack:
                self._acquire_group_locks_canonical(stack, rec.lease.dof_groups)
                rec = self._records.get(lease_id)
                if rec is None:
                    raise KeyError(f"Unknown or inactive lease_id: {lease_id!r}")
                if rec.lease.is_expired(now_ns):
                    self._expire_record_locked(lease_id)
                    raise ValueError(f"Lease {lease_id!r} has expired and cannot be renewed")
                if control_generation is not None and rec.lease.control_generation != control_generation:
                    raise ValueError(
                        f"Stale control_generation for lease {lease_id!r}: "
                        f"expected {rec.lease.control_generation}, got {control_generation}"
                    )
                if lease_epoch is not None and rec.lease.lease_epoch != lease_epoch:
                    raise ValueError(
                        f"Stale lease_epoch for lease {lease_id!r}: "
                        f"expected {rec.lease.lease_epoch}, got {lease_epoch}"
                    )
                rec.lease.renew(ttl_ms=ttl_ms, now_mono_ns=now_ns)
                return rec.lease.model_copy(deep=True)

    def release(
        self,
        lease_id: str,
        *,
        lease_epoch: int | None = None,
        reason: str = "completed",
        now_mono_ns: int | None = None,
    ) -> bool:
        """Atomically release all DoF groups owned by ``lease_id``."""
        now_ns = self._now_ns(now_mono_ns)
        with self._table_lock:
            rec = self._records.get(lease_id)
            if rec is None:
                return False
            if lease_epoch is not None and rec.lease.lease_epoch != lease_epoch:
                return False
            with ExitStack() as stack:
                self._acquire_group_locks_canonical(stack, rec.lease.dof_groups)
                rec = self._records.pop(lease_id, None)
                if rec is None:
                    return False
                for g in rec.lease.dof_groups:
                    if self._group_holders.get(g) == lease_id:
                        self._group_holders[g] = None
                rec.lease.revoke(reason=reason, now_mono_ns=now_ns)
                self._lease_epoch += 1
                return True

    def revoke(
        self,
        lease_id: str,
        *,
        reason: str = "revoked",
        revoked_by: str = "kernel",
        now_mono_ns: int | None = None,
        deferred_callbacks: list[tuple[PreemptCallback, PreemptionReceipt]] | None = None,
    ) -> bool:
        """Forcibly revoke an active lease, recording a receipt and invoking its callback."""
        now_ns = self._now_ns(now_mono_ns)
        callbacks_to_fire: list[tuple[PreemptCallback, PreemptionReceipt]] = []
        with self._table_lock:
            rec = self._records.get(lease_id)
            if rec is None:
                return False
            with ExitStack() as stack:
                self._acquire_group_locks_canonical(stack, rec.lease.dof_groups)
                rec = self._records.pop(lease_id, None)
                if rec is None:
                    return False
                for g in rec.lease.dof_groups:
                    if self._group_holders.get(g) == lease_id:
                        self._group_holders[g] = None
                rec.lease.revoke(reason=reason, now_mono_ns=now_ns)
                self._lease_epoch += 1
                receipt = PreemptionReceipt(
                    evicted_lease_id=lease_id,
                    evicted_owner_id=rec.lease.owner_id,
                    evicted_priority=rec.lease.priority,
                    evicted_groups=rec.lease.dof_groups,
                    conflict_groups=rec.lease.dof_groups,
                    preempted_by_lease_id="kernel:revoke",
                    preempted_by_owner_id=revoked_by,
                    preempted_by_priority=LeasePriority.SAFETY_ESTOP,
                    reason=reason,
                    timestamp_mono_ns=now_ns,
                )
                self._record_receipt_locked(receipt)
                if rec.on_preempt is not None:
                    callbacks_to_fire.append((rec.on_preempt, receipt))

        if deferred_callbacks is not None:
            deferred_callbacks.extend(callbacks_to_fire)
        else:
            self.dispatch_callbacks(callbacks_to_fire)
        return True

    def preempt_groups(
        self,
        groups: Iterable[DoFGroup | str],
        *,
        min_priority: LeasePriority = LeasePriority.USER_TRACKER,
        mode: Literal["early_stop", "retarget"] = "early_stop",
        reason: str = "preempt",
        now_mono_ns: int | None = None,
        deferred_callbacks: list[tuple[PreemptCallback, PreemptionReceipt]] | None = None,
    ) -> dict[str, Any]:
        """Preempt all active leases touching ``groups`` with priority strictly below ``min_priority``."""
        target_groups = canonical_dof_order(groups)
        now_ns = self._now_ns(now_mono_ns)
        callbacks_to_fire: list[tuple[PreemptCallback, PreemptionReceipt]] = []
        evicted_ids: list[str] = []
        blocked_groups: list[str] = []

        with self._table_lock:
            touched: set[DoFGroup] = set(target_groups)
            for g in target_groups:
                lid = self._group_holders.get(g)
                if lid is not None and lid in self._records:
                    touched.update(self._records[lid].lease.dof_groups)
            with ExitStack() as stack:
                self._acquire_group_locks_canonical(stack, touched)
                self._sweep_expired_locked(now_ns, touched)

                victims: dict[str, set[DoFGroup]] = {}
                for g in target_groups:
                    lid = self._group_holders.get(g)
                    if lid is None:
                        continue
                    rec = self._records[lid]
                    if (
                        g in self._always_on_groups
                        or any(vg in self._always_on_groups for vg in rec.lease.dof_groups)
                    ) and min_priority < LeasePriority.SAFETY_ESTOP:
                        blocked_groups.append(g.value)
                        continue
                    if min_priority < LeasePriority.SAFETY_ESTOP and (
                        not rec.preemptable or rec.lease.priority >= min_priority
                    ):
                        blocked_groups.append(g.value)
                        continue
                    victims.setdefault(lid, set()).add(g)

                for lid, cgroups in victims.items():
                    rec = self._records.pop(lid)
                    for vg in rec.lease.dof_groups:
                        if self._group_holders.get(vg) == lid:
                            self._group_holders[vg] = None
                    rec.lease.revoke(reason=f"{mode}:{reason}", now_mono_ns=now_ns)
                    self._lease_epoch += 1
                    evicted_ids.append(lid)
                    receipt = PreemptionReceipt(
                        evicted_lease_id=lid,
                        evicted_owner_id=rec.lease.owner_id,
                        evicted_priority=rec.lease.priority,
                        evicted_groups=rec.lease.dof_groups,
                        conflict_groups=canonical_dof_order(cgroups),
                        preempted_by_lease_id=f"kernel:preempt:{mode}",
                        preempted_by_owner_id="kernel",
                        preempted_by_priority=min_priority,
                        reason=f"{mode}:{reason}",
                        timestamp_mono_ns=now_ns,
                    )
                    self._record_receipt_locked(receipt)
                    if rec.on_preempt is not None:
                        callbacks_to_fire.append((rec.on_preempt, receipt))

        if deferred_callbacks is not None:
            deferred_callbacks.extend(callbacks_to_fire)
        else:
            self.dispatch_callbacks(callbacks_to_fire)
        return {
            "ok": len(blocked_groups) == 0,
            "mode": mode,
            "evicted_lease_ids": evicted_ids,
            "blocked_groups": blocked_groups,
            "lease_epoch": self.lease_epoch,
        }

    def revoke_all(
        self,
        *,
        new_control_generation: int | None = None,
        reason: str = "revoke_all",
        hold: bool = False,
        preserve_always_on: bool = False,
        now_mono_ns: int | None = None,
        deferred_callbacks: list[tuple[PreemptCallback, PreemptionReceipt]] | None = None,
    ) -> dict[str, Any]:
        """Atomically revoke all active leases (optionally preserving ``always_on`` balance leases)."""
        now_ns = self._now_ns(now_mono_ns)
        callbacks_to_fire: list[tuple[PreemptCallback, PreemptionReceipt]] = []
        revoked_ids: list[str] = []

        with self._table_lock:
            with ExitStack() as stack:
                self._acquire_group_locks_canonical(stack, DOF_LOCK_ORDER)
                if new_control_generation is not None:
                    if isinstance(new_control_generation, bool) or new_control_generation < self._control_generation:
                        raise ValueError("new_control_generation must be monotonic non-decreasing")
                    self._control_generation = new_control_generation
                if hold:
                    self._held = True
                    self._hold_reason = reason

                for lid in list(self._records.keys()):
                    rec = self._records[lid]
                    if (
                        preserve_always_on
                        and not hold
                        and rec.lease.priority >= LeasePriority.SYSTEM_BALANCE
                        and all(g in self._always_on_groups for g in rec.lease.dof_groups)
                    ):
                        continue
                    self._records.pop(lid)
                    for g in rec.lease.dof_groups:
                        if self._group_holders.get(g) == lid:
                            self._group_holders[g] = None
                    rec.lease.revoke(reason=reason, now_mono_ns=now_ns)
                    revoked_ids.append(lid)
                    receipt = PreemptionReceipt(
                        evicted_lease_id=lid,
                        evicted_owner_id=rec.lease.owner_id,
                        evicted_priority=rec.lease.priority,
                        evicted_groups=rec.lease.dof_groups,
                        conflict_groups=rec.lease.dof_groups,
                        preempted_by_lease_id="kernel:revoke_all",
                        preempted_by_owner_id="kernel",
                        preempted_by_priority=LeasePriority.SAFETY_ESTOP,
                        reason=reason,
                        timestamp_mono_ns=now_ns,
                    )
                    self._record_receipt_locked(receipt)
                    if rec.on_preempt is not None:
                        callbacks_to_fire.append((rec.on_preempt, receipt))

                self._lease_epoch += 1
                epoch = self._lease_epoch

        if deferred_callbacks is not None:
            deferred_callbacks.extend(callbacks_to_fire)
        else:
            self.dispatch_callbacks(callbacks_to_fire)
        return {
            "ok": True,
            "held": hold or self._held,
            "revoked_lease_ids": revoked_ids,
            "lease_epoch": epoch,
        }

    def release_hold(self) -> dict[str, Any]:
        """Clear a latched safety hold without granting any new leases."""
        with self._table_lock:
            self._held = False
            self._hold_reason = ""
            self._lease_epoch += 1
            return {"ok": True, "held": False, "lease_epoch": self._lease_epoch}

    def sweep_expired(self, now_mono_ns: int | None = None) -> list[DoFLease]:
        """Sweep and evict all active leases whose monotonic TTL deadline has passed."""
        now_ns = self._now_ns(now_mono_ns)
        with self._table_lock:
            with ExitStack() as stack:
                self._acquire_group_locks_canonical(stack, DOF_LOCK_ORDER)
                return self._sweep_expired_locked(now_ns)

    def validate_write(
        self,
        lease_id: str,
        control_generation: int,
        lease_epoch: int,
        group: DoFGroup | str,
        now_mono_ns: int | None = None,
    ) -> bool:
        """Fast-path check that ``lease_id`` still actively owns ``group`` at the current epoch."""
        target = group if isinstance(group, DoFGroup) else DoFGroup(group)
        now_ns = self._now_ns(now_mono_ns)
        with self._table_lock:
            if self._held:
                return False
            holder_id = self._group_holders.get(target)
            if holder_id != lease_id:
                return False
            rec = self._records.get(lease_id)
            if rec is None:
                return False
            if rec.lease.control_generation != control_generation:
                return False
            if rec.lease.lease_epoch != lease_epoch:
                return False
            return rec.lease.is_active(now_ns)

    def snapshot_active_leases(self, now_mono_ns: int | None = None) -> dict[DoFGroup, DoFLease]:
        """Return a consistent snapshot mapping each actively leased DoFGroup to its lease copy."""
        now_ns = self._now_ns(now_mono_ns)
        with self._table_lock:
            with ExitStack() as stack:
                self._acquire_group_locks_canonical(stack, DOF_LOCK_ORDER)
                self._sweep_expired_locked(now_ns)
                out: dict[DoFGroup, DoFLease] = {}
                for group in DOF_LOCK_ORDER:
                    lid = self._group_holders.get(group)
                    if lid is not None and lid in self._records:
                        out[group] = self._records[lid].lease.model_copy(deep=True)
                return out

    def preemption_receipts(self) -> tuple[PreemptionReceipt, ...]:
        """Return immutable history of preemption and revocation receipts."""
        with self._table_lock:
            return tuple(self._receipts)

    def verify_invariants(self) -> Mapping[str, Any]:
        """Assert internal lease-table consistency (zero dangling holders or leaked records)."""
        with self._table_lock:
            with ExitStack() as stack:
                self._acquire_group_locks_canonical(stack, DOF_LOCK_ORDER)
                for group, lid in self._group_holders.items():
                    if lid is None:
                        continue
                    if lid not in self._records:
                        raise AssertionError(f"Dangling holder {lid!r} on group {group.value!r}")
                    if group not in self._records[lid].lease.dof_groups:
                        raise AssertionError(
                            f"Group {group.value!r} points to lease {lid!r} which does not cover it"
                        )
                for lid, rec in self._records.items():
                    for g in rec.lease.dof_groups:
                        if self._group_holders.get(g) != lid:
                            raise AssertionError(
                                f"Lease {lid!r} claims group {g.value!r} owned by {self._group_holders.get(g)!r}"
                            )
                return {
                    "ok": True,
                    "active_leases": len(self._records),
                    "leased_groups": sum(1 for v in self._group_holders.values() if v is not None),
                    "lease_epoch": self._lease_epoch,
                }
