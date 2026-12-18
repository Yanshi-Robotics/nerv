#!/usr/bin/env python3
"""Isolated end-to-end hot-path latency waterfall benchmark for NERV Host + Runtime.

Runs strictly out-of-tree under a temporary directory inside ``~/.nerv/dev/`` (never
touches stable ``~/.nerv`` or ``:8170``, never writes ``__pycache__`` or ``MUJOCO_LOG.TXT``
into the source checkout).
"""
from __future__ import annotations

import argparse
import contextlib
import functools
import json
import math
import os
from pathlib import Path
import shutil
import statistics
import sys
import threading
import time
import uuid

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
SDK_ROOT = REPO_ROOT / "packages" / "nerv-runtime-sdk" / "src"
for _p in (str(SRC_ROOT), str(SDK_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = min(len(ordered) - 1, lo + 1)
    frac = idx - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _summarize(values: list[float]) -> dict[str, float]:
    if not values:
        return {"mean": 0.0, "p50": 0.0, "p95": 0.0, "min": 0.0, "max": 0.0}
    return {
        "mean": round(statistics.fmean(values), 3),
        "p50": round(_percentile(values, 50.0), 3),
        "p95": round(_percentile(values, 95.0), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


def _resolve_g1_policy_dir() -> str | None:
    override = os.environ.get("NERV_G1_POLICY_DIR", "").strip()
    if override and os.path.isdir(override):
        return override
    from nerv.motion_policies import selected_binding

    for candidate in (
        os.environ.get("NERV_HOME", ""),
        os.path.join(os.path.expanduser("~"), ".nerv"),
    ):
        if not candidate:
            continue
        try:
            rec = selected_binding(candidate, "g1-29dof-turn", "humanoid", "unitree/g1/dof29")
            path = rec.get("path", "")
            if path and os.path.isdir(path):
                return path
        except (OSError, ValueError, KeyError):
            continue
    return None


class _StepTracker:
    """Thread-safe per-step timing and call counter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.phase: str = "idle"
        self.in_call_tool: bool = False
        self.data: dict[str, float | int] = {}
        self.reset("idle")

    def reset(self, phase: str) -> None:
        with self._lock:
            self.phase = phase
            self.in_call_tool = False
            self.data = {
                "mcp_session_count": 0,
                "mcp_session_ms": 0.0,
                "health_rpc_count": 0,
                "health_rpc_ms": 0.0,
                "capabilities_count": 0,
                "capabilities_ms": 0.0,
                "trust_check_count": 0,
                "trust_check_ms": 0.0,
                "perceive_rpc_ms": 0.0,
                "store_load_count": 0,
                "store_load_ms": 0.0,
                "append_perception_ms": 0.0,
                "events_parse_count": 0,
                "events_parse_ms": 0.0,
                "inflight_events_parses": 0,
                "is_current_count": 0,
                "fsync_count": 0,
                "fsync_ms": 0.0,
                "session_json_rewrite_count": 0,
                "session_json_rewrite_ms": 0.0,
                "acknowledge_receipt_ms": 0.0,
                "call_tool_exec_ms": 0.0,
            }

    def add(self, count_key: str | None, ms_key: str | None, dt_ms: float = 0.0) -> None:
        with self._lock:
            if count_key:
                self.data[count_key] = int(self.data.get(count_key, 0)) + 1
            if ms_key:
                self.data[ms_key] = float(self.data.get(ms_key, 0.0)) + dt_ms

    def snapshot(self) -> dict[str, float | int]:
        with self._lock:
            return {
                k: round(v, 3) if isinstance(v, float) else v
                for k, v in self.data.items()
            }


def _robot_profile_config(robot: str) -> dict:
    if robot == "arm-lerobot-so101":
        return {
            "world": "tabletop-workbench",
            "world_configuration": {"preset": "pick-place", "snack": "snack_rigid"},
            "execution": "external_vlm",
            "template": "external_vlm",
            "actions": ["move_joints", "nudge", "set_gripper"],
            "step_action": lambda i: (
                "nudge",
                {"joint": "shoulder_pan", "delta_deg": 2.0 if i % 2 == 0 else -2.0},
            ),
        }
    if robot == "mobile-lekiwi":
        return {
            "world": "city-sandbox",
            "world_configuration": {},
            "execution": "external_vlm",
            "template": "external_vlm",
            "actions": ["drive_velocity", "move_relative", "stop_base"],
            "step_action": lambda _i: (
                "drive_velocity",
                {"vx_m_s": 0.08, "vy_m_s": 0.0, "wz_rad_s": 0.0, "duration_s": 0.2},
            ),
        }
    if robot == "humanoid-unitree-g1":
        return {
            "world": "apt",
            "world_configuration": {},
            "execution": "external_skills",
            "template": "external_skills",
            "actions": ["turn_left", "turn_right", "move_forward"],
            "step_action": lambda _i: ("turn_left", {"degrees": 15.0}),
        }
    raise ValueError(f"Unsupported robot for benchmark: {robot}")


@contextlib.contextmanager
def _isolated_bench_env(bench_root: Path):
    bench_root.mkdir(parents=True, exist_ok=True)
    home_dir = bench_root / "home"
    sessions_dir = bench_root / "sessions"
    cache_dir = bench_root / "cache"
    logs_dir = bench_root / "logs"
    coord_dir = bench_root / "coordination"
    cwd_dir = bench_root / "cwd"
    for d in (home_dir, sessions_dir, cache_dir, logs_dir, coord_dir, cwd_dir):
        d.mkdir(parents=True, exist_ok=True)

    saved_env = {
        k: os.environ.get(k)
        for k in (
            "NERV_HOME",
            "NERV_STORAGE_HOME",
            "NERV_SESSION_ROOT",
            "NERV_TRUST_ALL",
            "PYTHONDONTWRITEBYTECODE",
        )
    }
    saved_cwd = os.getcwd()
    os.chdir(str(cwd_dir))
    os.environ.pop("NERV_STORAGE_HOME", None)
    os.environ["NERV_HOME"] = str(home_dir)
    os.environ["NERV_SESSION_ROOT"] = str(sessions_dir)
    os.environ["NERV_TRUST_ALL"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

    from nerv import paths
    from nerv.platform.session import log as session_log

    orig_attrs = {
        "NERV_HOME": paths.NERV_HOME,
        "DATA_ROOT": paths.DATA_ROOT,
        "CACHE_DIR": paths.CACHE_DIR,
        "LOGS_DIR": paths.LOGS_DIR,
        "SESSIONS_DIR": paths.SESSIONS_DIR,
        "TRUST_FILE": paths.TRUST_FILE,
        "node_coordination_dir": paths.node_coordination_dir,
        "log_dir": session_log._DIR,
    }
    paths.NERV_HOME = str(home_dir)
    paths.DATA_ROOT = str(bench_root)
    paths.CACHE_DIR = str(cache_dir)
    paths.LOGS_DIR = str(logs_dir)
    paths.SESSIONS_DIR = str(sessions_dir)
    paths.TRUST_FILE = str(home_dir / "trust.json")
    paths.node_coordination_dir = lambda: str(coord_dir)
    session_log._DIR = str(logs_dir / "sessions")

    try:
        yield home_dir, sessions_dir, cwd_dir
    finally:
        os.chdir(saved_cwd)
        paths.NERV_HOME = orig_attrs["NERV_HOME"]
        paths.DATA_ROOT = orig_attrs["DATA_ROOT"]
        paths.CACHE_DIR = orig_attrs["CACHE_DIR"]
        paths.LOGS_DIR = orig_attrs["LOGS_DIR"]
        paths.SESSIONS_DIR = orig_attrs["SESSIONS_DIR"]
        paths.TRUST_FILE = orig_attrs["TRUST_FILE"]
        paths.node_coordination_dir = orig_attrs["node_coordination_dir"]
        session_log._DIR = orig_attrs["log_dir"]
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _install_instrumentation(tracker: _StepTracker, hub, core, robot_client) -> list[callable]:
    from nerv.brain_core.execution import ExecutionTurn
    from nerv.brain_core.journal import SessionMemory
    from nerv.platform import client as platform_client
    from nerv.platform import mcp_bridge, trust

    restorers: list[callable] = []

    def _patch(obj, attr: str, wrapper_fn):
        orig = getattr(obj, attr)
        setattr(obj, attr, wrapper_fn(orig))
        restorers.append(lambda: setattr(obj, attr, orig))

    # 1. MCP session creation (patch both mcp_bridge and client's imported reference)
    def _wrap_with_session(orig):
        @functools.wraps(orig)
        async def _inner(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                return await orig(*args, **kwargs)
            finally:
                tracker.add("mcp_session_count", "mcp_session_ms", (time.perf_counter() - t0) * 1000.0)
        return _inner

    _patch(mcp_bridge, "with_session", _wrap_with_session)
    _patch(platform_client, "with_session", _wrap_with_session)

    # 2. RemoteBody health / capabilities / perceive / invoke
    if robot_client is not None:
        def _wrap_timed(count_key, ms_key):
            def _decorator(orig):
                @functools.wraps(orig)
                def _inner(*args, **kwargs):
                    t0 = time.perf_counter()
                    try:
                        return orig(*args, **kwargs)
                    finally:
                        tracker.add(count_key, ms_key, (time.perf_counter() - t0) * 1000.0)
                return _inner
            return _decorator

        _patch(robot_client, "health", _wrap_timed("health_rpc_count", "health_rpc_ms"))
        _patch(robot_client, "capabilities", _wrap_timed("capabilities_count", "capabilities_ms"))
        _patch(robot_client, "perceive", _wrap_timed(None, "perceive_rpc_ms"))

        def _wrap_invoke(orig):
            @functools.wraps(orig)
            def _inner(*args, **kwargs):
                tracker.in_call_tool = True
                t0 = time.perf_counter()
                try:
                    return orig(*args, **kwargs)
                finally:
                    tracker.in_call_tool = False
                    tracker.add(None, "call_tool_exec_ms", (time.perf_counter() - t0) * 1000.0)
            return _inner

        _patch(robot_client, "invoke", _wrap_invoke)

    # 3. TrustStore.check
    def _wrap_trust_check(orig):
        @functools.wraps(orig)
        def _inner(self, *args, **kwargs):
            t0 = time.perf_counter()
            try:
                return orig(self, *args, **kwargs)
            finally:
                tracker.add("trust_check_count", "trust_check_ms", (time.perf_counter() - t0) * 1000.0)
        return _inner

    _patch(trust.TrustStore, "check", _wrap_trust_check)

    # 4. SessionStore.load / save / append_perception
    def _wrap_store_load(orig):
        @functools.wraps(orig)
        def _inner(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                return orig(*args, **kwargs)
            finally:
                tracker.add("store_load_count", "store_load_ms", (time.perf_counter() - t0) * 1000.0)
        return _inner

    def _wrap_store_save(orig):
        @functools.wraps(orig)
        def _inner(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                return orig(*args, **kwargs)
            finally:
                tracker.add("session_json_rewrite_count", "session_json_rewrite_ms", (time.perf_counter() - t0) * 1000.0)
        return _inner

    def _wrap_append_perception(orig):
        @functools.wraps(orig)
        def _inner(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                return orig(*args, **kwargs)
            finally:
                tracker.add(None, "append_perception_ms", (time.perf_counter() - t0) * 1000.0)
        return _inner

    _patch(hub.store, "load", _wrap_store_load)
    _patch(hub.store, "save", _wrap_store_save)
    _patch(hub.store, "append_perception", _wrap_append_perception)

    # 5. SessionMemory.events
    def _wrap_events(orig):
        @functools.wraps(orig)
        def _inner(self, *args, **kwargs):
            t0 = time.perf_counter()
            try:
                return orig(self, *args, **kwargs)
            finally:
                dt = (time.perf_counter() - t0) * 1000.0
                tracker.add("events_parse_count", "events_parse_ms", dt)
                if tracker.in_call_tool:
                    tracker.add("inflight_events_parses", None, 0.0)
        return _inner

    _patch(SessionMemory, "events", _wrap_events)

    # 6. ExecutionTurn.is_current
    def _wrap_is_current(orig):
        @functools.wraps(orig)
        def _inner(self, *args, **kwargs):
            tracker.add("is_current_count", None, 0.0)
            return orig(self, *args, **kwargs)
        return _inner

    _patch(ExecutionTurn, "is_current", _wrap_is_current)

    # 7. os.fsync
    def _wrap_fsync(orig):
        @functools.wraps(orig)
        def _inner(fd):
            t0 = time.perf_counter()
            try:
                return orig(fd)
            finally:
                tracker.add("fsync_count", "fsync_ms", (time.perf_counter() - t0) * 1000.0)
        return _inner

    _patch(os, "fsync", _wrap_fsync)

    # 8. AgentGateway._acknowledge_receipt
    def _wrap_ack(orig):
        @functools.wraps(orig)
        def _inner(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                return orig(*args, **kwargs)
            finally:
                tracker.add(None, "acknowledge_receipt_ms", (time.perf_counter() - t0) * 1000.0)
        return _inner

    _patch(core, "_acknowledge_receipt", _wrap_ack)
    return restorers


def run_benchmark(robot: str, steps: int) -> dict:
    cfg = _robot_profile_config(robot)
    dev_root = Path(os.environ.get("NERV_DEV_ROOT", Path.home() / ".nerv" / "dev")).expanduser().resolve()
    bench_root = dev_root / "bench_tmp" / f"p0_{robot}_{steps}_{uuid.uuid4().hex[:8]}"

    g1_policy_src = _resolve_g1_policy_dir() if robot == "humanoid-unitree-g1" else None
    if robot == "humanoid-unitree-g1" and not g1_policy_src:
        raise RuntimeError("G1 benchmark requires a configured g1-29dof-turn policy (or NERV_G1_POLICY_DIR)")

    try:
        with _isolated_bench_env(bench_root) as (home_dir, sessions_dir, _cwd_dir):
            from fastapi import FastAPI
            from fastapi.testclient import TestClient

            from nerv.platform.control_schemes import SchemeStore
            from nerv.platform.hub import Nerv
            from nerv.platform.project_api import router as project_router
            from nerv.platform.project_api import services
            from nerv.platform.project_api import shutdown as shutdown_projects
            from nerv.platform.session import SessionStore

            if robot == "humanoid-unitree-g1" and g1_policy_src:
                from nerv.motion_policies import check, import_policy
                policy_rec = import_policy(home_dir, "g1-29dof-turn", g1_policy_src)
                check(home_dir, policy_rec["id"])

            hub = Nerv(store=SessionStore(str(sessions_dir)))
            hub.schemes = SchemeStore(home_dir / "schemes")
            projects, core = services(hub)

            app = FastAPI()
            app.include_router(project_router(lambda: hub))

            scheme = hub.schemes.save({
                "name": f"Bench {robot}",
                "robot": robot,
                "mode": "sim",
                "template": cfg["template"],
                "actions": cfg["actions"],
                "max_runtime_s": max(600.0, float(steps) * 3.0),
                "action_budget": min(1000, max(steps + 20, 20)),
            })
            project = projects.create({
                "name": f"Bench {robot} {steps}",
                "mode": "sim",
                "robot": robot,
                "world": cfg["world"],
                "world_configuration": cfg["world_configuration"],
                "execution": cfg["execution"],
                "scheme": scheme.id,
            })
            pid = project["id"]
            paired = core.create("bench-agent", [pid], ["observe", "control"])
            client_id = paired["connection"]["id"]
            token = paired["token"]

            restorers: list[callable] = []
            try:
                with TestClient(app) as client:
                    launch_resp = client.post(f"/api/projects/{pid}/launch")
                    if launch_resp.status_code != 200:
                        raise RuntimeError(f"Launch failed ({launch_resp.status_code}): {launch_resp.text}")
                    launched = launch_resp.json()
                    wid = launched["world_instance"]["world_instance_id"]
                    rid = launched["run"]["robot_instance_id"]
                    launch_run_id = launched["run"]["id"]

                    # Wait for cold-launched runtimes exposing stop_evidence (e.g. ROS 2 / G1)
                    # to confirm an initial quiet window before stopping the standby run.
                    standby_session = projects.require_session(pid)
                    standby_client = hub.body_client(standby_session.body)
                    if standby_client is not None:
                        settle_deadline = time.monotonic() + 10.0
                        while time.monotonic() < settle_deadline:
                            st = standby_client.status()
                            if isinstance(st, dict):
                                ev = st.get("stop_evidence")
                                if ev is None or (isinstance(ev, dict) and ev.get("stop_confirmed") is True):
                                    break
                            time.sleep(0.05)

                    # Transition cleanly from operator standby run to agent-controlled run.
                    projects.stop_run(pid, launch_run_id)
                    core.reserve(pid, client_id)
                    resource = core.resources.for_project(pid)
                    core.resources.save(dict(resource, allow_control=True))
                    run_info = core.invoke(token, "run_start", {"project_id": pid, "request_id": "bench_run_start"})
                    sid = run_info["run"]["session_id"]

                    obs0 = core.invoke(token, "observe", {"project_id": pid})
                    acq = core.invoke(
                        token,
                        "control_acquire",
                        {"project_id": pid, "receipt_id": obs0["receipt_id"]},
                    )
                    if not acq.get("ok"):
                        raise RuntimeError(f"control_acquire failed: {acq}")

                    obs1 = core.invoke(token, "observe", {"project_id": pid})
                    started = core.invoke(
                        token,
                        "task_start",
                        {
                            "project_id": pid,
                            "request_id": "bench_task_start",
                            "goal": f"Hotpath benchmark ({steps} steps)",
                            "receipt_id": obs1["receipt_id"],
                        },
                    )
                    if not started.get("ok"):
                        raise RuntimeError(f"task_start failed: {started}")
                    task = started["data"]
                    task_id = task["task_id"]
                    version = task["version"]

                    session = projects.require_session(pid)
                    robot_client = hub.body_client(session.body)
                    world_client = hub.world_client(wid, rid)
                    if robot_client is not None:
                        robot_client.approve()
                    os.environ["NERV_TRUST_ALL"] = "0"

                    # Sample raw JPEG vs MCP PNG size once before loop
                    raw_jpeg_bytes = 0
                    if world_client is not None:
                        try:
                            sensors = world_client.sensors()
                            cam = next((s for s in sensors if s.startswith("camera:")), None)
                            if cam:
                                raw_bytes, _mime = world_client.sensor(cam)
                                raw_jpeg_bytes = len(raw_bytes)
                        except Exception:
                            pass

                    tracker = _StepTracker()
                    restorers = _install_instrumentation(tracker, hub, core, robot_client)

                    observe_steps: list[dict] = []
                    action_steps: list[dict] = []
                    step_totals_ms: list[float] = []
                    png_sample_bytes = 0
                    mcp_image_bytes = 0
                    mcp_image_mime = ""

                    loop_t0 = time.perf_counter()
                    for i in range(steps):
                        # --- observe() ---
                        tracker.reset("observe")
                        t_obs0 = time.perf_counter()
                        obs = core.invoke(token, "observe", {"project_id": pid})
                        observe_ms = (time.perf_counter() - t_obs0) * 1000.0
                        obs_snap = tracker.snapshot()
                        img_list = obs.get("images") or []
                        b64_chars = sum(len(im.get("data") or "") for im in img_list)
                        if i == 0 and img_list:
                            import base64
                            mcp_image_bytes = len(base64.b64decode(img_list[0]["data"]))
                            mcp_image_mime = str(img_list[0].get("mimeType") or "")
                            png_sample_bytes = mcp_image_bytes if mcp_image_mime in ("", "image/png") else 0
                        obs_host_overhead_ms = max(
                            0.0,
                            observe_ms - float(obs_snap["perceive_rpc_ms"]) - float(obs_snap["health_rpc_ms"]),
                        )
                        observe_steps.append({
                            "step": i + 1,
                            "observe_ms": round(observe_ms, 3),
                            "host_overhead_ms": round(obs_host_overhead_ms, 3),
                            "perceive_rpc_ms": obs_snap["perceive_rpc_ms"],
                            "health_rpc_ms": obs_snap["health_rpc_ms"],
                            "mcp_session_count": obs_snap["mcp_session_count"],
                            "mcp_session_ms": obs_snap["mcp_session_ms"],
                            "store_load_count": obs_snap["store_load_count"],
                            "store_load_ms": obs_snap["store_load_ms"],
                            "append_perception_ms": obs_snap["append_perception_ms"],
                            "events_parse_count": obs_snap["events_parse_count"],
                            "events_parse_ms": obs_snap["events_parse_ms"],
                            "fsync_count": obs_snap["fsync_count"],
                            "fsync_ms": obs_snap["fsync_ms"],
                            "session_json_rewrite_count": obs_snap["session_json_rewrite_count"],
                            "session_json_rewrite_ms": obs_snap["session_json_rewrite_ms"],
                            "image_count": len(img_list),
                            "b64_chars": b64_chars,
                        })

                        # --- action() ---
                        act_name, act_args = cfg["step_action"](i)
                        tracker.reset("action")
                        t_act0 = time.perf_counter()
                        res = core.invoke(
                            token,
                            "action",
                            {
                                "project_id": pid,
                                "request_id": f"bench_step_{i}_{uuid.uuid4().hex[:6]}",
                                "task_id": task_id,
                                "version": version,
                                "action": act_name,
                                "arguments": act_args,
                                "receipt_id": obs["receipt_id"],
                            },
                        )
                        action_ms = (time.perf_counter() - t_act0) * 1000.0
                        if not res.get("ok"):
                            raise RuntimeError(f"Step {i + 1} action {act_name} failed: {res}")
                        act_snap = tracker.snapshot()
                        action_host_overhead_ms = max(
                            0.0,
                            action_ms - float(act_snap["call_tool_exec_ms"]),
                        )
                        action_steps.append({
                            "step": i + 1,
                            "action": act_name,
                            "action_ms": round(action_ms, 3),
                            "host_overhead_ms": round(action_host_overhead_ms, 3),
                            "acknowledge_receipt_ms": act_snap["acknowledge_receipt_ms"],
                            "capabilities_count": act_snap["capabilities_count"],
                            "capabilities_ms": act_snap["capabilities_ms"],
                            "trust_check_count": act_snap["trust_check_count"],
                            "trust_check_ms": act_snap["trust_check_ms"],
                            "mcp_session_count": act_snap["mcp_session_count"],
                            "mcp_session_ms": act_snap["mcp_session_ms"],
                            "is_current_count": act_snap["is_current_count"],
                            "events_parse_count": act_snap["events_parse_count"],
                            "inflight_events_parses": act_snap["inflight_events_parses"],
                            "call_tool_exec_ms": act_snap["call_tool_exec_ms"],
                            "fsync_count": act_snap["fsync_count"],
                            "fsync_ms": act_snap["fsync_ms"],
                        })
                        step_totals_ms.append(observe_ms + action_ms)

                    total_wall_s = time.perf_counter() - loop_t0
                    events_file = sessions_dir / sid / "events.jsonl"
                    events_bytes = events_file.stat().st_size if events_file.is_file() else 0
                    events_lines = (
                        len(events_file.read_bytes().splitlines()) if events_file.is_file() else 0
                    )

                    # Restore wrappers before teardown
                    for fn in reversed(restorers):
                        fn()
                    restorers.clear()

                    # Cleanly end task & world
                    try:
                        core.invoke(token, "task_cancel", {"project_id": pid, "request_id": "bench_cancel"})
                    except Exception:
                        pass
                    try:
                        projects.stop_run(pid, run_info["run"]["id"])
                    except Exception:
                        pass
                    try:
                        projects.worlds.stop(wid)
                    except Exception:
                        pass

                    mid_idx = len(observe_steps) // 2
                    return {
                        "benchmark_version": "1.0",
                        "phase": "phase0_baseline",
                        "robot": robot,
                        "world": cfg["world"],
                        "steps": steps,
                        "total_wall_s": round(total_wall_s, 3),
                        "effective_hz": round(steps / total_wall_s, 4) if total_wall_s > 0 else 0.0,
                        "payload": {
                            "raw_world_jpeg_bytes": raw_jpeg_bytes,
                            "mcp_image_bytes": mcp_image_bytes,
                            "mcp_image_mime": mcp_image_mime or None,
                            "image_vs_jpeg_ratio": (
                                round(mcp_image_bytes / raw_jpeg_bytes, 2) if raw_jpeg_bytes > 0 else None
                            ),
                            "mcp_png_bytes": png_sample_bytes,
                            "png_vs_jpeg_ratio": (
                                round(png_sample_bytes / raw_jpeg_bytes, 2) if raw_jpeg_bytes > 0 else None
                            ),
                            "events_jsonl_bytes": events_bytes,
                            "events_jsonl_lines": events_lines,
                        },
                        "observe_summary": {
                            "observe_ms": _summarize([s["observe_ms"] for s in observe_steps]),
                            "host_overhead_ms": _summarize([s["host_overhead_ms"] for s in observe_steps]),
                            "perceive_rpc_ms": _summarize([s["perceive_rpc_ms"] for s in observe_steps]),
                            "store_load_ms": _summarize([s["store_load_ms"] for s in observe_steps]),
                            "append_perception_ms": _summarize([s["append_perception_ms"] for s in observe_steps]),
                            "events_parse_ms": _summarize([s["events_parse_ms"] for s in observe_steps]),
                            "fsync_ms": _summarize([s["fsync_ms"] for s in observe_steps]),
                            "session_json_rewrite_ms": _summarize([s["session_json_rewrite_ms"] for s in observe_steps]),
                            "mean_mcp_sessions_per_observe": round(
                                statistics.fmean(s["mcp_session_count"] for s in observe_steps), 2
                            ),
                            "mean_store_loads_per_observe": round(
                                statistics.fmean(s["store_load_count"] for s in observe_steps), 2
                            ),
                            "mean_events_parses_per_observe": round(
                                statistics.fmean(s["events_parse_count"] for s in observe_steps), 2
                            ),
                            "mean_fsyncs_per_observe": round(
                                statistics.fmean(s["fsync_count"] for s in observe_steps), 2
                            ),
                            "mean_json_rewrites_per_observe": round(
                                statistics.fmean(s["session_json_rewrite_count"] for s in observe_steps), 2
                            ),
                            "trend_first_mid_last_observe_ms": [
                                observe_steps[0]["observe_ms"],
                                observe_steps[mid_idx]["observe_ms"],
                                observe_steps[-1]["observe_ms"],
                            ],
                            "trend_first_mid_last_host_overhead_ms": [
                                observe_steps[0]["host_overhead_ms"],
                                observe_steps[mid_idx]["host_overhead_ms"],
                                observe_steps[-1]["host_overhead_ms"],
                            ],
                        },
                        "action_summary": {
                            "action_ms": _summarize([s["action_ms"] for s in action_steps]),
                            "host_overhead_ms": _summarize([s["host_overhead_ms"] for s in action_steps]),
                            "acknowledge_receipt_ms": _summarize([s["acknowledge_receipt_ms"] for s in action_steps]),
                            "capabilities_ms": _summarize([s["capabilities_ms"] for s in action_steps]),
                            "trust_check_ms": _summarize([s["trust_check_ms"] for s in action_steps]),
                            "call_tool_exec_ms": _summarize([s["call_tool_exec_ms"] for s in action_steps]),
                            "mean_capabilities_per_action": round(
                                statistics.fmean(s["capabilities_count"] for s in action_steps), 2
                            ),
                            "mean_trust_checks_per_action": round(
                                statistics.fmean(s["trust_check_count"] for s in action_steps), 2
                            ),
                            "mean_mcp_sessions_per_action": round(
                                statistics.fmean(s["mcp_session_count"] for s in action_steps), 2
                            ),
                            "mean_is_current_per_action": round(
                                statistics.fmean(s["is_current_count"] for s in action_steps), 2
                            ),
                            "mean_inflight_events_parses_per_action": round(
                                statistics.fmean(s["inflight_events_parses"] for s in action_steps), 2
                            ),
                            "total_inflight_events_parses": sum(s["inflight_events_parses"] for s in action_steps),
                        },
                        "step_total_ms": _summarize(step_totals_ms),
                    }
            finally:
                for fn in reversed(restorers):
                    fn()
                shutdown_projects(hub)
                hub.shutdown()
    finally:
        shutil.rmtree(bench_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NERV hot-path latency waterfall benchmark")
    parser.add_argument(
        "--robot",
        choices=["arm-lerobot-so101", "mobile-lekiwi", "humanoid-unitree-g1"],
        default="arm-lerobot-so101",
    )
    parser.add_argument("--steps", type=int, default=10)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.steps < 1:
        raise SystemExit("--steps must be >= 1")

    report = run_benchmark(args.robot, args.steps)
    encoded = json.dumps(report, indent=2)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
