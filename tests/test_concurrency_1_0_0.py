"""Deterministic concurrency, deadlock-freedom, control-arbitration, and loop tests for NERV 1.0.0 GA."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import threading
import time
from types import SimpleNamespace

import pytest

from nerv_runtime_sdk.control import DispatchAuthority, ManagedExecutions


def test_managed_executions_on_stop_runs_outside_state_lock():
    """P0-2: slow hardware/ROS on_stop() I/O must not block status(), supervise(), or dispatch revoke."""
    dispatch = DispatchAuthority()
    dispatch.enable(True)
    execs = ManagedExecutions(dispatch, supervision_timeout_s=5.0, cancel_timeout_s=3.0, poll_s=0.05)

    entered_on_stop = threading.Event()
    release_on_stop = threading.Event()
    stop_calls = []

    def slow_hardware_hold():
        stop_calls.append(time.monotonic())
        entered_on_stop.set()
        release_on_stop.wait(timeout=3.0)

    execs.on_stop = slow_hardware_hold

    started = threading.Event()
    token_box: dict[str, int] = {}

    def op(token, stop_ev):
        token_box["token"] = token
        started.set()
        stop_ev.wait(timeout=3.0)
        return {"ok": True}

    state = execs.start("hold-test", op)
    assert started.wait(timeout=1.0)

    cancel_done = threading.Event()
    cancel_err: list[Exception] = []

    def do_cancel():
        try:
            execs.cancel(state["execution_id"], reason="estop")
        except Exception as exc:
            cancel_err.append(exc)
        finally:
            cancel_done.set()

    canceller = threading.Thread(target=do_cancel, daemon=True)
    canceller.start()
    assert entered_on_stop.wait(timeout=1.0), "on_stop was not invoked"

    # While on_stop() is blocked in simulated serial/ROS I/O:
    # 1. Dispatch authority is ALREADY revoked (zero further actuator writes allowed).
    with pytest.raises(InterruptedError):
        dispatch.write(token_box["token"], lambda: "should-never-run")

    # 2. status() and supervise() return immediately without waiting for on_stop() I/O.
    t0 = time.monotonic()
    snap = execs.status()
    execs.supervise()
    assert time.monotonic() - t0 < 0.3, "status()/supervise() stalled behind on_stop() I/O"
    assert snap["stop_reason"] == "estop"

    # 3. Starting a replacement execution blocks on _finalizer_lock until on_stop() finishes
    #    (never overlapping in-flight stop I/O). Once cancel() joins the worker, start() succeeds.
    start_entered = threading.Event()
    start_exited = threading.Event()
    start_outcome: dict[str, object] = {}

    def try_start_during_stop():
        start_entered.set()
        dispatch.enable(True)
        try:
            start_outcome["res"] = execs.start("overlap-op", lambda _t, _s: {"ok": True})
        except Exception as exc:
            start_outcome["err"] = exc
        finally:
            start_exited.set()

    starter = threading.Thread(target=try_start_during_stop, daemon=True)
    starter.start()
    assert start_entered.wait(timeout=0.5)
    assert not start_exited.wait(timeout=0.15), "start() bypassed _finalizer_lock while on_stop() was active"

    release_on_stop.set()
    assert cancel_done.wait(timeout=2.0)
    assert not cancel_err
    assert start_exited.wait(timeout=2.0)
    if "err" in start_outcome:
        # If starter beat worker teardown right after _finalizer_lock released, it safely refused overlap.
        assert isinstance(start_outcome["err"], RuntimeError)
        dispatch.enable(True)
        next_state = execs.start("next-op", lambda _t, _s: {"ok": True})
        assert next_state["name"] == "next-op"
    assert len(stop_calls) >= 1


def test_ros2_runtime_supervise_vs_cancel_no_abba_deadlock():
    """P0-1: concurrent Ros2Runtime.supervise() and ManagedExecutions.cancel() must never ABBA deadlock."""
    from nerv_runtime_ros2.runtime import Ros2Runtime
    from nerv_runtime_ros2.transport import CameraFrame, OdomSample

    class _FakeTransport:
        def __init__(self):
            self.zero_cmds = 0

        def start(self, on_odom=None):
            return {"ok": True}

        def is_connected(self):
            return True

        def stop(self):
            pass

        def publish_cmd_vel(self, vx, vy, wz, vz=0.0):
            if vx == 0 and vy == 0 and wz == 0 and vz == 0:
                self.zero_cmds += 1

        def latest_camera(self, name):
            import numpy as np
            return CameraFrame(
                rgb=np.zeros((8, 8, 3), dtype=np.uint8),
                stamp_s=1.0,
                wall_mono=time.monotonic(),
            )

        def latest_odom(self):
            return OdomSample(stamp_s=1.0, wall_mono=time.monotonic())

        def latest_scan(self):
            return None

        def latest_range_down(self):
            return None

        def latest_imu(self):
            return None

        def latest_joints(self):
            return None

        def nav2_available(self):
            return False

    profile = SimpleNamespace(id="test-rover", family="mobile_base", configuration={"sensors": []})
    binding = SimpleNamespace(mode="sim", configuration={"hold_burst_count": 2, "hold_burst_interval_s": 0.0})
    transport = _FakeTransport()
    rt = Ros2Runtime(profile, binding, transport=transport)
    rt.dispatch.enable(True)

    # Run 25 high-contention collisions between supervise() and cancel() with synchronized starts.
    for idx in range(25):
        with rt._frames:
            rt._sequence += 1
            seq = rt._sequence
            rt._observations.append((seq, time.monotonic()))
        rt.dispatch.enable(True)
        started = threading.Event()

        def worker(_token, stop_ev):
            started.set()
            stop_ev.wait(timeout=1.0)
            return {"ok": True}

        state = rt.execution.start(f"move-{idx}", worker)
        assert started.wait(timeout=1.0)

        barrier = threading.Barrier(2)
        errors: list[Exception] = []

        def run_supervise():
            try:
                barrier.wait(timeout=1.0)
                rt.supervise(seq)
            except Exception as exc:
                errors.append(exc)

        def run_cancel():
            try:
                barrier.wait(timeout=1.0)
                rt.execution.cancel(state["execution_id"], reason="estop")
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=run_supervise, daemon=True)
        t2 = threading.Thread(target=run_cancel, daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert not t1.is_alive() and not t2.is_alive(), "ABBA deadlock detected between supervise() and cancel()"
        assert not errors, f"unexpected error under contention: {errors}"

    assert transport.zero_cmds >= 25


def test_agent_gateway_nonblocking_watchdog_isolates_slow_stop(tmp_path):
    """P0-3: a stalled stop on Robot A must not delay Robot B's expiry cancellation in non-blocking watchdog mode."""
    from nerv.platform.agent_gateway import AgentGateway

    slow_entered = threading.Event()
    slow_release = threading.Event()
    fast_cancelled = threading.Event()

    class _FakeTasks:
        def snapshot(self, sid):
            return {"task": {"task_id": f"t_{sid}", "status": "running", "scheme": {"template": "external_vlm"}}}

        def cancel(self, sid, reason="", expected_task_id=None):
            if sid == "s_slow":
                slow_entered.set()
                slow_release.wait(timeout=3.0)
                return {"ok": True}
            fast_cancelled.set()
            return {"ok": True}

    fake_hub = SimpleNamespace(tasks=_FakeTasks(), store=SimpleNamespace(memory=lambda _sid: SimpleNamespace(append=lambda *a: None)))
    fake_projects = SimpleNamespace(get=lambda pid: {"id": pid}, active_run=lambda pid: None)
    gw = AgentGateway(fake_hub, fake_projects, root=tmp_path / "agents")
    try:
        past = time.monotonic() - 10.0
        with gw._lock:
            gw._controls["p_slow"] = {"accepting": True, "owner_id": "agent_a", "control_generation": 1}
            gw._controls["p_fast"] = {"accepting": True, "owner_id": "agent_b", "control_generation": 1}
            gw._active_actions.update({"p_slow", "p_fast"})
            gw._leases["p_slow"] = {"deadline": past, "session_id": "s_slow", "task_id": "t_s_slow", "epoch": "e1", "owner_id": "agent_a"}
            gw._leases["p_fast"] = {"deadline": past, "session_id": "s_fast", "task_id": "t_s_fast", "epoch": "e2", "owner_id": "agent_b"}

        t0 = time.monotonic()
        gw.check_expired(block=False)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.3, f"non-blocking check_expired stalled for {elapsed:.2f}s"
        assert slow_entered.wait(timeout=1.0)
        assert fast_cancelled.wait(timeout=1.0), "Robot B stop was delayed by Robot A"
    finally:
        slow_release.set()
        gw.shutdown()


def test_world_stop_does_not_hold_worlds_lock_during_slow_cancel(tmp_path):
    """P0-3: WorldInstances.stop() must release worlds.lock before blocking tasks.cancel() / launcher.stop()."""
    from nerv.brain_core.worlds import WorldInstances
    from nerv.platform.projects import ProjectStore

    cancel_entered = threading.Event()
    cancel_release = threading.Event()

    class _FakeTasks:
        def cancel(self, sid, reason=""):
            cancel_entered.set()
            cancel_release.wait(timeout=3.0)
            return {"ok": True}

    class _FakeLauncher:
        def __init__(self):
            self.nodes = {}
            self.stopped = []

        def stop(self, key):
            self.stopped.append(key)

    class _FakeStore:
        def set_armed(self, sid, armed):
            pass

        def set_status(self, sid, status):
            pass

    pstore = ProjectStore(tmp_path / "projects")
    proj = pstore.create({"name": "P1", "mode": "sim", "robot": "r1", "world": "w1"})
    run = {"id": "run_1", "project_id": proj["id"], "session_id": "s1", "status": "running", "created_at": time.time()}
    pstore.save_run(proj["id"], run)

    hub = SimpleNamespace(
        tasks=_FakeTasks(),
        launcher=_FakeLauncher(),
        store=_FakeStore(),
        _bodies={},
        _worlds={},
    )
    projects = SimpleNamespace(
        hub=hub,
        store=pstore,
        active_run=lambda pid: run if pid == proj["id"] else None,
        resources=SimpleNamespace(get=lambda rid: {"robot_instance_id": rid, "status": "ready"}, save=lambda r: None),
        brain_core=None,
    )
    worlds = WorldInstances(projects)
    wid = "world_teststop1"
    worlds.save({
        "world_instance_id": wid,
        "world": "w1",
        "robot_profile": "r1",
        "backend": "shared_world",
        "status": "ready",
        "generation": 1,
        "topology_revision": 1,
        "roster": [{"robot_instance_id": "rob_1", "project_id": proj["id"], "run_id": "run_1"}],
    })

    stop_result: dict = {}

    def do_stop():
        stop_result["res"] = worlds.stop(wid)

    stopper = threading.Thread(target=do_stop, daemon=True)
    stopper.start()
    assert cancel_entered.wait(timeout=1.0), "WorldInstances.stop() did not call tasks.cancel()"

    # While stop() is blocked in tasks.cancel(), worlds.lock MUST be free for unrelated worlds/health checks.
    acquired = worlds.lock.acquire(timeout=0.5)
    try:
        assert acquired, "worlds.lock remained held during blocking tasks.cancel()!"
        assert worlds.get(wid)["status"] == "stopping"
    finally:
        if acquired:
            worlds.lock.release()

    cancel_release.set()
    stopper.join(timeout=2.0)
    assert not stopper.is_alive()
    assert stop_result["res"]["ok"] is True
    assert worlds.get(wid)["status"] == "stopped"


def test_project_launch_lock_serializes_concurrent_ai_and_ui_launches():
    """P0-4: per-project L0 launch lock serializes concurrent launches cleanly."""
    from nerv.platform.project_api import _project_lock

    lock_a = _project_lock("p_concurrent")
    lock_b = _project_lock("p_concurrent")
    lock_other = _project_lock("p_other")
    assert lock_a is lock_b
    assert lock_a is not lock_other

    inside = 0
    max_overlap = 0
    guard = threading.Lock()
    barrier = threading.Barrier(5)

    def launch_attempt():
        nonlocal inside, max_overlap
        barrier.wait(timeout=2.0)
        with _project_lock("p_concurrent"):
            with guard:
                inside += 1
                max_overlap = max(max_overlap, inside)
            time.sleep(0.03)
            with guard:
                inside -= 1

    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = [pool.submit(launch_attempt) for _ in range(5)]
        for f in futs:
            f.result(timeout=3.0)

    assert max_overlap == 1


def test_mcp_bridge_timeout_cancels_and_shutdown_stops_loop():
    """P1-1: mcp_bridge.run_alive cancels slow coroutines and shutdown() tears down the event loop cleanly."""
    from nerv.platform import mcp_bridge

    cancelled = threading.Event()

    async def slow_coro():
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    beat = mcp_bridge.Beat()
    with pytest.raises(mcp_bridge.HardCapTimeout):
        mcp_bridge.run_alive(slow_coro(), beat=beat, liveness_s=5.0, hard_cap_s=0.15)
    assert cancelled.wait(timeout=1.0), "timed-out coroutine was not cancelled"

    mcp_bridge.shutdown(timeout=2.0)
    assert mcp_bridge._loop is None
    assert mcp_bridge._loop_thread is None
