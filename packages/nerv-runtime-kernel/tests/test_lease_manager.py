"""Failure-first unit, preemption, rollback, and 32-thread deadlock stress tests for DoFLeaseManager."""
from __future__ import annotations

import random
import threading

import pytest

from nerv_runtime_sdk.dof import (
    DOF_LOCK_ORDER,
    DoFGroup,
    DoFGroupEntry,
    DoFPartitionSpec,
    LeasePriority,
    LeaseRequest,
    LeaseState,
)

from nerv_runtime_kernel.lease_manager import (
    PRIORITY_BACKGROUND,
    PRIORITY_HIGH,
    PRIORITY_KERNEL_ALWAYS_ON,
    PRIORITY_NORMAL,
    PRIORITY_SAFETY_ESTOP,
    AlwaysOnGroupProtectedError,
    DoFLeaseManager,
    LeaseConflictError,
    PreemptionReceipt,
    build_full_kernel_lock_graph,
    resolve_lease_priority,
)


def _humanoid_partition() -> DoFPartitionSpec:
    return DoFPartitionSpec(
        embodiment_id="humanoid-unitree-g1-wbc",
        kinematic_class="bipedal_wbc",
        always_on_groups=[DoFGroup.LEGS_WBC],
        groups={
            DoFGroup.LEGS_WBC: DoFGroupEntry(
                joints=["left_hip", "right_hip"], control_modes=["joint_pos"], always_on=True
            ),
            DoFGroup.BASE: DoFGroupEntry(joints=["virtual_base_vx"], control_modes=["base_twist_2d"]),
            DoFGroup.TORSO: DoFGroupEntry(joints=["waist_yaw"], control_modes=["joint_pos"]),
            DoFGroup.LEFT_ARM: DoFGroupEntry(joints=["left_shoulder"], control_modes=["joint_pos"]),
            DoFGroup.LEFT_GRIPPER: DoFGroupEntry(joints=["left_grip"], control_modes=["gripper_norm"]),
            DoFGroup.RIGHT_ARM: DoFGroupEntry(joints=["right_shoulder"], control_modes=["joint_pos"]),
            DoFGroup.RIGHT_GRIPPER: DoFGroupEntry(joints=["right_grip"], control_modes=["gripper_norm"]),
            DoFGroup.HEAD: DoFGroupEntry(joints=["head_pan"], control_modes=["joint_pos"]),
            DoFGroup.AUX: DoFGroupEntry(joints=["aux_led"], control_modes=["zero_hold"]),
        },
    )


def test_lock_graph_acyclicity_and_priority_aliases():
    mgr = DoFLeaseManager(partition_spec=_humanoid_partition())
    topo = mgr.verify_lock_graph()
    full_graph = build_full_kernel_lock_graph()
    assert set(topo) == set(full_graph)
    assert topo.index("L0_lifecycle_lock") < topo.index("L1_lease_table_lock")
    assert topo.index("L1_lease_table_lock") < topo.index("L1_dof_group_0_legs_wbc")
    assert topo.index("L1_dof_group_0_legs_wbc") < topo.index("L1_dof_group_8_aux")
    assert topo.index("L1_dof_group_8_aux") < topo.index("L2_arbiter_blend_lock")
    assert topo.index("L2_arbiter_blend_lock") < topo.index("L3_safety_shield_lock")

    assert (
        PRIORITY_SAFETY_ESTOP
        > PRIORITY_KERNEL_ALWAYS_ON
        > PRIORITY_HIGH
        > PRIORITY_NORMAL
        > PRIORITY_BACKGROUND
    )
    assert resolve_lease_priority("safety_estop") == LeasePriority.SAFETY_ESTOP
    assert resolve_lease_priority("kernel_always_on") == LeasePriority.SYSTEM_BALANCE
    assert resolve_lease_priority("high") == LeasePriority.USER_TRACKER
    assert resolve_lease_priority("normal") == LeasePriority.USER_SKILL
    assert resolve_lease_priority("background") == LeasePriority.IDLE_BACKGROUND
    with pytest.raises(ValueError):
        resolve_lease_priority("unknown_priority")
    with pytest.raises(ValueError):
        resolve_lease_priority(True)


def test_atomic_rollback_on_partial_conflict_leaves_zero_leaks():
    now = 1_000_000_000
    mgr = DoFLeaseManager(clock_ns=lambda: now)
    callbacks: list[PreemptionReceipt] = []

    low_lease = mgr.acquire(
        LeaseRequest(
            owner_id="skill:drive",
            dof_groups=[DoFGroup.BASE],
            control_generation=1,
            priority=PRIORITY_NORMAL,
            ttl_ms=500.0,
        ),
        on_preempt=callbacks.append,
    )
    high_lease = mgr.acquire(
        LeaseRequest(
            owner_id="tracker:left",
            dof_groups=[DoFGroup.LEFT_ARM],
            control_generation=1,
            priority=PRIORITY_HIGH,
            ttl_ms=500.0,
        ),
        on_preempt=callbacks.append,
    )
    epoch_before = mgr.lease_epoch

    # Requesting [RIGHT_ARM, LEFT_ARM, BASE] at HIGH priority can preempt BASE,
    # would acquire free RIGHT_ARM, but conflicts with equal-priority HIGH on LEFT_ARM!
    # MUST roll back ALL groups: BASE untouched, RIGHT_ARM still free, 0 callbacks, epoch unchanged.
    with pytest.raises(LeaseConflictError) as exc_info:
        mgr.acquire(
            LeaseRequest(
                owner_id="skill:bimanual_reach",
                dof_groups=[DoFGroup.RIGHT_ARM, DoFGroup.LEFT_ARM, DoFGroup.BASE],
                control_generation=1,
                priority=PRIORITY_HIGH,
                ttl_ms=500.0,
            )
        )
    assert DoFGroup.LEFT_ARM in exc_info.value.conflicting_groups
    assert mgr.lease_epoch == epoch_before
    assert callbacks == []
    snap = mgr.snapshot_active_leases()
    assert set(snap.keys()) == {DoFGroup.BASE, DoFGroup.LEFT_ARM}
    assert snap[DoFGroup.BASE].lease_id == low_lease.lease_id
    assert snap[DoFGroup.LEFT_ARM].lease_id == high_lease.lease_id
    assert DoFGroup.RIGHT_ARM not in snap
    assert mgr.verify_invariants()["ok"] is True


def test_priority_preemption_atomic_victim_eviction_and_reentrant_callback():
    now = 2_000_000_000
    mgr = DoFLeaseManager(clock_ns=lambda: now)
    received: list[PreemptionReceipt] = []
    reentrant_snap_keys: list[set[DoFGroup]] = []

    def _reentrant_on_preempt(receipt: PreemptionReceipt) -> None:
        received.append(receipt)
        # Re-entering manager inside callback must NEVER deadlock!
        snap = mgr.snapshot_active_leases()
        reentrant_snap_keys.append(set(snap.keys()))
        mgr.verify_invariants()

    bimanual = mgr.acquire(
        LeaseRequest(
            owner_id="skill:carry_tray",
            dof_groups=[DoFGroup.RIGHT_ARM, DoFGroup.LEFT_ARM],
            control_generation=1,
            priority=PRIORITY_NORMAL,
            ttl_ms=1_000.0,
        ),
        on_preempt=_reentrant_on_preempt,
    )
    assert bimanual.dof_groups == (DoFGroup.LEFT_ARM, DoFGroup.RIGHT_ARM)

    # Explicit fail_fast blocks preemption even from higher priority.
    with pytest.raises(LeaseConflictError):
        mgr.acquire(
            LeaseRequest(
                owner_id="tracker:strict",
                dof_groups=[DoFGroup.LEFT_ARM],
                control_generation=1,
                priority=PRIORITY_HIGH,
                ttl_ms=500.0,
                preempt_conflict_policy="fail_fast",
            )
        )
    assert len(received) == 0

    # Priority preemption (HIGH > NORMAL) evicts BOTH LEFT_ARM and RIGHT_ARM of victim atomically!
    tracker = mgr.acquire(
        LeaseRequest(
            owner_id="tracker:ibvs_left",
            dof_groups=[DoFGroup.LEFT_ARM],
            control_generation=1,
            priority=PRIORITY_HIGH,
            ttl_ms=500.0,
        )
    )
    assert len(received) == 1
    receipt = received[0]
    assert receipt.evicted_lease_id == bimanual.lease_id
    assert receipt.evicted_groups == (DoFGroup.LEFT_ARM, DoFGroup.RIGHT_ARM)
    assert receipt.conflict_groups == (DoFGroup.LEFT_ARM,)
    assert receipt.preempted_by_lease_id == tracker.lease_id
    assert reentrant_snap_keys == [{DoFGroup.LEFT_ARM}]

    # Victim's sibling RIGHT_ARM was atomically released (no orphaned half-lease!).
    snap = mgr.snapshot_active_leases()
    assert set(snap.keys()) == {DoFGroup.LEFT_ARM}
    assert mgr.validate_write(bimanual.lease_id, 1, bimanual.lease_epoch, DoFGroup.RIGHT_ARM) is False
    assert mgr.validate_write(tracker.lease_id, 1, tracker.lease_epoch, DoFGroup.LEFT_ARM) is True
    assert len(mgr.preemption_receipts()) == 1


def test_always_on_groups_protected_from_non_safety_and_preemptable_by_safety_estop():
    now = 5_000_000_000
    mgr = DoFLeaseManager(partition_spec=_humanoid_partition(), clock_ns=lambda: now)
    evicted: list[PreemptionReceipt] = []

    # Even while unheld, non-kernel/non-safety priority cannot acquire always_on legs_wbc.
    with pytest.raises(AlwaysOnGroupProtectedError):
        mgr.acquire(
            LeaseRequest(
                owner_id="skill:bad_legs",
                dof_groups=[DoFGroup.LEGS_WBC, DoFGroup.HEAD],
                control_generation=1,
                priority=PRIORITY_HIGH,
                ttl_ms=500.0,
            )
        )
    assert mgr.snapshot_active_leases() == {}

    # KERNEL_ALWAYS_ON (SYSTEM_BALANCE) acquires legs_wbc + torso.
    wbc = mgr.acquire(
        LeaseRequest(
            owner_id="kernel:balance",
            dof_groups=[DoFGroup.LEGS_WBC, DoFGroup.TORSO],
            control_generation=1,
            priority=PRIORITY_KERNEL_ALWAYS_ON,
            ttl_ms=10_000.0,
            preemptable=False,
        ),
        on_preempt=evicted.append,
    )

    # Non-safety priorities (including HUMAN_TELEOP & direct/sibling requests) CANNOT preempt always_on.
    for prio in (PRIORITY_BACKGROUND, PRIORITY_NORMAL, PRIORITY_HIGH, LeasePriority.HUMAN_TELEOP):
        with pytest.raises(AlwaysOnGroupProtectedError):
            mgr.acquire(
                LeaseRequest(
                    owner_id=f"attacker:{prio.name}",
                    dof_groups=[DoFGroup.LEGS_WBC],
                    control_generation=1,
                    priority=prio,
                    ttl_ms=500.0,
                    preempt_conflict_policy="preempt_equal_or_lower",
                )
            )
    # Indirect preemption via sibling TORSO is also blocked for non-safety callers.
    with pytest.raises(AlwaysOnGroupProtectedError):
        mgr.acquire(
            LeaseRequest(
                owner_id="attacker:sibling",
                dof_groups=[DoFGroup.TORSO],
                control_generation=1,
                priority=PRIORITY_KERNEL_ALWAYS_ON,
                ttl_ms=500.0,
                preempt_conflict_policy="preempt_equal_or_lower",
            )
        )
    preempt_res = mgr.preempt_groups([DoFGroup.LEGS_WBC], min_priority=LeasePriority.HUMAN_TELEOP)
    assert preempt_res["ok"] is False and "legs_wbc" in preempt_res["blocked_groups"]
    assert len(evicted) == 0

    # SAFETY_ESTOP CAN preempt always_on cleanly with receipt & callback.
    estop = mgr.acquire(
        LeaseRequest(
            owner_id="safety:estop",
            dof_groups=[DoFGroup.LEGS_WBC],
            control_generation=2,
            priority=PRIORITY_SAFETY_ESTOP,
            ttl_ms=1_000.0,
        )
    )
    assert len(evicted) == 1
    assert evicted[0].evicted_lease_id == wbc.lease_id
    assert evicted[0].preempted_by_lease_id == estop.lease_id
    assert mgr.verify_invariants()["ok"] is True


def test_monotonic_ttl_expiry_renewal_and_fencing():
    clock = {"now": 10_000_000_000}
    mgr = DoFLeaseManager(clock_ns=lambda: clock["now"])

    grant = mgr.acquire(
        LeaseRequest(
            owner_id="skill:head_scan",
            dof_groups=[DoFGroup.HEAD],
            control_generation=4,
            priority=PRIORITY_NORMAL,
            ttl_ms=200.0,
        )
    )
    assert grant.deadline_mono_ns == 10_200_000_000

    # Valid at exact deadline; renew extends deadline.
    clock["now"] = 10_200_000_000
    assert mgr.validate_write(grant.lease_id, 4, grant.lease_epoch, DoFGroup.HEAD) is True
    renewed = mgr.renew(grant.lease_id, ttl_ms=300.0, control_generation=4, lease_epoch=grant.lease_epoch)
    assert renewed.deadline_mono_ns == 10_500_000_000

    # Stale generation/epoch rejected on renew.
    with pytest.raises(ValueError, match="Stale control_generation"):
        mgr.renew(grant.lease_id, ttl_ms=100.0, control_generation=3)
    with pytest.raises(ValueError, match="Stale lease_epoch"):
        mgr.renew(grant.lease_id, ttl_ms=100.0, lease_epoch=grant.lease_epoch - 1)

    # Advance past deadline -> write invalid, renew rejected, sweep returns expired lease.
    clock["now"] = 10_500_000_001
    assert mgr.validate_write(grant.lease_id, 4, grant.lease_epoch, DoFGroup.HEAD) is False
    expired = mgr.sweep_expired()
    assert len(expired) == 1 and expired[0].lease_id == grant.lease_id and expired[0].state == LeaseState.EXPIRED
    assert mgr.snapshot_active_leases() == {}


def test_stale_control_generation_rejected_on_acquire():
    now = 20_000_000_000
    mgr = DoFLeaseManager(clock_ns=lambda: now)
    mgr.advance_control_generation(3)

    # Stale control_generation (< 3) must fail closed for all non-safety callers.
    for stale_gen in (0, 1, 2):
        with pytest.raises(LeaseConflictError, match="Stale control_generation"):
            mgr.acquire(
                LeaseRequest(
                    owner_id=f"stale-{stale_gen}",
                    dof_groups=[DoFGroup.LEFT_ARM],
                    control_generation=stale_gen,
                    priority=PRIORITY_HIGH,
                    ttl_ms=500.0,
                )
            )
    assert mgr.snapshot_active_leases() == {}

    # Current generation succeeds; revoke_all advances to 5 and blocks gen=3/4.
    ok_grant = mgr.acquire(
        LeaseRequest(
            owner_id="fresh-3",
            dof_groups=[DoFGroup.LEFT_ARM],
            control_generation=3,
            priority=PRIORITY_NORMAL,
            ttl_ms=500.0,
        )
    )
    assert ok_grant.control_generation == 3
    mgr.revoke_all(new_control_generation=5, reason="disarm")
    with pytest.raises(LeaseConflictError, match="Stale control_generation"):
        mgr.acquire(
            LeaseRequest(
                owner_id="stale-4",
                dof_groups=[DoFGroup.LEFT_ARM],
                control_generation=4,
                priority=PRIORITY_HIGH,
                ttl_ms=500.0,
            )
        )
    # SAFETY_ESTOP is never blocked by generation mismatch in an emergency.
    estop = mgr.acquire(
        LeaseRequest(
            owner_id="safety:estop",
            dof_groups=[DoFGroup.LEFT_ARM],
            control_generation=0,
            priority=PRIORITY_SAFETY_ESTOP,
            ttl_ms=500.0,
        )
    )
    assert estop.priority == PRIORITY_SAFETY_ESTOP


def test_32_thread_concurrent_deadlock_and_invariant_stress():
    """32 threads hammer overlapping multi-group acquires in shuffled orders for 4,800+ ops."""
    mgr = DoFLeaseManager(partition_spec=_humanoid_partition())
    # Bind always_on legs_wbc as persistent KERNEL_ALWAYS_ON lease.
    wbc = mgr.acquire(
        LeaseRequest(
            owner_id="kernel:balance_wbc",
            dof_groups=[DoFGroup.LEGS_WBC],
            control_generation=1,
            priority=PRIORITY_KERNEL_ALWAYS_ON,
            ttl_ms=30_000.0,
            preemptable=False,
        )
    )

    user_groups = [g for g in DOF_LOCK_ORDER if g != DoFGroup.LEGS_WBC]
    num_threads = 32
    ops_per_thread = 150
    barrier = threading.Barrier(num_threads)
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    preempt_counter = {"count": 0}
    counter_lock = threading.Lock()

    def _worker(tid: int) -> None:
        rng = random.Random(10_000 + tid)
        owned: list[tuple[str, int, tuple[DoFGroup, ...]]] = []

        def _on_preempt(_receipt: PreemptionReceipt) -> None:
            with counter_lock:
                preempt_counter["count"] += 1
            # Exercise safe re-entrant read inside preemption callback.
            _ = mgr.lease_epoch

        try:
            barrier.wait(timeout=5.0)
            for step in range(ops_per_thread):
                action = rng.random()
                if action < 0.55:
                    k = rng.randint(1, 4)
                    chosen = rng.sample(user_groups, k)
                    # Deliberately reverse/shuffle order to try provoking ABBA deadlocks!
                    rng.shuffle(chosen)
                    prio = rng.choice([PRIORITY_BACKGROUND, PRIORITY_NORMAL, PRIORITY_HIGH])
                    ttl_ms = rng.choice([5.0, 20.0, 100.0, 500.0])
                    policy = rng.choice(["preempt_lower", "fail_fast", "preempt_equal_or_lower"])
                    try:
                        grant = mgr.acquire(
                            LeaseRequest(
                                owner_id=f"worker-{tid}-{step}",
                                dof_groups=chosen,
                                control_generation=1,
                                priority=prio,
                                ttl_ms=ttl_ms,
                                preempt_conflict_policy=policy,
                            ),
                            on_preempt=_on_preempt,
                        )
                        owned.append((grant.lease_id, grant.lease_epoch, grant.dof_groups))
                    except LeaseConflictError:
                        pass
                elif action < 0.72 and owned:
                    lid, epoch, groups = owned[-1]
                    try:
                        mgr.renew(lid, ttl_ms=100.0, lease_epoch=epoch)
                    except (KeyError, ValueError):
                        pass
                    _ = mgr.validate_write(lid, 1, epoch, groups[0])
                elif action < 0.88 and owned:
                    lid, epoch, _ = owned.pop(rng.randrange(len(owned)))
                    mgr.release(lid, lease_epoch=epoch)
                elif action < 0.94:
                    # Periodically attempt stealing protected always_on legs_wbc (must fail cleanly!).
                    try:
                        mgr.acquire(
                            LeaseRequest(
                                owner_id=f"attacker-{tid}",
                                dof_groups=[DoFGroup.LEGS_WBC, rng.choice(user_groups)],
                                control_generation=1,
                                priority=PRIORITY_HIGH,
                                ttl_ms=100.0,
                            )
                        )
                        raise AssertionError("Non-safety thread acquired protected legs_wbc!")
                    except AlwaysOnGroupProtectedError:
                        pass
                else:
                    mgr.sweep_expired()
                    _ = mgr.snapshot_active_leases()

            # Cleanly release any remaining leases owned by this worker.
            for lid, epoch, _ in owned:
                mgr.release(lid, lease_epoch=epoch)
        except BaseException as exc:
            with errors_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        assert not t.is_alive(), "Deadlock detected: worker thread failed to finish within 15s!"

    assert errors == [], f"Stress worker raised errors: {errors!r}"
    # Verify always_on legs_wbc stayed intact and ZERO user leases leaked!
    snap = mgr.snapshot_active_leases()
    assert set(snap.keys()) == {DoFGroup.LEGS_WBC}
    assert snap[DoFGroup.LEGS_WBC].lease_id == wbc.lease_id
    inv = mgr.verify_invariants()
    assert inv["ok"] is True and inv["active_leases"] == 1 and inv["leased_groups"] == 1
    assert preempt_counter["count"] > 0
