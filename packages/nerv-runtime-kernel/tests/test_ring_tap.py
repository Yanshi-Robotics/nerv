"""Failure-first unit, concurrency, overflow, GT-isolation, and latency tests for KernelRingTap."""
from __future__ import annotations

import threading
import time

import pytest

from nerv_runtime_sdk.dof import (
    MCAP_TOPIC_GT_CONTACTS,
    MCAP_TOPIC_GT_TASK_PREDICATES,
    MCAP_TOPIC_GT_WORLD_STATE,
    UINT64_MAX,
    GroundTruthLeakageError,
)

from nerv_runtime_kernel.ring_tap import (
    KernelRingTap,
    RingTapSlot,
    benchmark_ring_tap_push,
)


def test_ring_tap_capacity_validation_and_fifo_ordering():
    for bad_cap in (0, 1, 3, 6, 100, -8, True):
        with pytest.raises(ValueError, match="power of two"):
            KernelRingTap(capacity=bad_cap)

    tap = KernelRingTap(capacity=8)
    for i in range(5):
        assert tap.try_push("/sensor/joint_states", {"idx": i}, timestamp_ns=1000 + i, control_generation=2)

    out = RingTapSlot()
    assert tap.try_pop_into(out) is True
    assert out.seq == 1 and out.timestamp_ns == 1000 and out.payload == {"idx": 0} and out.control_generation == 2

    rest = tap.drain()
    assert [f.seq for f in rest] == [2, 3, 4, 5]
    assert [f.payload["idx"] for f in rest] == [1, 2, 3, 4]
    assert tap.try_pop() is None

    st = tap.stats()
    assert st.depth == 0 and st.published_count == 5 and st.consumed_count == 5 and st.dropped_count == 0


def test_ring_tap_drop_newest_and_overwrite_oldest_counters():
    # Policy A: drop_newest (strictly lock-free SPSC default).
    tap_drop = KernelRingTap(capacity=16, overflow_policy="drop_newest")
    results = [tap_drop.try_push("/sensor/imu", i, timestamp_ns=i) for i in range(128)]
    assert sum(results) == 16
    assert results[:16] == [True] * 16
    assert results[16:] == [False] * 112

    st_drop = tap_drop.stats()
    assert st_drop.depth == 16
    assert st_drop.published_count == 16
    assert st_drop.dropped_count == 112
    assert st_drop.overwritten_count == 0
    assert st_drop.last_seq == 128

    popped_drop = tap_drop.drain()
    assert [f.payload for f in popped_drop] == list(range(16))
    assert [f.seq for f in popped_drop] == list(range(1, 17))

    # Policy B: overwrite_oldest (flight-recorder tail retention).
    tap_over = KernelRingTap(capacity=16, overflow_policy="overwrite_oldest")
    for i in range(128):
        assert tap_over.try_push("/sensor/imu", i, timestamp_ns=i) is True

    st_over = tap_over.stats()
    assert st_over.depth == 16
    assert st_over.published_count == 128
    assert st_over.dropped_count == 112
    assert st_over.overwritten_count == 112
    assert st_over.last_seq == 128

    popped_over = tap_over.drain()
    assert [f.payload for f in popped_over] == list(range(112, 128))
    assert [f.seq for f in popped_over] == list(range(113, 129))


def test_ring_tap_strict_gt_topic_rejection_and_timestamp_bounds():
    tap = KernelRingTap(capacity=16)

    for leaked in (
        MCAP_TOPIC_GT_WORLD_STATE,
        MCAP_TOPIC_GT_CONTACTS,
        MCAP_TOPIC_GT_TASK_PREDICATES,
        "/GT/world_state",
        "/sim/gt/contacts",
        "gt/task_predicates",
    ):
        with pytest.raises(GroundTruthLeakageError):
            tap.try_push(leaked, {"secret": 1}, timestamp_ns=10)
        with pytest.raises(GroundTruthLeakageError):
            tap.register_topics([leaked])

    assert tap.stats().published_count == 0
    assert tap.stats().last_seq == 0

    for bad_ts in (-1, UINT64_MAX + 1, True, 1.5):
        with pytest.raises(ValueError, match="uint64"):
            tap.try_push("/sensor/imu", {}, timestamp_ns=bad_ts)


@pytest.mark.parametrize("policy", ["drop_newest", "overwrite_oldest"])
def test_ring_tap_concurrent_spsc_integrity_and_conservation(policy):
    total = 30_000
    tap = KernelRingTap(capacity=256, overflow_policy=policy)
    done = threading.Event()
    consumed: list[tuple[int, int]] = []
    errors: list[BaseException] = []

    def _producer() -> None:
        try:
            for i in range(total):
                tap.try_push("/sensor/joint_states", (i, i ^ 0x5A5A5A), timestamp_ns=i + 1)
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    def _consumer() -> None:
        try:
            while not done.is_set() or tap.stats().depth > 0:
                frame = tap.try_pop()
                if frame is None:
                    time.sleep(0.0001)
                    continue
                idx, tag = frame.payload
                if (idx ^ 0x5A5A5A) != tag or frame.timestamp_ns != idx + 1:
                    raise AssertionError(f"Corrupted SPSC frame detected: {frame}")
                consumed.append((frame.seq, idx))
        except BaseException as exc:
            errors.append(exc)

    t_prod = threading.Thread(target=_producer, daemon=True)
    t_cons = threading.Thread(target=_consumer, daemon=True)
    t_cons.start()
    t_prod.start()
    t_prod.join(timeout=10.0)
    t_cons.join(timeout=10.0)
    assert not t_prod.is_alive() and not t_cons.is_alive()
    assert errors == []

    # Strictly monotonic sequences with zero duplicates or inversions.
    seqs = [s for s, _ in consumed]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))
    st = tap.stats()
    assert st.depth == 0
    assert st.last_seq == total
    assert st.consumed_count + st.dropped_count == total


def test_ring_tap_push_latency_under_10_microseconds():
    metrics = benchmark_ring_tap_push(iterations=10_000, capacity=1024)
    assert metrics["iterations"] == 10_000.0
    assert metrics["p50_us"] < 5.0, f"SPSC p50 too slow: {metrics}"
    assert metrics["p99_us"] < 10.0, f"SPSC p99 exceeded 10 us budget: {metrics}"


def test_ring_tap_concurrent_stats_and_dynamic_topic_registration_race_free():
    tap = KernelRingTap(capacity=32, overflow_policy="overwrite_oldest")
    stop = threading.Event()
    errors: list[BaseException] = []
    snapshots: list[int] = []

    def _producer() -> None:
        try:
            for i in range(1_000):
                tap.try_push(f"/sensor/dynamic_{i}", i, timestamp_ns=i + 1)
        except BaseException as exc:
            errors.append(exc)
        finally:
            stop.set()

    def _observer() -> None:
        try:
            while not stop.is_set():
                st = tap.stats()
                assert 0 <= st.depth <= st.capacity
                assert st.published_count >= st.consumed_count
                assert st.dropped_count == st.overwritten_count
                snapshots.append(len(st.registered_topics))
        except BaseException as exc:
            errors.append(exc)

    t_obs = threading.Thread(target=_observer, daemon=True)
    t_prod = threading.Thread(target=_producer, daemon=True)
    t_obs.start()
    t_prod.start()
    t_prod.join(timeout=10.0)
    t_obs.join(timeout=10.0)
    assert not t_prod.is_alive() and not t_obs.is_alive()
    assert errors == []
    final = tap.stats()
    assert final.published_count == 1_000 and final.depth == 32 and final.overwritten_count == 968
    assert "/sensor/dynamic_999" in final.registered_topics
