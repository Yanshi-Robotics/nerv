"""Safety-first realtime contracts for NERV v1.2.x (written ahead of implementation per AGENTS.md:64)."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from nerv.brain_core.journal import SessionMemory
from nerv.nerve.body import ActionResult, Capabilities, Observation, ToolSpec
from nerv.platform.agent_gateway import AgentGateway
from nerv.platform.control_schemes import SchemeStore
from nerv.platform.hub import Nerv
from nerv.platform.session import SessionStore
from nerv.platform.trust import CHANGED, TRUSTED, UNKNOWN, TrustStore
from nerv.runtime.builtin import BuiltinRuntime
from nerv_runtime_sdk.control import StopFlag
from nerv_runtime_sdk.node import BodyNode, build_app


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lfoAAAAASUVORK5CYII="
)


@pytest.fixture
def realtime_gateway(tmp_path, monkeypatch):
    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    hub.schemes = SchemeStore(tmp_path / "schemes")
    session, _ = hub.store.new("operator", "fixture", "fixture-world", epoch="epoch-1")
    session.armed = True
    hub.store.save(session)

    held_state = {"value": False}

    def health():
        return {"epoch": "epoch-1", "held": held_state["value"], "supervision_sensors": ["camera"]}

    def status():
        return {
            "held": held_state["value"],
            "stop_evidence": {"stop_confirmed": True},
        }

    def release():
        held_state["value"] = False
        return {"ok": True, "held": False}

    robot = SimpleNamespace(
        name="fixture",
        capabilities=lambda: Capabilities(
            "fixture",
            "3.2",
            robot_actions=[
                ToolSpec("read_joints", "Read joints", {"type": "object", "properties": {}, "additionalProperties": False}, "read"),
                ToolSpec("move", "Move", {"type": "object", "properties": {}, "additionalProperties": False}, "primitive"),
                ToolSpec("walk", "Walk", {"type": "object", "properties": {}, "additionalProperties": False}, "skill"),
                ToolSpec("estop", "Stop", {"type": "object", "properties": {}, "additionalProperties": False}, "control"),
            ],
            sensors=["camera"],
            config={"external_supervision": {"validated": True, "timeout_s": 30, "max_observation_age_s": 2}},
        ),
        health=health,
        status=status,
        release=release,
        perceive=lambda: Observation({"frame_seq": 1}, [{"name": "camera", "png": PNG_1X1}]),
        invoke=Mock(return_value=ActionResult(True, "Completed")),
        post=Mock(return_value={"ok": True, "running": False}),
    )

    def stop_robot(_sid, expected_control=None):
        held_state["value"] = True
        return {"ok": True, "stop_confirmed": True, "stop_state": "stopped", "held": True}

    monkeypatch.setattr(hub, "body_client", lambda _: robot)
    monkeypatch.setattr(hub, "world_client", lambda *_: None)
    monkeypatch.setattr(hub, "_control_error", lambda _: None)
    monkeypatch.setattr(hub, "claim_robot", Mock(return_value="tok-live"))
    monkeypatch.setattr(hub, "stop_robot", Mock(side_effect=stop_robot))
    monkeypatch.setattr(hub, "new_role_model", Mock(side_effect=AssertionError("No model allowed")))

    scheme = hub.schemes.save(
        {
            "name": "External VLM",
            "robot": "fixture",
            "mode": "sim",
            "template": "external_vlm",
            "actions": ["move"],
        }
    )
    hub.tasks.select_scheme(session.id, scheme.id)
    projects = SimpleNamespace(
        get=lambda pid: {"id": pid},
        active_run=lambda pid: {"id": "run-1", "session_id": session.id},
        require_session=lambda pid: hub.store.get(session.id),
        create_run=Mock(return_value={"run": {"id": "run-1"}}),
        stop_run=Mock(return_value={"ok": True}),
    )
    gw = AgentGateway(hub, projects, tmp_path / "agent-connections")
    paired = gw.create("Realtime Agent", ["project"], ["observe", "control"])
    gw.set_control("project", accepting=True, owner_id=paired["connection"]["id"])
    # set_control cancels any prior active run during setup; start clean for the test.
    held_state["value"] = False
    yield gw, paired, hub, session, robot, held_state
    gw.shutdown()
    for token in hub.tasks._tokens.values():
        token.set()
    for thread in hub.tasks._threads.values():
        thread.join(1)


# ---------------------------------------------------------------------------
# 1. Concurrent early_stop (action_preempt) vs hard cancel/hold race
# ---------------------------------------------------------------------------
@pytest.mark.xfail(strict=True, reason="Phase 1 Protocol 3.2: action_preempt not yet implemented")
def test_concurrent_early_stop_vs_hard_cancel_hold_race(realtime_gateway):
    gw, paired, hub, session, robot, held_state = realtime_gateway
    token = paired["token"]
    obs = gw.invoke(token, "observe", {"project_id": "project"})
    gw.invoke(token, "acknowledge", {"project_id": "project", "receipt_id": obs["receipt_id"]})
    task = gw.invoke(
        token,
        "task_start",
        {"project_id": "project", "request_id": "start-race", "goal": "Race test"},
    )["data"]

    obs2 = gw.invoke(token, "observe", {"project_id": "project"})
    entered = threading.Event()
    release = threading.Event()

    def slow_action(*_args, **_kwargs):
        entered.set()
        release.wait(2.0)
        return ActionResult(False, "Preempted or cancelled")

    robot.invoke.side_effect = slow_action

    with ThreadPoolExecutor(max_workers=3) as pool:
        act_fut = pool.submit(
            gw.invoke,
            token,
            "action",
            {
                "project_id": "project",
                "request_id": "race-act",
                "task_id": task["task_id"],
                "version": task["version"],
                "action": "move",
                "arguments": {},
                "receipt_id": obs2["receipt_id"],
            },
        )
        assert entered.wait(2.0)
        preempt_fut = pool.submit(
            gw.invoke,
            token,
            "action_preempt",
            {
                "project_id": "project",
                "request_id": "race-preempt",
                "task_id": task["task_id"],
                "version": task["version"],
                "mode": "early_stop",
            },
        )
        cancel_fut = pool.submit(
            gw.invoke,
            token,
            "task_cancel",
            {"project_id": "project", "request_id": "race-hard-cancel"},
        )
        release.set()
        cancel_res = cancel_fut.result(2.0)
        _preempt_res = preempt_fut.result(2.0)
        act_fut.result(2.0)

    assert cancel_res["ok"] is True
    assert held_state["value"] is True, "Hard cancel/hold must always win and latch held"
    assert hub.tasks.snapshot(session.id)["task"]["status"] == "cancelled"


# ---------------------------------------------------------------------------
# 2. Stale/forged control_token & control_generation rejection
# ---------------------------------------------------------------------------
@pytest.mark.xfail(strict=True, reason="Phase 1 Protocol 3.2: POST /executions/preempt not yet implemented")
def test_stale_forged_control_token_and_generation_rejected_on_preempt(tmp_path):
    impl = SimpleNamespace(
        name="fixture-body",
        family="arm",
        version="1.2.0",
        held=False,
        actions=lambda: [{"name": "move", "kind": "primitive", "description": "m", "parameters": {}}],
        observe=lambda: ({}, []),
        invoke=lambda name, **kw: {"ok": True},
        status=lambda: {"held": False, "stop_evidence": {"stop_confirmed": True}},
        stream_jpeg=lambda: None,
        sensor_names=lambda: [],
        config_options=lambda: [],
        set_option=lambda k, v: {"ok": True},
        hold=lambda reason="operator": {"ok": True, "held": True},
        release=lambda: {"ok": True, "held": False},
        execution_status=lambda: {"running": False},
        close=lambda: None,
    )
    node = BodyNode(impl, guidance="test", stop=StopFlag(), armed=True, require_control=True)
    app = build_app(node, [])
    with TestClient(app) as client:
        claim = client.post(
            "/control/claim",
            json={
                "token": "tok-gen2",
                "owner": "agent-1",
                "generation": 2,
                "allowed_actions": ["move"],
                "max_runtime_s": 30.0,
                "action_budget": 10,
            },
        )
        assert claim.status_code == 200 and claim.json()["ok"] is True

        bad_token = client.post(
            "/executions/preempt",
            json={"token": "forged-token", "generation": 2, "mode": "early_stop"},
        )
        assert bad_token.status_code in (401, 403, 409) or bad_token.json().get("ok") is False

        stale_gen = client.post(
            "/executions/preempt",
            json={"token": "tok-gen2", "generation": 1, "mode": "early_stop"},
        )
        assert stale_gen.status_code in (401, 403, 409) or stale_gen.json().get("ok") is False


def _build_ws_server_fixture(tmp_path, monkeypatch, *, body_health_extra: dict | None = None):
    from nerv.platform import project_api, server

    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    hub.schemes = SchemeStore(tmp_path / "schemes")
    session, _ = hub.store.new("operator", "fixture", "fixture-world", epoch="epoch-1")
    session.armed = True
    hub.store.save(session)

    health_payload = {
        "ok": True,
        "epoch": "epoch-1",
        "held": False,
        "supervision_sensors": ["camera"],
        **(body_health_extra or {}),
    }
    robot = SimpleNamespace(
        name="fixture",
        base="http://127.0.0.1:0",
        capabilities=lambda: Capabilities(
            "fixture",
            "3.2",
            robot_actions=[
                ToolSpec("read_joints", "Read joints", {"type": "object", "properties": {}, "additionalProperties": False}, "read"),
                ToolSpec("move", "Move", {"type": "object", "properties": {}, "additionalProperties": False}, "primitive"),
                ToolSpec("stream_velocity", "Stream velocity", {"type": "object", "properties": {}, "additionalProperties": False}, "primitive"),
            ],
            sensors=["camera"],
            config={"external_supervision": {"validated": True, "timeout_s": 30, "max_observation_age_s": 2}},
        ),
        health=lambda: dict(health_payload),
        status=lambda: {"held": False, "stop_evidence": {"stop_confirmed": True}},
        release=lambda: {"ok": True, "held": False},
        perceive=lambda: Observation({"frame_seq": 1}, [{"name": "camera", "png": PNG_1X1}]),
        invoke=Mock(return_value=ActionResult(True, "Completed")),
        post=Mock(return_value={"ok": True, "running": False}),
        stream_jpeg=lambda: b"\xff\xd8\xff\xe0PREVIEW\xff\xd9",
    )
    monkeypatch.setattr(hub, "body_client", lambda _rid: robot)
    monkeypatch.setattr(hub, "world_client", lambda *_args: None)
    monkeypatch.setattr(hub, "_control_error", lambda _sid: None)
    monkeypatch.setattr(hub, "claim_robot", Mock(return_value="tok-live"))
    monkeypatch.setattr(hub, "stop_robot", Mock(return_value={"ok": True, "stop_confirmed": True, "held": True}))
    monkeypatch.setattr(hub, "arm", lambda _sid, armed: {"ok": True, "armed": armed})
    monkeypatch.setattr(hub, "new_role_model", Mock(side_effect=AssertionError("No model allowed")))

    monkeypatch.setattr(server, "nerv", hub)
    projects, core = project_api.services(hub)
    scheme = hub.schemes.save(
        {
            "name": "External VLM",
            "robot": "fixture",
            "mode": "sim",
            "template": "external_vlm",
            "actions": ["move", "stream_velocity"],
        }
    )
    project = projects.create(
        {
            "name": "WS Safety Fixture",
            "mode": "sim",
            "robot": "fixture",
            "world": "fixture-world",
            "execution": "external_vlm",
            "scheme": scheme.id,
        }
    )
    pid = project["id"]
    paired = core.create("WS Agent", [pid], ["observe", "control"])
    token = paired["token"]
    client_id = paired["connection"]["id"]
    hub.tasks.select_scheme(session.id, scheme.id)
    core.reserve(pid, client_id)
    projects.worlds.save(
        {
            "world_instance_id": "w_fixture",
            "world": "fixture-world",
            "status": "ready",
            "generation": 1,
            "health": {"state": "ready"},
            "roster": [],
        }
    )
    resource = core.resources.for_project(pid)
    core.resources.save(dict(resource, world_instance_id="w_fixture", allow_control=True, status="ready"))
    run = projects.active_run(pid)
    run["session_id"] = session.id
    run["world_instance_id"] = "w_fixture"
    run["status"] = "running"
    projects.store.save_run(pid, run)
    monkeypatch.setattr(projects, "require_session", lambda _pid: hub.store.get(session.id))
    obs = core.invoke(token, "observe", {"project_id": pid})
    acq = core.invoke(token, "control_acquire", {"project_id": pid, "receipt_id": obs["receipt_id"]})
    assert acq["ok"] is True
    return server, project_api, hub, pid, token


@pytest.mark.xfail(strict=True, reason="Phase 1 Data Plane: WS /api/agent/setpoint not yet implemented")
def test_ws_setpoint_rejects_forged_token_and_stale_generation(tmp_path, monkeypatch):
    from starlette.websockets import WebSocketDisconnect

    from nerv.platform import server

    routes = {getattr(r, "path", "") for r in server.app.routes}
    assert any("setpoint" in p for p in routes), "WS /api/agent/setpoint/{project_id} route missing"

    _srv, project_api, hub, pid, token = _build_ws_server_fixture(tmp_path, monkeypatch)
    try:
        with TestClient(server.app) as client:
            rejected_forged = False
            try:
                with client.websocket_connect(
                    f"/api/agent/setpoint/{pid}",
                    headers={"Authorization": "Bearer forged-token"},
                ) as ws:
                    ws.send_json(
                        {
                            "control_generation": 1,
                            "execution_id": "exec-1",
                            "seq": 1,
                            "ttl_ms": 200,
                            "latest_frame_seq": 1,
                            "target": {"vx": 0.1},
                        }
                    )
                    msg = ws.receive_json()
                    rejected_forged = msg.get("ok") is False
            except WebSocketDisconnect:
                rejected_forged = True
            assert rejected_forged, "Forged token must be rejected on WS /api/agent/setpoint"

            rejected_stale = False
            try:
                with client.websocket_connect(
                    f"/api/agent/setpoint/{pid}",
                    headers={"Authorization": f"Bearer {token}"},
                ) as ws:
                    ws.send_json(
                        {
                            "control_generation": 0,
                            "execution_id": "exec-1",
                            "seq": 1,
                            "ttl_ms": 200,
                            "latest_frame_seq": 1,
                            "target": {"vx": 0.1},
                        }
                    )
                    msg = ws.receive_json()
                    rejected_stale = msg.get("ok") is False
            except WebSocketDisconnect:
                rejected_stale = True
            assert rejected_stale, "Stale control_generation must be rejected on WS /api/agent/setpoint"
    finally:
        project_api.shutdown(hub)
        hub.shutdown()


# ---------------------------------------------------------------------------
# 3. SessionMemory incremental reader safety invariants
# ---------------------------------------------------------------------------
def test_session_memory_incremental_reader_seq_gap_truncation_and_corrupt_line(tmp_path):
    mem = SessionMemory(tmp_path, "s_inc")
    e1 = mem.append("note", {"step": 1})
    e2 = mem.append("note", {"step": 2})
    assert [e["seq"] for e in mem.events()] == [1, 2]
    assert e1["seq"] == 1 and e2["seq"] == 2

    # External writer appends valid contiguous seq=3
    ext_event = json.dumps({"seq": 3, "time": time.time(), "kind": "note", "data": {"step": 3}}) + "\n"
    with open(mem.path, "ab") as fh:
        fh.write(ext_event.encode("utf-8"))
    assert [e["seq"] for e in mem.events()] == [1, 2, 3]

    # File truncation / inode replacement reloads cleanly
    tmp_file = tmp_path / "replacement.jsonl"
    replacement = (
        json.dumps({"seq": 1, "time": time.time(), "kind": "note", "data": {"reloaded": True}}) + "\n"
        + json.dumps({"seq": 2, "time": time.time(), "kind": "note", "data": {"reloaded": 2}}) + "\n"
    )
    tmp_file.write_text(replacement, encoding="utf-8")
    os.replace(tmp_file, mem.path)
    reloaded = mem.events()
    assert len(reloaded) == 2 and reloaded[0]["data"]["reloaded"] is True

    # External append with a sequence gap must fail closed with ValueError
    gap_line = json.dumps({"seq": 4, "time": time.time(), "kind": "note", "data": {"gap": True}}) + "\n"
    with open(mem.path, "ab") as fh:
        fh.write(gap_line.encode("utf-8"))
    with pytest.raises(ValueError, match="non-contiguous"):
        mem.events()

    # Incomplete final line (no trailing newline) must fail closed
    incomplete_file = tmp_path / "incomplete.jsonl"
    incomplete_file.write_text(
        json.dumps({"seq": 1, "time": time.time(), "kind": "note", "data": {}}) + "\n" + '{"seq":2,"time":1',
        encoding="utf-8",
    )
    os.replace(incomplete_file, mem.path)
    with pytest.raises(ValueError, match="incomplete"):
        mem.events()

    # Corrupt middle JSON line must fail closed
    corrupt_file = tmp_path / "corrupt.jsonl"
    corrupt_file.write_text(
        "{not-json}\n" + json.dumps({"seq": 2, "time": time.time(), "kind": "note", "data": {}}) + "\n",
        encoding="utf-8",
    )
    os.replace(corrupt_file, mem.path)
    with pytest.raises(ValueError, match="corrupt"):
        mem.events()


# ---------------------------------------------------------------------------
# 4. TrustStore mtime cache instant invalidation on approve() / revoke()
# ---------------------------------------------------------------------------
def test_trust_store_mtime_cache_instant_invalidation_on_approve_and_revoke(tmp_path, monkeypatch):
    monkeypatch.delenv("NERV_TRUST_ALL", raising=False)
    trust_path = str(tmp_path / "trust.json")
    reader = TrustStore(trust_path)
    writer = TrustStore(trust_path)
    tools = [ToolSpec("move", "Move", {"type": "object"}, "primitive")]

    assert reader.check("body:fixture:sim", tools, "guidance").state == UNKNOWN

    writer.approve("body:fixture:sim", tools, "guidance", label="fixture")
    assert reader.check("body:fixture:sim", tools, "guidance").state == TRUSTED

    changed_tools = [ToolSpec("move", "Move v2", {"type": "object"}, "primitive")]
    assert reader.check("body:fixture:sim", changed_tools, "guidance").state == CHANGED

    assert writer.revoke("body:fixture:sim") is True
    assert reader.check("body:fixture:sim", tools, "guidance").state == UNKNOWN


# ---------------------------------------------------------------------------
# 5. BuiltinRuntime 200+ preview frames cause 0 evictions of self._frames
# ---------------------------------------------------------------------------
def test_builtin_stream_jpeg_200_frames_causes_zero_frame_evictions():
    profile = SimpleNamespace(
        id="g1-fixture",
        family="humanoid",
        configuration={
            "buses": {
                "sim": {
                    "settings": {
                        "external_supervision": {
                            "validated": True,
                            "scenes": ["apt"],
                            "timeout_s": 20,
                            "max_observation_age_s": 10,
                            "poll_s": 0.05,
                        }
                    }
                }
            }
        },
    )
    binding = SimpleNamespace(mode="sim", configuration={"scene_profile": "apt"})
    rt = BuiltinRuntime(profile, binding)
    rt.stop = StopFlag()
    rt._impl = SimpleNamespace(
        observe=lambda: ({"t": 0.1}, [("camera:head", PNG_1X1)]),
        stream_jpeg=lambda: b"\xff\xd8\xff\xe0PREVIEW\xff\xd9",
        sensor_names=lambda: ["camera:head"],
        held=False,
        close=lambda: None,
    )

    try:
        state, _images = rt.observe()
        first_seq = state["frame_seq"]
        assert first_seq == 1
        assert first_seq in rt._frames

        for _ in range(250):
            jpg = rt.stream_jpeg()
            assert jpg is not None and jpg.startswith(b"\xff\xd8")

        assert rt._frame_seq == 1
        assert len(rt._frames) == 1
        assert first_seq in rt._frames
        assert rt.supervise(first_seq)["ok"] is True
    finally:
        rt.close()


@pytest.mark.xfail(strict=True, reason="Phase 1 Data Plane: WS /api/agent/stream B5 fallback not yet implemented")
def test_ws_agent_stream_b5_safe_fallback_no_sensor_jpeg_on_builtin(tmp_path, monkeypatch):
    from nerv.platform import server

    sensor_jpeg_calls: list[str] = []
    orig_sensor_jpeg = BuiltinRuntime.sensor_jpeg

    def _spy_sensor_jpeg(self, sensor_id: str):
        sensor_jpeg_calls.append(sensor_id)
        return orig_sensor_jpeg(self, sensor_id)

    monkeypatch.setattr(BuiltinRuntime, "sensor_jpeg", _spy_sensor_jpeg)

    routes = {getattr(r, "path", "") for r in server.app.routes}
    assert any("stream" in p and "agent" in p for p in routes), "WS /api/agent/stream/{project_id} route missing"

    _srv, project_api, hub, pid, token = _build_ws_server_fixture(tmp_path, monkeypatch, body_health_extra={})
    try:
        with TestClient(server.app) as client:
            with client.websocket_connect(
                f"/api/agent/stream/{pid}",
                headers={"Authorization": f"Bearer {token}"},
            ) as ws:
                frame = ws.receive()
                payload = frame.get("bytes") or frame.get("text")
                assert payload, "WS /api/agent/stream/{project_id} must emit preview frame"
    finally:
        project_api.shutdown(hub)
        hub.shutdown()

    assert len(sensor_jpeg_calls) == 0, "WS /api/agent/stream must not call BuiltinRuntime.sensor_jpeg()"


# ---------------------------------------------------------------------------
# 6. tool_read refuses primitive/skill/control, permits read when disarmed/budget=0
# ---------------------------------------------------------------------------
@pytest.mark.xfail(strict=True, reason="Phase 1 Protocol 3.2: tool_read not yet implemented")
def test_tool_read_permits_read_when_disarmed_and_refuses_mutating_kinds(realtime_gateway):
    gw, paired, hub, session, robot, _ = realtime_gateway
    token = paired["token"]

    # Disarm the session explicitly; tool_read must still work for kind="read" even with no active task / budget=0
    fresh = hub.store.get(session.id)
    fresh.armed = False
    hub.store.save(fresh)

    res = gw.invoke(
        token,
        "tool_read",
        {"project_id": "project", "tool": "read_joints", "arguments": {}},
    )
    assert res["ok"] is True

    # JSON Schema enforcement must still reject invalid arguments
    with pytest.raises((ValueError, Exception)):
        gw.invoke(
            token,
            "tool_read",
            {"project_id": "project", "tool": "read_joints", "arguments": {"unexpected": 1}},
        )

    # Mutating kinds must be refused even when passed directly to tool_read
    for forbidden in ("move", "walk", "estop"):
        with pytest.raises((ValueError, PermissionError)):
            gw.invoke(
                token,
                "tool_read",
                {"project_id": "project", "tool": forbidden, "arguments": {}},
            )


# ---------------------------------------------------------------------------
# 7. Continuous setpoint deadman_ttl_ms expiration triggers stop in <1 cycle
# ---------------------------------------------------------------------------
@pytest.mark.xfail(strict=True, reason="Phase 1/2A Protocol 3.2: POST /executions/setpoint & deadman watchdog not yet implemented")
def test_continuous_setpoint_deadman_ttl_triggers_stop_within_one_cycle():
    running_state = {"running": False, "stop_confirmed": False, "stop_reason": None}

    def _trigger_stop(reason: str = "deadman"):
        running_state["running"] = False
        running_state["stop_confirmed"] = True
        running_state["stop_reason"] = reason
        return {
            "ok": True,
            "held": True,
            "stop_confirmed": True,
            "stop_state": "stopped",
        }

    def _hold(reason: str = "operator"):
        impl.held = True
        return _trigger_stop(reason)

    def _release():
        impl.held = False
        return {"ok": True, "held": False}

    impl = SimpleNamespace(
        name="fixture-body",
        family="mobile_base",
        version="1.2.0",
        held=False,
        actions=lambda: [{"name": "stream_velocity", "kind": "primitive", "description": "s", "parameters": {}}],
        observe=lambda: ({}, []),
        invoke=lambda name, **kw: {"ok": True},
        status=lambda: {"held": impl.held, "stop_evidence": {"stop_confirmed": running_state["stop_confirmed"]}},
        stream_jpeg=lambda: None,
        sensor_names=lambda: [],
        config_options=lambda: [],
        set_option=lambda k, v: {"ok": True},
        hold=_hold,
        cancel_current=lambda reason="cancelled": _trigger_stop(reason),
        release=_release,
        execution_status=lambda: {"running": running_state["running"]},
        close=lambda: None,
    )
    node = BodyNode(impl, guidance="test", stop=StopFlag(), armed=True, require_control=True)
    app = build_app(node, [])
    with TestClient(app) as client:
        claim = client.post(
            "/control/claim",
            json={
                "token": "tok",
                "owner": "agent-1",
                "generation": 1,
                "allowed_actions": ["stream_velocity"],
                "max_runtime_s": 30.0,
                "action_budget": 10,
            },
        )
        assert claim.status_code == 200 and claim.json()["ok"] is True
        resp = client.post(
            "/executions/setpoint",
            json={
                "token": "tok",
                "generation": 1,
                "seq": 1,
                "ttl_ms": 80,
                "target": {"vx": 0.1, "vy": 0.0, "wz": 0.0},
            },
        )
        assert resp.status_code == 200 and resp.json()["ok"] is True
        time.sleep(0.12)
        st = client.post("/executions/status").json()
        assert st["running"] is False
        assert client.get("/status").json()["stop_evidence"]["stop_confirmed"] is True
