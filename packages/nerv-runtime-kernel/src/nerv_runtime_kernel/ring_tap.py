"""Bounded zero-blocking SPSC telemetry ring tap enforcing /sensor/* vs /gt/* isolation."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import threading
import time
from typing import Any, Literal

from nerv_runtime_sdk.dof import (
    META_TOPICS,
    SENSOR_TOPICS,
    UINT64_MAX,
    GroundTruthLeakageError,
    assert_no_gt_leakage,
)

OverflowPolicy = Literal["drop_newest", "overwrite_oldest"]


def _is_power_of_two(value: int) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 2 and (value & (value - 1)) == 0


class RingTapSlot:
    """Preallocated mutable ring slot avoiding steady-state heap allocation on push."""

    __slots__ = ("seq", "timestamp_ns", "topic", "payload", "control_generation")

    def __init__(self) -> None:
        self.seq: int = 0
        self.timestamp_ns: int = 0
        self.topic: str = ""
        self.payload: Any = None
        self.control_generation: int = 0


@dataclass(frozen=True, slots=True)
class RingTapFrame:
    """Immutable telemetry record returned to the sidecar consumer on pop."""

    seq: int
    timestamp_ns: int
    topic: str
    payload: Any
    control_generation: int = 0


@dataclass(frozen=True, slots=True)
class KernelRingTapStats:
    """Point-in-time telemetry ring diagnostics."""

    capacity: int
    depth: int
    published_count: int
    consumed_count: int
    dropped_count: int
    overwritten_count: int
    last_seq: int
    overflow_policy: OverflowPolicy
    registered_topics: tuple[str, ...]


class KernelRingTap:
    """Bounded Single-Producer Single-Consumer (SPSC) Ring-0 telemetry tap.

    Design invariants:
    - Power-of-two preallocated fixed ring (`capacity >= 2`) with zero heap allocation
      on steady-state `try_push()` calls.
    - Default `overflow_policy="drop_newest"` is strictly lock-free SPSC (producer
      only writes `_write_idx`; consumer only writes `_read_idx`). Never blocks the
      50-500 Hz kernel loop when the consumer stalls.
    - Optional `overflow_policy="overwrite_oldest"` retains the newest tail frames
      with atomic consumer coordination and accurate overwrite/drop accounting.
    - Strict zero ground-truth leakage: every topic is verified against
      `nerv_runtime_sdk.dof.assert_no_gt_leakage` before admission; clean topics are
      cached in a fast set for sub-microsecond hot-path checks while `/gt/*` topics
      always fail closed with `GroundTruthLeakageError`.
    """

    def __init__(
        self,
        capacity: int = 1024,
        *,
        overflow_policy: OverflowPolicy = "drop_newest",
        pre_register_topics: Iterable[str] = (),
    ) -> None:
        if not _is_power_of_two(capacity):
            raise ValueError(f"KernelRingTap capacity must be a power of two >= 2, got {capacity!r}")
        if overflow_policy not in ("drop_newest", "overwrite_oldest"):
            raise ValueError(f"Unsupported overflow_policy: {overflow_policy!r}")

        self._capacity: int = capacity
        self._mask: int = capacity - 1
        self._overflow_policy: OverflowPolicy = overflow_policy
        self._slots: tuple[RingTapSlot, ...] = tuple(RingTapSlot() for _ in range(capacity))

        # SPSC monotonic indices:
        # In drop_newest mode, producer owns _write_idx and consumer owns _read_idx (lock-free).
        # In overwrite_oldest mode, _overwrite_lock guards head advance so readers never see torn slots.
        self._write_idx: int = 0
        self._read_idx: int = 0
        self._seq: int = 0
        self._published_count: int = 0
        self._consumed_count: int = 0
        self._dropped_count: int = 0
        self._overwritten_count: int = 0
        self._overwrite_lock: threading.Lock | None = (
            threading.Lock() if overflow_policy == "overwrite_oldest" else None
        )

        # Immutable validated topic set replaced atomically on slow-path topic admission.
        self._topic_lock = threading.Lock()
        self._validated_topics: frozenset[str] = frozenset()
        self.register_topics((*SENSOR_TOPICS, *META_TOPICS, *pre_register_topics))

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def overflow_policy(self) -> OverflowPolicy:
        return self._overflow_policy

    def register_topics(self, topics: Iterable[str]) -> None:
        """Validate and pre-register allowed non-GT topics into the hot-path cache."""
        topic_list = list(topics)
        assert_no_gt_leakage(topic_list)
        cleaned: list[str] = []
        for topic in topic_list:
            if not topic.strip():
                raise ValueError("Telemetry topic must be a non-empty string")
            cleaned.append(topic)
        with self._topic_lock:
            self._validated_topics = self._validated_topics | frozenset(cleaned)

    def _check_topic_fast(self, topic: str) -> None:
        if topic in self._validated_topics:
            return
        if not isinstance(topic, str) or not topic.strip():
            raise ValueError("Telemetry topic must be a non-empty string")
        assert_no_gt_leakage((topic,))
        with self._topic_lock:
            self._validated_topics = self._validated_topics | frozenset((topic,))

    def try_push(
        self,
        topic: str,
        payload: Any,
        *,
        timestamp_ns: int | None = None,
        control_generation: int = 0,
    ) -> bool:
        """Push one sensor/control frame without blocking or allocating on the hot path.

        Returns ``True`` if enqueued, or ``False`` when dropped under ``drop_newest``.
        Raises ``GroundTruthLeakageError`` immediately if ``topic`` belongs to ``/gt/*``.
        """
        if topic not in self._validated_topics:
            self._check_topic_fast(topic)

        if timestamp_ns is None:
            ts = time.monotonic_ns()
        else:
            if type(timestamp_ns) is not int or timestamp_ns < 0 or timestamp_ns > UINT64_MAX:
                raise ValueError(f"timestamp_ns must be a uint64 integer, got {timestamp_ns!r}")
            ts = timestamp_ns
        seq = self._seq + 1
        self._seq = seq

        if self._overwrite_lock is None:
            # Strictly lock-free SPSC drop_newest hot path (zero heap allocation).
            w = self._write_idx
            if (w - self._read_idx) >= self._capacity:
                self._dropped_count += 1
                return False
            slot = self._slots[w & self._mask]
            slot.seq = seq
            slot.timestamp_ns = ts
            slot.topic = topic
            slot.payload = payload
            slot.control_generation = control_generation
            self._write_idx = w + 1
            self._published_count += 1
            return True

        # overwrite_oldest mode: advance read head atomically when full.
        with self._overwrite_lock:
            w = self._write_idx
            if (w - self._read_idx) >= self._capacity:
                self._read_idx += 1
                self._dropped_count += 1
                self._overwritten_count += 1
            slot = self._slots[w & self._mask]
            slot.seq = seq
            slot.timestamp_ns = ts
            slot.topic = topic
            slot.payload = payload
            slot.control_generation = control_generation
            self._write_idx = w + 1
            self._published_count += 1
            return True

    def try_pop(self) -> RingTapFrame | None:
        """Pop the oldest queued telemetry frame, or return ``None`` if empty."""
        if self._overwrite_lock is None:
            r = self._read_idx
            if r >= self._write_idx:
                return None
            slot = self._slots[r & self._mask]
            frame = RingTapFrame(
                seq=slot.seq,
                timestamp_ns=slot.timestamp_ns,
                topic=slot.topic,
                payload=slot.payload,
                control_generation=slot.control_generation,
            )
            slot.payload = None
            self._read_idx = r + 1
            self._consumed_count += 1
            return frame

        with self._overwrite_lock:
            r = self._read_idx
            if r >= self._write_idx:
                return None
            slot = self._slots[r & self._mask]
            frame = RingTapFrame(
                seq=slot.seq,
                timestamp_ns=slot.timestamp_ns,
                topic=slot.topic,
                payload=slot.payload,
                control_generation=slot.control_generation,
            )
            slot.payload = None
            self._read_idx = r + 1
            self._consumed_count += 1
            return frame

    def try_pop_into(self, out_slot: RingTapSlot) -> bool:
        """Zero-allocation consumer pop into a caller-owned ``RingTapSlot``."""
        if self._overwrite_lock is None:
            r = self._read_idx
            if r >= self._write_idx:
                return False
            slot = self._slots[r & self._mask]
            out_slot.seq = slot.seq
            out_slot.timestamp_ns = slot.timestamp_ns
            out_slot.topic = slot.topic
            out_slot.payload = slot.payload
            out_slot.control_generation = slot.control_generation
            slot.payload = None
            self._read_idx = r + 1
            self._consumed_count += 1
            return True

        with self._overwrite_lock:
            r = self._read_idx
            if r >= self._write_idx:
                return False
            slot = self._slots[r & self._mask]
            out_slot.seq = slot.seq
            out_slot.timestamp_ns = slot.timestamp_ns
            out_slot.topic = slot.topic
            out_slot.payload = slot.payload
            out_slot.control_generation = slot.control_generation
            slot.payload = None
            self._read_idx = r + 1
            self._consumed_count += 1
            return True

    def drain(self, max_items: int | None = None) -> list[RingTapFrame]:
        """Drain up to ``max_items`` (or all currently queued) frames in FIFO order."""
        frames: list[RingTapFrame] = []
        limit = self._capacity if max_items is None else max(0, max_items)
        while len(frames) < limit:
            frame = self.try_pop()
            if frame is None:
                break
            frames.append(frame)
        return frames

    def stats(self) -> KernelRingTapStats:
        """Return a consistent snapshot of ring depth, sequence counters, and drop/overwrite totals."""
        topics_snap = self._validated_topics
        if self._overwrite_lock is None:
            depth = max(0, self._write_idx - self._read_idx)
            pub = self._published_count
            cons = self._consumed_count
            dropped = self._dropped_count
            overwritten = self._overwritten_count
            last_seq = self._seq
        else:
            with self._overwrite_lock:
                depth = max(0, self._write_idx - self._read_idx)
                pub = self._published_count
                cons = self._consumed_count
                dropped = self._dropped_count
                overwritten = self._overwritten_count
                last_seq = self._seq
        return KernelRingTapStats(
            capacity=self._capacity,
            depth=depth,
            published_count=pub,
            consumed_count=cons,
            dropped_count=dropped,
            overwritten_count=overwritten,
            last_seq=last_seq,
            overflow_policy=self._overflow_policy,
            registered_topics=tuple(sorted(topics_snap)),
        )


def benchmark_ring_tap_push(
    *,
    iterations: int = 10_000,
    capacity: int = 1024,
    topic: str = "/sensor/joint_states",
) -> dict[str, float]:
    """Measure steady-state CPU push latency percentiles (microseconds) for ``KernelRingTap``."""
    if iterations < 100:
        raise ValueError("iterations must be >= 100")
    tap = KernelRingTap(capacity=capacity, overflow_policy="drop_newest")
    payload = (0.1, -0.2, 0.3, 0.4)
    out = RingTapSlot()
    # Warm up cache & Python bytecode specialization.
    for i in range(512):
        tap.try_push(topic, payload, timestamp_ns=i)
        tap.try_pop_into(out)

    samples_ns: list[int] = [0] * iterations
    perf = time.perf_counter_ns
    for i in range(iterations):
        t0 = perf()
        tap.try_push(topic, payload, timestamp_ns=i)
        t1 = perf()
        samples_ns[i] = t1 - t0
        tap.try_pop_into(out)

    samples_ns.sort()
    p50 = samples_ns[int(0.50 * (iterations - 1))] / 1000.0
    p95 = samples_ns[int(0.95 * (iterations - 1))] / 1000.0
    p99 = samples_ns[int(0.99 * (iterations - 1))] / 1000.0
    pmax = samples_ns[-1] / 1000.0
    mean = (sum(samples_ns) / iterations) / 1000.0
    return {
        "iterations": float(iterations),
        "p50_us": round(p50, 4),
        "p95_us": round(p95, 4),
        "p99_us": round(p99, 4),
        "max_us": round(pmax, 4),
        "mean_us": round(mean, 4),
    }


__all__ = [
    "GroundTruthLeakageError",
    "KernelRingTap",
    "KernelRingTapStats",
    "OverflowPolicy",
    "RingTapFrame",
    "RingTapSlot",
    "benchmark_ring_tap_push",
]
