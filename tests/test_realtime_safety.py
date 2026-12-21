"""Safety-first realtime contracts for NERV v1.2.x (written ahead of implementation per AGENTS.md:64)."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
import struct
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
        try:
            _preempt_res = preempt_fut.result(2.0)
        except ValueError as exc:
            assert "no longer running" in str(exc)
        act_fut.result(2.0)

    assert cancel_res["ok"] is True
    assert held_state["value"] is True, "Hard cancel/hold must always win and latch held"
    assert hub.tasks.snapshot(session.id)["task"]["status"] == "cancelled"


# ---------------------------------------------------------------------------
# 2. Stale/forged control_token & control_generation rejection
# ---------------------------------------------------------------------------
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


def test_ws_setpoint_rejects_forged_token_and_stale_generation(tmp_path, monkeypatch):
    from starlette.websockets import WebSocketDisconnect

    from nerv.platform import server

    routes = {getattr(r, "path", "") for r in server.app.routes}
    assert any("setpoint" in p for p in routes), "WS /api/agent/setpoint/{project_id} route missing"

    _srv, project_api, hub, pid, token = _build_ws_server_fixture(tmp_path, monkeypatch)
    robot = hub.body_client("fixture")
    _, core = project_api.services(hub)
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

            # Positive control: valid token + valid control_generation + active task
            obs = core.invoke(token, "observe", {"project_id": pid})
            core.invoke(token, "acknowledge", {"project_id": pid, "receipt_id": obs["receipt_id"]})
            started = core.invoke(
                token,
                "task_start",
                {"project_id": pid, "request_id": "ws-setpoint-pos", "goal": "Stream setpoint"},
            )
            assert started["ok"] is True

            with client.websocket_connect(
                f"/api/agent/setpoint/{pid}",
                headers={"Authorization": f"Bearer {token}"},
            ) as ws:
                # JSON text frame
                ws.send_json(
                    {
                        "control_generation": 1,
                        "execution_id": "exec-pos",
                        "seq": 1,
                        "ttl_ms": 200,
                        "latest_frame_seq": 1,
                        "target": {"vx": 0.15, "vy": 0.0, "wz": 0.0},
                    }
                )
                ack1 = ws.receive_json()
                assert ack1["ok"] is True and ack1["seq"] == 1

                # Binary UTF-8 JSON frame (matching AgentSetpointWsClient(binary=True))
                ws.send_bytes(
                    json.dumps(
                        {
                            "control_generation": 1,
                            "execution_id": "exec-pos",
                            "seq": 2,
                            "ttl_ms": 200,
                            "latest_frame_seq": 1,
                            "target": {"vx": 0.25, "vy": 0.0, "wz": 0.0},
                        }
                    ).encode("utf-8")
                )
                ack2 = ws.receive_json()
                assert ack2["ok"] is True and ack2["seq"] == 2

                # Out-of-order / duplicate seq rejected
                ws.send_json(
                    {
                        "control_generation": 1,
                        "execution_id": "exec-pos",
                        "seq": 2,
                        "ttl_ms": 200,
                        "latest_frame_seq": 1,
                        "target": {"vx": 0.0},
                    }
                )
                ack_dup = ws.receive_json()
                assert ack_dup["ok"] is False

            setpoint_posts = [c for c in robot.post.call_args_list if c.args and c.args[0] == "/executions/setpoint"]
            assert len(setpoint_posts) == 2
            assert setpoint_posts[0].args[1]["token"] == "tok-live"
            assert setpoint_posts[1].args[1]["target"]["vx"] == 0.25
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


def test_ws_agent_stream_b5_safe_fallback_no_sensor_jpeg_on_builtin(tmp_path, monkeypatch):
    from nerv.platform import server
    from nerv.platform.client import RemoteBody

    sensor_jpeg_calls: list[str] = []
    orig_sensor_jpeg = BuiltinRuntime.sensor_jpeg

    def _spy_sensor_jpeg(self, sensor_id: str):
        sensor_jpeg_calls.append(sensor_id)
        return orig_sensor_jpeg(self, sensor_id)

    monkeypatch.setattr(BuiltinRuntime, "sensor_jpeg", _spy_sensor_jpeg)

    routes = {getattr(r, "path", "") for r in server.app.routes}
    assert any("stream" in p and "agent" in p for p in routes), "WS /api/agent/stream/{project_id} route missing"

    _srv, project_api, hub, pid, token = _build_ws_server_fixture(tmp_path, monkeypatch, body_health_extra={})
    robot = hub.body_client("fixture")
    robot_sensor_calls: list[str] = []
    stream_jpeg_calls: list[int] = []
    orig_stream = robot.stream_jpeg

    def _spy_robot_sensor(sensor_id: str):
        robot_sensor_calls.append(sensor_id)
        raise AssertionError("WS /api/agent/stream must not call sensor_jpeg when safe_sensor_jpeg is not True")

    def _spy_robot_stream():
        stream_jpeg_calls.append(1)
        return orig_stream()

    robot.sensor_jpeg = _spy_robot_sensor
    robot.stream_jpeg = _spy_robot_stream

    try:
        with TestClient(server.app) as client:
            with client.websocket_connect(
                f"/api/agent/stream/{pid}",
                headers={"Authorization": f"Bearer {token}"},
            ) as ws:
                frame = ws.receive()
                payload = frame.get("bytes")
                assert payload and len(payload) > 4, "WS /api/agent/stream/{project_id} must emit binary preview frame"
                hdr_len = struct.unpack("!I", payload[:4])[0]
                hdr = json.loads(payload[4 : 4 + hdr_len].decode("utf-8"))
                img_bytes = payload[4 + hdr_len :]
                assert hdr["is_preview"] is True
                assert hdr["mimeType"] == "image/jpeg"
                assert img_bytes.startswith(b"\xff\xd8\xff")
    finally:
        project_api.shutdown(hub)
        hub.shutdown()

    assert len(sensor_jpeg_calls) == 0, "WS /api/agent/stream must not call BuiltinRuntime.sensor_jpeg()"
    assert len(robot_sensor_calls) == 0, "WS /api/agent/stream must not call robot.sensor_jpeg() without safe_sensor_jpeg"
    assert len(stream_jpeg_calls) >= 1

    # Real BodyNode(BuiltinRuntime) + RemoteBody HTTP /snapshot vs /snapshots/{sensor_id} verification
    profile = SimpleNamespace(id="g1-http-b5", family="humanoid", configuration={})
    binding = SimpleNamespace(mode="sim", configuration={"scene_profile": "apt"})
    rt = BuiltinRuntime(profile, binding)
    rt.stop = StopFlag()
    rt._impl = SimpleNamespace(
        tools=lambda: [],
        observe=lambda: ({"t": 0.1}, [("camera:head", PNG_1X1)]),
        stream_jpeg=lambda: b"\xff\xd8\xff\xe0REAL_BUILTIN_PREVIEW\xff\xd9",
        sensor_names=lambda: ["camera:head"],
        held=False,
        close=lambda: None,
    )
    node = BodyNode(rt, guidance="g1", stop=rt.stop, armed=False)
    node_app = build_app(node, [])
    with TestClient(node_app) as node_client:
        health = node_client.get("/health").json()
        assert health["safe_sensor_jpeg"] is False

        state, _ = rt.observe()
        assert state["frame_seq"] == 1
        assert len(rt._frames) == 1

        requested_paths: list[str] = []
        rb = RemoteBody("g1-http-b5", "http://testserver")
        orig_get = node_client.get

        def _wrapped_get(url, **kw):
            requested_paths.append(str(url))
            rel = str(url).removeprefix("http://testserver")
            return orig_get(rel, **kw)

        rb._http = SimpleNamespace(get=_wrapped_get, close=lambda: None)
        try:
            jpg = rb.sensor_jpeg("camera:head")
            assert jpg is not None and jpg.startswith(b"\xff\xd8\xff")
        finally:
            rb.close()

        assert any(p.endswith("/snapshot") for p in requested_paths)
        assert not any("/snapshots/" in p for p in requested_paths)
        assert len(sensor_jpeg_calls) == 0
        assert rt._frame_seq == 1 and len(rt._frames) == 1
    rt.close()


# ---------------------------------------------------------------------------
# 6. tool_read refuses primitive/skill/control, permits read when disarmed/budget=0
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# 8. Protocol 3.2 backward compat, BodyNode.preempt() token preservation & hold escalation
# ---------------------------------------------------------------------------
def test_protocol_32_and_31_backward_compatibility():
    from nerv_runtime_sdk.contracts import PROTOCOL_MAJOR, PROTOCOL_MINOR, RuntimeManifest

    assert (PROTOCOL_MAJOR, PROTOCOL_MINOR) == (3, 3)
    m32 = RuntimeManifest(id="legacy-32", version="1.2.3", protocol_major=3, protocol_minor=2)
    m32.check_protocol()
    m31 = RuntimeManifest(id="legacy-31", version="1.0.0", protocol_major=3, protocol_minor=1)
    m31.check_protocol()


def test_body_node_preempt_preserves_token_and_escalates_on_timeout_or_breach():
    running_state = {"running": False, "breach": False}
    hold_calls: list[str] = []

    def _preempt(mode="early_stop", reason="preempt"):
        if running_state["breach"]:
            return {"ok": False, "safety_breach": True, "reason": "safety_breach"}
        if mode == "early_stop":
            running_state["running"] = False
            return {"ok": True, "stop_confirmed": True, "stop_evidence": {"stop_confirmed": True}}
        return {"ok": True, "stop_confirmed": False}

    def _hold(reason="operator"):
        hold_calls.append(reason)
        impl.held = True
        running_state["running"] = False
        return {"ok": True, "held": True, "stop_confirmed": True}

    impl = SimpleNamespace(
        name="fixture-preempt",
        family="arm",
        version="1.2.0",
        held=False,
        actions=lambda: [{"name": "move", "kind": "primitive", "description": "m", "parameters": {}}],
        observe=lambda: ({}, []),
        invoke=lambda name, **kw: {"ok": True},
        preempt=_preempt,
        status=lambda: {"held": impl.held, "stop_evidence": {"stop_confirmed": not running_state["running"]}},
        stream_jpeg=lambda: None,
        sensor_names=lambda: [],
        config_options=lambda: [],
        set_option=lambda k, v: {"ok": True},
        hold=_hold,
        release=lambda: {"ok": True, "held": False},
        execution_status=lambda: {"running": running_state["running"]},
        close=lambda: None,
    )
    node = BodyNode(impl, guidance="test", stop=StopFlag(), armed=True, require_control=True)
    app = build_app(node, [])
    with TestClient(app) as client:
        claim = client.post(
            "/control/claim",
            json={
                "token": "tok-preempt",
                "owner": "agent-1",
                "generation": 1,
                "allowed_actions": ["move"],
                "max_runtime_s": 30.0,
                "action_budget": 10,
            },
        )
        assert claim.status_code == 200 and claim.json()["ok"] is True
        running_state["running"] = True

        pre = client.post(
            "/executions/preempt",
            json={"token": "tok-preempt", "generation": 1, "mode": "early_stop"},
        )
        assert pre.status_code == 200
        body = pre.json()
        assert body["ok"] is True
        assert body["held"] is False
        assert body["stop_confirmed"] is True
        assert body["control_generation"] == 1
        assert node.armed is True and node._control_token == "tok-preempt"
        assert node.invoke("move", _nerv_control="tok-preempt")["ok"] is True

        # Timeout escalation to hold()
        running_state["running"] = True
        code, escalated = node.preempt(
            mode="retarget",
            token="tok-preempt",
            generation=1,
            timeout_s=0.06,
        )
        assert code == 200
        assert escalated["ok"] is False and escalated["escalated_to_hold"] is True
        assert escalated["held"] is True and impl.held is True
        assert "preempt_escalation" in hold_calls
        assert node._control_token is None


# ---------------------------------------------------------------------------
# 9. supervision_refresh vs default acknowledge during active action
# ---------------------------------------------------------------------------
def test_supervision_refresh_in_place_lease_and_deadline_invariant(realtime_gateway):
    gw, paired, hub, session, robot, _ = realtime_gateway
    token = paired["token"]
    obs1 = gw.invoke(token, "observe", {"project_id": "project"})
    gw.invoke(token, "acknowledge", {"project_id": "project", "receipt_id": obs1["receipt_id"]})
    task = gw.invoke(
        token,
        "task_start",
        {"project_id": "project", "request_id": "sup-refresh-start", "goal": "Refresh test"},
    )["data"]
    lease_before = gw._leases["project"]
    turn_deadline_before = hub.tasks._external_turns[session.id].deadline

    obs2 = gw.invoke(token, "observe", {"project_id": "project"})
    entered = threading.Event()
    release = threading.Event()

    def slow_move(*_a, **_kw):
        entered.set()
        assert release.wait(2.0)
        return ActionResult(True, "Moved")

    robot.invoke.side_effect = slow_move
    with ThreadPoolExecutor(max_workers=2) as pool:
        act_fut = pool.submit(
            gw.invoke,
            token,
            "action",
            {
                "project_id": "project",
                "request_id": "sup-refresh-act",
                "task_id": task["task_id"],
                "version": task["version"],
                "action": "move",
                "arguments": {},
                "receipt_id": obs2["receipt_id"],
            },
        )
        assert entered.wait(2.0)
        active_lease = gw._leases["project"]
        obs3 = gw.invoke(token, "observe", {"project_id": "project"})

        # Default acknowledge without purpose="supervision_refresh" MUST still reject!
        with pytest.raises(ValueError, match="active action"):
            gw.invoke(token, "acknowledge", {"project_id": "project", "receipt_id": obs3["receipt_id"]})

        # supervision_refresh MUST succeed, mutate lease in-place, preserve action_consumed & max_runtime_s!
        refreshed = gw.invoke(
            token,
            "acknowledge",
            {"project_id": "project", "receipt_id": obs3["receipt_id"], "purpose": "supervision_refresh"},
        )
        assert refreshed["ok"] is True
        assert refreshed["purpose"] == "supervision_refresh"
        assert gw._leases["project"] is active_lease
        assert active_lease["action_consumed"] is True
        assert hub.tasks._external_turns[session.id].deadline == turn_deadline_before
        assert lease_before is not active_lease or active_lease["task_id"] == task["task_id"]

        release.set()
        act_res = act_fut.result(2.0)
        assert act_res["ok"] is True


# ---------------------------------------------------------------------------
# 10. external_hybrid & external_stream schemes
# ---------------------------------------------------------------------------
def test_external_hybrid_and_external_stream_schemes(tmp_path, monkeypatch):
    from nerv.brain_core.execution import ExternalExecution
    from nerv.nerve.brain import CallTool
    from nerv.platform.control_schemes import resolve

    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    hub.schemes = SchemeStore(tmp_path / "schemes")
    session, _ = hub.store.new("operator", "fixture", "fixture-world", epoch="epoch-h")
    session.armed = True
    hub.store.save(session)

    robot = SimpleNamespace(
        name="fixture",
        capabilities=lambda: Capabilities(
            "fixture",
            "3.2",
            robot_actions=[
                ToolSpec("move", "Move", {"type": "object", "properties": {}, "additionalProperties": False}, "primitive"),
                ToolSpec("walk", "Walk", {"type": "object", "properties": {}, "additionalProperties": False}, "skill"),
                ToolSpec("turn", "Turn", {"type": "object", "properties": {}, "additionalProperties": False}, "skill"),
                ToolSpec("stream_vel", "Stream", {"type": "object", "properties": {}, "additionalProperties": False}, "primitive"),
            ],
            sensors=["camera"],
            config={"skill_transitions": {"validated": True, "pairs": [["walk", "turn"]]}},
        ),
        health=lambda: {"epoch": "epoch-h", "held": False, "supervision_sensors": ["camera"]},
        perceive=lambda: Observation({"frame_seq": 1}, [{"name": "camera", "png": PNG_1X1}]),
        invoke=Mock(return_value=ActionResult(True, "ok")),
        post=Mock(return_value={"ok": True, "running": False}),
    )
    monkeypatch.setattr(hub, "body_client", lambda _: robot)
    monkeypatch.setattr(hub, "_control_error", lambda _: None)

    hybrid = hub.schemes.save(
        {
            "name": "Hybrid",
            "robot": "fixture",
            "mode": "sim",
            "template": "external_hybrid",
            "actions": ["move", "walk", "turn"],
        }
    )
    resolved_hybrid = resolve(hub, session, hybrid)
    assert resolved_hybrid["template"] == "external_hybrid"

    stream = hub.schemes.save(
        {
            "name": "Stream",
            "robot": "fixture",
            "mode": "sim",
            "template": "external_stream",
            "actions": ["stream_vel"],
        }
    )
    assert stream.deadman_ttl_ms == 250
    resolved_stream = resolve(hub, session, stream)
    assert resolved_stream["deadman_ttl_ms"] == 250

    tok = threading.Event()
    tok.control_token = "tok-stream"
    tok.allowed_actions = frozenset(["stream_vel"])
    tok.action_budget = 2
    tok.scheme_template = "external_stream"
    tok.last_skill = None
    turn = ExternalExecution(hub, session, None, lambda _e: None, tok)
    turn.external_current = lambda: True
    turn._observation = {"frame_seq": 1}
    for i in range(4):
        res = turn.call_tool(CallTool(f"c{i}", "stream_vel", {}))
        assert res.ok is True
    assert tok.action_budget == 2


# ---------------------------------------------------------------------------
# 11. Streamable HTTP MCP (/api/agent/mcp) & resources/subscribe
# ---------------------------------------------------------------------------
def test_streamable_http_mcp_initialize_tools_and_resources_subscribe(tmp_path, monkeypatch):
    from nerv.platform import server

    _srv, project_api, hub, pid, token = _build_ws_server_fixture(tmp_path, monkeypatch)
    try:
        with TestClient(server.app) as client:
            # Non-loopback origin rejected
            bad_origin = client.post(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            assert bad_origin.status_code == 403

            init = client.post(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "capabilities": {"resources": {"subscribe": True}}},
                },
            )
            assert init.status_code == 200
            mcp_sid = init.headers["mcp-session-id"]
            assert init.json()["result"]["capabilities"]["resources"]["subscribe"] is True

            inited = client.post(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
                json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            )
            assert inited.status_code == 202

            listed = client.post(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert listed.status_code == 200
            tool_names = {t["name"] for t in listed.json()["result"]["tools"]}
            assert {"observe", "acknowledge", "tool_read", "action_preempt"} <= tool_names

            call_read = client.post(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "tool_read",
                        "arguments": {"project_id": pid, "tool": "read_joints", "arguments": {}},
                    },
                },
            )
            assert call_read.status_code == 200
            assert call_read.json()["result"]["isError"] is False

            sub = client.post(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "resources/subscribe",
                    "params": {"uri": f"nerv://projects/{pid}/motion"},
                },
            )
            assert sub.status_code == 200
            assert sub.json()["result"]["subscribed"] == f"nerv://projects/{pid}/motion"

            rd = client.post(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "resources/read",
                    "params": {"uri": f"nerv://projects/{pid}/motion"},
                },
            )
            assert rd.status_code == 200
            motion_doc = json.loads(rd.json()["result"]["contents"][0]["text"])
            assert motion_doc["motion_phase"] in ("idle", "moving", "decelerating", "settled")

            deleted = client.delete(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
            )
            assert deleted.status_code == 204
    finally:
        project_api.shutdown(hub)
        hub.shutdown()


def test_streamable_http_mcp_sse_notifications_and_shutdown(tmp_path, monkeypatch):
    import asyncio
    import httpx
    import uvicorn
    from tests.conftest import free_port
    from nerv.platform import dual_plane, server

    _srv, project_api, hub, pid, token = _build_ws_server_fixture(tmp_path, monkeypatch)
    port = free_port()
    cfg = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error")
    uv_srv = uvicorn.Server(cfg)
    th = threading.Thread(target=uv_srv.run, daemon=True)
    th.start()
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{port}/api/status", timeout=1.0).status_code == 200:
                break
        except Exception:
            pass
        time.sleep(0.05)

    try:
        async def _run():
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5.0) as ac:
                init = await ac.post(
                    "/api/agent/mcp",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                )
                assert init.status_code == 200
                mcp_sid = init.headers["mcp-session-id"]
                sub = await ac.post(
                    "/api/agent/mcp",
                    headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "resources/subscribe",
                        "params": {"uri": f"nerv://projects/{pid}/motion"},
                    },
                )
                assert sub.status_code == 200
                session = hub.store.get(hub.project_service.active_run(pid)["session_id"])
                with hub.tasks._lock:
                    hub.tasks._motion_phases[session.id] = "decelerating"
                async with ac.stream(
                    "GET",
                    "/api/agent/mcp",
                    headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
                ) as resp:
                    assert resp.status_code == 200
                    lines = []
                    async for line in resp.aiter_lines():
                        if line.startswith("data:"):
                            lines.append(json.loads(line[5:].strip()))
                            break
                    assert lines and lines[0]["method"] == "notifications/resources/updated"
                    assert lines[0]["params"]["motion_phase"] == "decelerating"
                deleted = await ac.delete(
                    "/api/agent/mcp",
                    headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
                )
                assert deleted.status_code == 204

        asyncio.run(_run())
    finally:
        dual_plane.shutdown_all()
        uv_srv.should_exit = True
        th.join(5.0)
        project_api.shutdown(hub)
        hub.shutdown()


# ---------------------------------------------------------------------------
# 12. Preempt/cancel race, MCP argument validation, and setpoint sequence reset
# ---------------------------------------------------------------------------
def test_preempt_race_with_concurrent_task_cancel_keeps_motion_phase_idle(realtime_gateway):
    gw, paired, hub, session, robot, held_state = realtime_gateway
    token = paired["token"]
    obs = gw.invoke(token, "observe", {"project_id": "project"})
    gw.invoke(token, "acknowledge", {"project_id": "project", "receipt_id": obs["receipt_id"]})
    task = gw.invoke(
        token,
        "task_start",
        {"project_id": "project", "request_id": "race-preempt-cancel-start", "goal": "Preempt race"},
    )["data"]

    entered_preempt = threading.Event()
    release_preempt = threading.Event()

    def _post(path, payload=None):
        if path == "/executions/preempt":
            entered_preempt.set()
            assert release_preempt.wait(2.0)
            return {"ok": True, "held": False, "stop_confirmed": True}
        return {"ok": True, "running": False}

    robot.post.side_effect = _post

    with ThreadPoolExecutor(max_workers=2) as pool:
        preempt_fut = pool.submit(
            gw.invoke,
            token,
            "action_preempt",
            {
                "project_id": "project",
                "request_id": "race-preempt-id",
                "task_id": task["task_id"],
                "version": task["version"],
                "mode": "early_stop",
            },
        )
        assert entered_preempt.wait(2.0)
        assert hub.tasks.motion_phase(session.id) == "decelerating"

        cancel_res = gw.invoke(
            token,
            "task_cancel",
            {"project_id": "project", "request_id": "race-cancel-id"},
        )
        assert cancel_res["ok"] is True
        assert held_state["value"] is True
        assert hub.tasks.snapshot(session.id)["task"]["status"] == "cancelled"
        assert hub.tasks.motion_phase(session.id) == "idle"

        release_preempt.set()
        preempt_res = preempt_fut.result(2.0)

    assert preempt_res["ok"] is True
    assert hub.tasks.snapshot(session.id)["task"]["status"] == "cancelled"
    assert hub.tasks.motion_phase(session.id) == "idle"


def test_streamable_http_mcp_tools_call_rejects_non_dict_arguments(tmp_path, monkeypatch):
    from nerv.platform import server

    _srv, project_api, hub, pid, token = _build_ws_server_fixture(tmp_path, monkeypatch)
    try:
        with TestClient(server.app) as client:
            init = client.post(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            assert init.status_code == 200
            mcp_sid = init.headers["mcp-session-id"]

            for idx, bad_args in enumerate(("not_a_dict", ["a", "b"], 42, False), start=2):
                resp = client.post(
                    "/api/agent/mcp",
                    headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
                    json={
                        "jsonrpc": "2.0",
                        "id": idx,
                        "method": "tools/call",
                        "params": {"name": "observe", "arguments": bad_args},
                    },
                )
                assert resp.status_code in (200, 400)
                payload = resp.json()
                assert payload["jsonrpc"] == "2.0"
                assert payload["id"] == idx
                assert payload["error"]["code"] == -32602

            ok_resp = client.post(
                "/api/agent/mcp",
                headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": mcp_sid},
                json={
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": "observe", "arguments": {"project_id": pid}},
                },
            )
            assert ok_resp.status_code == 200
            assert ok_resp.json()["result"]["isError"] is False
    finally:
        project_api.shutdown(hub)
        hub.shutdown()


def test_body_node_control_claim_and_invalidate_reset_setpoint_seq():
    impl = SimpleNamespace(
        name="fixture-seq-reset",
        family="mobile_base",
        version="1.2.0",
        held=False,
        actions=lambda: [{"name": "stream_velocity", "kind": "primitive", "description": "s", "parameters": {}}],
        observe=lambda: ({}, []),
        invoke=lambda name, **kw: {"ok": True},
        preempt=lambda mode="early_stop", reason="preempt": {"ok": True, "stop_confirmed": True},
        status=lambda: {"held": False, "stop_evidence": {"stop_confirmed": True}},
        stream_jpeg=lambda: None,
        sensor_names=lambda: [],
        config_options=lambda: [],
        set_option=lambda k, v: {"ok": True},
        hold=lambda reason="operator": {"ok": True, "held": True},
        cancel_current=lambda reason="cancelled": {"ok": True, "stop_confirmed": True},
        release=lambda: {"ok": True, "held": False},
        execution_status=lambda: {"running": False},
        close=lambda: None,
    )
    node = BodyNode(impl, guidance="test", stop=StopFlag(), armed=True, require_control=True)
    app = build_app(node, [])
    with TestClient(app) as client:
        # Generation 1: send high seq on default and named execution_id
        c1 = client.post(
            "/control/claim",
            json={
                "token": "tok-g1",
                "owner": "agent-1",
                "generation": 1,
                "allowed_actions": ["stream_velocity"],
                "max_runtime_s": 30.0,
                "action_budget": 10,
            },
        )
        assert c1.status_code == 200 and c1.json()["ok"] is True
        r1 = client.post(
            "/executions/setpoint",
            json={"token": "tok-g1", "generation": 1, "seq": 5, "ttl_ms": 200, "target": {"vx": 0.1}},
        )
        assert r1.status_code == 200 and r1.json()["ok"] is True
        r2 = client.post(
            "/executions/setpoint",
            json={
                "token": "tok-g1",
                "generation": 1,
                "execution_id": "shared-exec",
                "seq": 7,
                "ttl_ms": 200,
                "target": {"vx": 0.2},
            },
        )
        assert r2.status_code == 200 and r2.json()["ok"] is True

        # Preempt cancels the setpoint timer without calling invalidate_control(), leaving _setpoint_seq populated.
        pre = client.post(
            "/executions/preempt",
            json={"token": "tok-g1", "generation": 1, "mode": "early_stop"},
        )
        assert pre.status_code == 200 and pre.json()["ok"] is True

        # Generation 2: /control/claim must clear _setpoint_seq so seq=1 succeeds on reused/default IDs
        c2 = client.post(
            "/control/claim",
            json={
                "token": "tok-g2",
                "owner": "agent-1",
                "generation": 2,
                "allowed_actions": ["stream_velocity"],
                "max_runtime_s": 30.0,
                "action_budget": 10,
            },
        )
        assert c2.status_code == 200 and c2.json()["ok"] is True
        r3 = client.post(
            "/executions/setpoint",
            json={"token": "tok-g2", "generation": 2, "seq": 1, "ttl_ms": 200, "target": {"vx": 0.3}},
        )
        assert r3.status_code == 200 and r3.json()["ok"] is True
        r4 = client.post(
            "/executions/setpoint",
            json={
                "token": "tok-g2",
                "generation": 2,
                "execution_id": "shared-exec",
                "seq": 1,
                "ttl_ms": 200,
                "target": {"vx": 0.4},
            },
        )
        assert r4.status_code == 200 and r4.json()["ok"] is True

        # invalidate_control() also clears _setpoint_seq
        node.invalidate_control()
        assert node._setpoint_seq == {}


def test_preempt_late_return_preserves_moving_on_same_task_id_new_version(realtime_gateway):
    gw, paired, hub, session, robot, _held_state = realtime_gateway
    token = paired["token"]
    obs = gw.invoke(token, "observe", {"project_id": "project"})
    gw.invoke(token, "acknowledge", {"project_id": "project", "receipt_id": obs["receipt_id"]})
    task = gw.invoke(
        token,
        "task_start",
        {"project_id": "project", "request_id": "late-preempt-start", "goal": "Versioned preempt"},
    )["data"]
    task_id = task["task_id"]
    version = task["version"]

    entered_preempt = threading.Event()
    release_preempt = threading.Event()

    def _post(path, payload=None):
        if path == "/executions/preempt":
            entered_preempt.set()
            assert release_preempt.wait(2.0)
            return {"ok": True, "held": False, "stop_confirmed": True}
        return {"ok": True, "running": False}

    robot.post.side_effect = _post

    with ThreadPoolExecutor(max_workers=1) as pool:
        preempt_fut = pool.submit(
            gw.invoke,
            token,
            "action_preempt",
            {
                "project_id": "project",
                "request_id": "late-preempt-v1",
                "task_id": task_id,
                "version": version,
                "mode": "early_stop",
            },
        )
        assert entered_preempt.wait(2.0)
        assert hub.tasks.motion_phase(session.id) == "decelerating"

        # Simulate old version ending and a newer version with the same task_id moving
        with hub.tasks._lock:
            hub.tasks._stopping.discard(session.id)
            hub.tasks._save(
                session.id,
                task_id=task_id,
                version=version + 1,
                status="running",
                message="Newer version running",
            )
            hub.tasks._motion_phases[session.id] = "moving"

        release_preempt.set()
        preempt_res = preempt_fut.result(2.0)

    assert preempt_res["ok"] is True
    snap = hub.tasks.snapshot(session.id)["task"]
    assert snap["task_id"] == task_id
    assert snap["version"] == version + 1
    assert snap["status"] == "running"
    assert hub.tasks.motion_phase(session.id) == "moving"


def test_ws_setpoint_persistent_connection_across_control_generations(tmp_path, monkeypatch):
    from nerv.platform import server

    _srv, project_api, hub, pid, token = _build_ws_server_fixture(tmp_path, monkeypatch)
    _, core = project_api.services(hub)
    try:
        with TestClient(server.app) as client:
            obs1 = core.invoke(token, "observe", {"project_id": pid})
            core.invoke(token, "acknowledge", {"project_id": pid, "receipt_id": obs1["receipt_id"]})
            started1 = core.invoke(
                token,
                "task_start",
                {"project_id": pid, "request_id": "ws-gen1-start", "goal": "Gen 1 setpoint"},
            )
            assert started1["ok"] is True
            gen1 = core.control(pid)["control_generation"]

            with client.websocket_connect(
                f"/api/agent/setpoint/{pid}",
                headers={"Authorization": f"Bearer {token}"},
            ) as ws:
                ws.send_json(
                    {
                        "control_generation": gen1,
                        "execution_id": "shared-exec",
                        "seq": 5,
                        "ttl_ms": 200,
                        "latest_frame_seq": 1,
                        "target": {"vx": 0.1},
                    }
                )
                r1 = ws.receive_json()
                assert r1["ok"] is True and r1["seq"] == 5

                # Same generation rejects stale/duplicate seq
                ws.send_json(
                    {
                        "control_generation": gen1,
                        "execution_id": "shared-exec",
                        "seq": 5,
                        "ttl_ms": 200,
                        "latest_frame_seq": 1,
                        "target": {"vx": 0.2},
                    }
                )
                r1_dup = ws.receive_json()
                assert r1_dup["ok"] is False and r1_dup["error"] == "stale_seq"

                # Release and re-acquire control while keeping the same WS connection open
                cancel_res = core.invoke(token, "task_cancel", {"project_id": pid, "request_id": "ws-gen1-cancel"})
                assert cancel_res["ok"] is True
                rel_res = core.invoke(token, "control_release", {"project_id": pid})
                assert rel_res["ok"] is True

                obs2 = core.invoke(token, "observe", {"project_id": pid})
                acq2 = core.invoke(token, "control_acquire", {"project_id": pid, "receipt_id": obs2["receipt_id"]})
                assert acq2["ok"] is True
                gen2 = acq2["control_generation"]
                assert gen2 > gen1

                obs3 = core.invoke(token, "observe", {"project_id": pid})
                core.invoke(token, "acknowledge", {"project_id": pid, "receipt_id": obs3["receipt_id"]})
                started2 = core.invoke(
                    token,
                    "task_start",
                    {"project_id": pid, "request_id": "ws-gen2-start", "goal": "Gen 2 setpoint"},
                )
                assert started2["ok"] is True

                # Reusing the same execution_id over the same persistent WS must accept seq=1 under gen2
                ws.send_json(
                    {
                        "control_generation": gen2,
                        "execution_id": "shared-exec",
                        "seq": 1,
                        "ttl_ms": 200,
                        "latest_frame_seq": 1,
                        "target": {"vx": 0.3},
                    }
                )
                r2 = ws.receive_json()
                assert r2["ok"] is True and r2["seq"] == 1

                # Monotonicity still enforced within gen2
                ws.send_json(
                    {
                        "control_generation": gen2,
                        "execution_id": "shared-exec",
                        "seq": 1,
                        "ttl_ms": 200,
                        "latest_frame_seq": 1,
                        "target": {"vx": 0.4},
                    }
                )
                r2_dup = ws.receive_json()
                assert r2_dup["ok"] is False and r2_dup["error"] == "stale_seq"

                ws.send_json(
                    {
                        "control_generation": gen2,
                        "execution_id": "shared-exec",
                        "seq": 2,
                        "ttl_ms": 200,
                        "latest_frame_seq": 1,
                        "target": {"vx": 0.5},
                    }
                )
                r2_next = ws.receive_json()
                assert r2_next["ok"] is True and r2_next["seq"] == 2
    finally:
        project_api.shutdown(hub)
        hub.shutdown()


def test_arm_body_camera_lock_stream_jpeg_yields_during_observe():
    import io
    from PIL import Image
    from nerv.body.families.arm import ArmBody
    from nerv.nerve.world import BusState

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (20, 40, 200)).save(buf, format="JPEG", quality=85)
    jpg = buf.getvalue()

    entered = threading.Event()
    release = threading.Event()
    in_flight = {"count": 0, "max_concurrent": 0}
    guard_lock = threading.Lock()

    def sensor_side_effect(_cam_name: str):
        with guard_lock:
            in_flight["count"] += 1
            in_flight["max_concurrent"] = max(in_flight["max_concurrent"], in_flight["count"])
        entered.set()
        try:
            assert release.wait(timeout=2.0)
            return jpg, "image/jpeg"
        finally:
            with guard_lock:
                in_flight["count"] -= 1

    bus = SimpleNamespace(
        spawn=lambda _spec: {"joint_names": ["shoulder_pan", "gripper"], "joint_limits": [(-1.0, 1.0), (0.0, 1.0)]},
        read=lambda: BusState(t=1.0, joint_pos=[0.0, 0.5], joint_vel=[0.0, 0.0]),
        sensor=sensor_side_effect,
        close=lambda: None,
    )
    spec = {
        "name": "arm-lerobot-so101",
        "version": "1",
        "actuators": {"joints": ["shoulder_pan", "gripper"], "gripper": "gripper"},
        "sensors": [{"name": "camera:top", "camera": "top"}],
    }
    arm = ArmBody(spec, bus, runner=SimpleNamespace(stop=StopFlag()))

    obs_result: dict = {}

    def _run_obs():
        obs_result["value"] = arm.observe()

    t = threading.Thread(target=_run_obs)
    t.start()
    try:
        assert entered.wait(timeout=2.0)
        # While observe() holds _camera_lock, stream_jpeg() must yield immediately without colliding.
        assert arm.stream_jpeg() is None
        assert in_flight["max_concurrent"] == 1
    finally:
        release.set()
        t.join(timeout=2.0)

    state, images = obs_result["value"]
    assert "sensor_errors" not in state
    assert len(images) == 1 and images[0][1] == jpg
    # Once observe() completes, stream_jpeg() succeeds again.
    assert arm.stream_jpeg() == jpg


def test_builtin_sensor_jpeg_dual_camera_250_frames_zero_evictions():
    profile = SimpleNamespace(
        id="g1-dual-cam-b5",
        family="humanoid",
        configuration={
            "sensors": [
                {"name": "camera:head", "camera": "head_front"},
                {"name": "camera:ground", "camera": "ground_down"},
            ],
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
            },
        },
    )
    binding = SimpleNamespace(mode="sim", configuration={"scene_profile": "apt", "bus_url": "tcp://127.0.0.1:0"})
    rt = BuiltinRuntime(profile, binding)
    rt.stop = StopFlag()
    head_jpg = b"\xff\xd8\xff\xe0HEAD_JPEG\xff\xd9"
    ground_jpg = b"\xff\xd8\xff\xe0GROUND_JPEG\xff\xd9"
    observe_calls = []

    def _observe():
        observe_calls.append(1)
        return ({"t": 0.1}, [("camera:head", head_jpg), ("camera:ground", ground_jpg)])

    def _bus_sensor(cam_name: str):
        if cam_name == "head_front":
            return head_jpg, "image/jpeg"
        if cam_name == "ground_down":
            return ground_jpg, "image/jpeg"
        raise KeyError(cam_name)

    rt._impl = SimpleNamespace(
        name="humanoid-unitree-g1",
        family="humanoid",
        version="1",
        tools=lambda: [],
        observe=_observe,
        stream_jpeg=lambda: head_jpg,
        sensor_names=lambda: ["camera:head", "camera:ground"],
        _cam_map={"camera:head": "head_front", "camera:ground": "ground_down"},
        bus=SimpleNamespace(sensor=_bus_sensor),
        status=lambda: {"held": False, "stop_evidence": {"stop_confirmed": True}},
        held=False,
        close=lambda: None,
    )
    node = BodyNode(rt, guidance="g1", stop=rt.stop, armed=False)
    app = build_app(node, [])
    try:
        with TestClient(app) as client:
            health = client.get("/health").json()
            assert health["safe_sensor_jpeg"] is True
            state, _images = rt.observe()
            first_seq = state["frame_seq"]
            assert first_seq == 1
            assert len(observe_calls) == 1

            for i in range(250):
                cam = "camera:head" if i % 2 == 0 else "camera:ground"
                resp = client.get(f"/snapshots/{cam}")
                assert resp.status_code == 200
                expected = head_jpg if cam == "camera:head" else ground_jpg
                assert resp.content == expected

            assert len(observe_calls) == 1
            assert rt._frame_seq == 1
            assert len(rt._frames) == 1
            assert first_seq in rt._frames
            assert rt.supervise(first_seq)["ok"] is True
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 14. BodyNode.setpoint() hardening & acyclic lock-hierarchy regressions
# ---------------------------------------------------------------------------
def _make_setpoint_node_fixture(
    *,
    require_control: bool = False,
    setpoint_fn=None,
    preempt_fn=None,
    cancel_fn=None,
    hold_fn=None,
    exec_status_fn=None,
    status_fn=None,
):
    cancel_calls: list[str] = []
    preempt_calls: list[tuple[str, str]] = []
    hold_calls: list[str] = []
    seen_seqs: list[int] = []

    def _default_setpoint(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        seen_seqs.append(seq)
        return {"ok": True, "execution_id": execution_id, "seq": seq}

    def _default_preempt(*, mode="early_stop", reason="preempt"):
        preempt_calls.append((mode, reason))
        return {"ok": True, "stop_confirmed": True, "stop_evidence": {"stop_confirmed": True}}

    def _default_cancel(reason="cancelled"):
        cancel_calls.append(reason)
        return {"ok": True, "stop_confirmed": True}

    def _default_hold(reason="operator"):
        hold_calls.append(reason)
        impl.held = True
        return {"ok": True, "held": True, "stop_confirmed": True, "stop_evidence": {"stop_confirmed": True}}

    def _release():
        impl.held = False
        return {"ok": True, "held": False}

    impl = SimpleNamespace(
        name="fixture-sp-hardened",
        family="mobile_base",
        version="1.2.3",
        held=False,
        actions=lambda: [{"name": "stream_velocity", "kind": "primitive", "description": "s", "parameters": {}}],
        observe=lambda: ({}, []),
        invoke=lambda name, **kw: {"ok": True},
        setpoint=setpoint_fn or _default_setpoint,
        preempt=preempt_fn or _default_preempt,
        status=status_fn or (lambda: {"held": impl.held, "stop_evidence": {"stop_confirmed": True}}),
        stream_jpeg=lambda: None,
        sensor_names=lambda: [],
        config_options=lambda: [],
        set_option=lambda k, v: {"ok": True},
        hold=hold_fn or _default_hold,
        cancel_current=cancel_fn or _default_cancel,
        release=_release,
        execution_status=exec_status_fn or (lambda: {"running": False}),
        close=lambda: None,
    )
    node = BodyNode(impl, guidance="test", stop=StopFlag(), armed=True, require_control=require_control)
    return node, impl, {
        "cancel_calls": cancel_calls,
        "preempt_calls": preempt_calls,
        "hold_calls": hold_calls,
        "seen_seqs": seen_seqs,
    }


def test_body_node_setpoint_rejection_and_exception_preserve_active_seq_and_timer():
    mode_ref = {"behavior": "accept"}

    def _sp(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        if mode_ref["behavior"] == "reject":
            return {"ok": False, "message": "busy"}
        if mode_ref["behavior"] == "raise":
            raise RuntimeError("boom")
        return {"ok": True, "seq": seq}

    node, _impl, rec = _make_setpoint_node_fixture(setpoint_fn=_sp)
    try:
        code1, res1 = node.setpoint(execution_id="exec-1", seq=1, ttl_ms=160.0, target={"vx": 0.1})
        assert code1 == 200 and res1["ok"] is True
        assert node.setpoint_active() is True
        assert node._setpoint_seq["exec-1"] == 1

        # Rejecting seq=2 via {"ok": False} must leave seq=1 active and its timer running.
        mode_ref["behavior"] = "reject"
        code2, res2 = node.setpoint(execution_id="exec-1", seq=2, ttl_ms=160.0, target={"vx": 0.2})
        assert code2 == 409 and res2["ok"] is False
        assert node.setpoint_active() is True
        assert node._setpoint_seq["exec-1"] == 1
        assert node._setpoint_timer is not None

        # Retrying seq=2 succeeds cleanly once impl accepts.
        mode_ref["behavior"] = "accept"
        code2_ok, res2_ok = node.setpoint(execution_id="exec-1", seq=2, ttl_ms=160.0, target={"vx": 0.2})
        assert code2_ok == 200 and res2_ok["ok"] is True
        assert node._setpoint_seq["exec-1"] == 2

        # Raising in impl.setpoint on seq=3 must also preserve seq=2 and its deadman timer.
        mode_ref["behavior"] = "raise"
        code3, res3 = node.setpoint(execution_id="exec-1", seq=3, ttl_ms=160.0, target={"vx": 0.3})
        assert code3 == 409 and "boom" in res3["message"]
        assert node.setpoint_active() is True
        assert node._setpoint_seq["exec-1"] == 2
        assert rec["cancel_calls"] == []

        # Leaving seq=2 unretried lets its original deadman fire at ~160 ms.
        deadline = time.monotonic() + 1.0
        while "deadman_ttl_expired" not in rec["cancel_calls"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "deadman_ttl_expired" in rec["cancel_calls"]
        assert node.setpoint_active() is False
    finally:
        node.close_timers()


def test_body_node_setpoint_slow_impl_arms_deadman_ttl_after_return():
    def _slow_sp(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        time.sleep(0.22)
        return {"ok": True, "seq": seq}

    node, _impl, rec = _make_setpoint_node_fixture(setpoint_fn=_slow_sp)
    try:
        code, res = node.setpoint(execution_id="exec-slow", seq=1, ttl_ms=100.0, target={"vx": 0.2})
        assert code == 200 and res["ok"] is True
        # Deadman must NOT have fired during the 220 ms impl.setpoint() call.
        assert rec["cancel_calls"] == []
        assert node.setpoint_active() is True
        time.sleep(0.04)
        assert rec["cancel_calls"] == []
        assert node.setpoint_active() is True

        deadline = time.monotonic() + 0.5
        while "deadman_ttl_expired" not in rec["cancel_calls"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "deadman_ttl_expired" in rec["cancel_calls"]
        assert node.setpoint_active() is False
    finally:
        node.close_timers()


def test_body_node_setpoint_fences_deadman_cancel_and_preempt_while_in_flight():
    # Subtest A: deadman fires while seq=2 is blocked inside impl.setpoint().
    entered_a = threading.Event()
    release_a = threading.Event()

    def _sp_a(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        if seq == 2:
            entered_a.set()
            assert release_a.wait(timeout=2.0)
        return {"ok": True, "seq": seq}

    node_a, _impl_a, rec_a = _make_setpoint_node_fixture(setpoint_fn=_sp_a)
    try:
        assert node_a.setpoint(execution_id="exec-a", seq=1, ttl_ms=60.0, target={"vx": 0.1})[0] == 200
        res_a: dict = {}
        th_a = threading.Thread(
            target=lambda: res_a.update(
                {"out": node_a.setpoint(execution_id="exec-a", seq=2, ttl_ms=500.0, target={"vx": 0.2})}
            )
        )
        th_a.start()
        assert entered_a.wait(timeout=2.0)
        deadline = time.monotonic() + 1.0
        while "deadman_ttl_expired" not in rec_a["cancel_calls"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "deadman_ttl_expired" in rec_a["cancel_calls"]
        release_a.set()
        th_a.join(timeout=2.0)
        assert res_a["out"][0] == 409
        assert node_a.setpoint_active() is False
        assert node_a._setpoint_timer is None
        assert "setpoint_fenced" in rec_a["cancel_calls"]
    finally:
        release_a.set()
        node_a.close_timers()

    # Subtest B: preempt() during in-flight setpoint() with require_control=True.
    entered_b = threading.Event()
    release_b = threading.Event()

    def _sp_b(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        entered_b.set()
        assert release_b.wait(timeout=2.0)
        return {"ok": True, "seq": seq}

    node_b, _impl_b, rec_b = _make_setpoint_node_fixture(require_control=True, setpoint_fn=_sp_b)
    app_b = build_app(node_b, [])
    try:
        with TestClient(app_b) as client:
            claim = client.post(
                "/control/claim",
                json={
                    "token": "tok-b",
                    "owner": "agent-b",
                    "generation": 1,
                    "allowed_actions": ["stream_velocity"],
                    "max_runtime_s": 30.0,
                    "action_budget": 10,
                },
            )
            assert claim.status_code == 200 and claim.json()["ok"] is True

            with ThreadPoolExecutor(max_workers=2) as pool:
                sp_fut = pool.submit(
                    node_b.setpoint,
                    token="tok-b",
                    generation=1,
                    execution_id="exec-b",
                    seq=1,
                    ttl_ms=500.0,
                    target={"vx": 0.2},
                )
                assert entered_b.wait(timeout=2.0)
                pre_fut = pool.submit(
                    node_b.preempt,
                    mode="early_stop",
                    reason="test_preempt",
                    token="tok-b",
                    generation=1,
                    timeout_s=1.0,
                )
                time.sleep(0.05)
                release_b.set()
                pre_code, pre_res = pre_fut.result(timeout=2.0)
                sp_code, _sp_res = sp_fut.result(timeout=2.0)

            assert pre_code == 200 and pre_res["ok"] is True and pre_res["stop_confirmed"] is True
            assert sp_code == 409
            assert node_b.setpoint_active() is False
            assert ("early_stop", "setpoint_fenced") in rec_b["preempt_calls"]
            assert rec_b["cancel_calls"] == []
    finally:
        release_b.set()
        node_b.close_timers()

    # Subtest C: cancel() during in-flight setpoint() with require_control=False.
    entered_c = threading.Event()
    release_c = threading.Event()

    def _sp_c(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        entered_c.set()
        assert release_c.wait(timeout=2.0)
        return {"ok": True, "seq": seq}

    node_c, _impl_c, rec_c = _make_setpoint_node_fixture(require_control=False, setpoint_fn=_sp_c)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            sp_fut = pool.submit(
                node_c.setpoint,
                execution_id="exec-c",
                seq=1,
                ttl_ms=500.0,
                target={"vx": 0.2},
            )
            assert entered_c.wait(timeout=2.0)
            cancel_fut = pool.submit(node_c.cancel, "operator_stop")
            time.sleep(0.04)
            release_c.set()
            cancel_res = cancel_fut.result(timeout=2.0)
            sp_code, _sp_res = sp_fut.result(timeout=2.0)
        assert cancel_res["ok"] is True
        assert sp_code == 409
        assert node_c.setpoint_active() is False
        assert "setpoint_fenced" in rec_c["cancel_calls"]
    finally:
        release_c.set()
        node_c.close_timers()

    # Subtest D: wedged impl.setpoint() causes preempt() to escalate to hold() without resurrecting timer.
    entered_d = threading.Event()
    release_d = threading.Event()

    def _sp_d(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        entered_d.set()
        assert release_d.wait(timeout=2.0)
        return {"ok": True, "seq": seq}

    node_d, impl_d, rec_d = _make_setpoint_node_fixture(require_control=False, setpoint_fn=_sp_d)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            sp_fut = pool.submit(
                node_d.setpoint,
                execution_id="exec-d",
                seq=1,
                ttl_ms=500.0,
                target={"vx": 0.2},
            )
            assert entered_d.wait(timeout=2.0)
            pre_code, pre_res = node_d.preempt(mode="early_stop", reason="wedged", timeout_s=0.06)
            assert pre_code == 200
            assert pre_res["ok"] is False
            assert pre_res["escalated_to_hold"] is True
            assert pre_res["held"] is True
            assert impl_d.held is True
            assert "preempt_escalation" in rec_d["hold_calls"]

            release_d.set()
            sp_code, _sp_res = sp_fut.result(timeout=2.0)
        assert sp_code == 409
        assert node_d.setpoint_active() is False
        assert node_d._setpoint_timer is None
    finally:
        release_d.set()
        node_d.close_timers()


def test_body_node_setpoint_concurrent_calls_preserve_monotonic_order_and_preempt_drain():
    # Part 1: concurrent seq=2 (blocked) and seq=3 serialize cleanly in monotonic order.
    entered_2 = threading.Event()
    release_2 = threading.Event()
    seen_seqs: list[int] = []

    def _sp_order(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        seen_seqs.append(seq)
        if seq == 2:
            entered_2.set()
            assert release_2.wait(timeout=2.0)
        return {"ok": True, "seq": seq}

    node_ord, _impl_ord, _rec_ord = _make_setpoint_node_fixture(setpoint_fn=_sp_order)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f2 = pool.submit(node_ord.setpoint, execution_id="exec-ord", seq=2, ttl_ms=250.0, target={"vx": 0.1})
            assert entered_2.wait(timeout=2.0)
            f3 = pool.submit(node_ord.setpoint, execution_id="exec-ord", seq=3, ttl_ms=250.0, target={"vx": 0.2})
            time.sleep(0.03)
            release_2.set()
            c2, _ = f2.result(timeout=2.0)
            c3, _ = f3.result(timeout=2.0)
        assert (c2, c3) == (200, 200)
        assert seen_seqs == [2, 3]
        assert node_ord._setpoint_seq["exec-ord"] == 3
    finally:
        release_2.set()
        node_ord.close_timers()

    # Part 2: high-frequency setpoint() hammering cannot starve preempt() and lock ordering stays acyclic.
    impl_lock = threading.Lock()

    def _locked_sp(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        with impl_lock:
            time.sleep(0.002)
        return {"ok": True, "seq": seq}

    def _locked_exec_status():
        with impl_lock:
            return {"running": False}

    def _locked_status():
        with impl_lock:
            return {"held": False, "stop_evidence": {"stop_confirmed": True}}

    node_hf, _impl_hf, _rec_hf = _make_setpoint_node_fixture(
        setpoint_fn=_locked_sp,
        exec_status_fn=_locked_exec_status,
        status_fn=_locked_status,
    )
    app_hf = build_app(node_hf, [])
    stop_hammer = threading.Event()
    hammer_errors: list[BaseException] = []

    def _hammer_sp():
        seq = 1
        while not stop_hammer.is_set():
            try:
                node_hf.setpoint(execution_id="hf", seq=seq, ttl_ms=200.0, target={"vx": 0.1})
                seq += 1
            except BaseException as exc:
                hammer_errors.append(exc)
                return

    def _hammer_guard():
        while not stop_hammer.is_set():
            try:
                with impl_lock:
                    with node_hf.control_guard(None):
                        pass
                time.sleep(0.001)
            except BaseException as exc:
                hammer_errors.append(exc)
                return

    try:
        with TestClient(app_hf) as client:
            t_sp = threading.Thread(target=_hammer_sp, daemon=True)
            t_guard = threading.Thread(target=_hammer_guard, daemon=True)
            t_sp.start()
            t_guard.start()
            for i in range(5):
                time.sleep(0.03)
                t0 = time.monotonic()
                p_code, p_res = node_hf.preempt(mode="early_stop", reason=f"hf_{i}", timeout_s=1.0)
                elapsed = time.monotonic() - t0
                assert p_code == 200 and p_res["ok"] is True
                assert p_res["escalated_to_hold"] is False
                assert elapsed < 0.25
            stop_hammer.set()
            t_sp.join(timeout=2.0)
            t_guard.join(timeout=2.0)
            assert hammer_errors == []
            # Final preempt with hammer stopped leaves setpoint inactive, and /control/claim succeeds
            # without AB-BA lock inversion against impl_lock.
            final_code, final_res = node_hf.preempt(mode="early_stop", reason="hf_final", timeout_s=1.0)
            assert final_code == 200 and final_res["ok"] is True
            assert node_hf.setpoint_active() is False
            claim_res = client.post(
                "/control/claim",
                json={
                    "token": "tok-hf-final",
                    "owner": "agent-hf",
                    "generation": 1,
                    "allowed_actions": ["stream_velocity"],
                    "max_runtime_s": 10.0,
                    "action_budget": 10,
                },
            ).json()
            assert claim_res["ok"] is True
    finally:
        stop_hammer.set()
        node_hf.close_timers()


def _make_invoke_race_fixture(*, require_control: bool = False):
    cancel_calls: list[str] = []
    preempt_calls: list[tuple[str, str]] = []
    hold_calls: list[str] = []
    sp_entered = threading.Event()
    sp_release = threading.Event()
    inv_entered = threading.Event()
    inv_cancelled = threading.Event()

    def _setpoint(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        sp_entered.set()
        assert sp_release.wait(timeout=3.0)
        return {"ok": True, "execution_id": execution_id, "seq": seq}

    def _invoke(name, *, _progress=None, **kw):
        inv_entered.set()
        if inv_cancelled.wait(timeout=0.12):
            return {
                "ok": False,
                "execution_state": "stopped",
                "reason": "stopped",
                "stop_confirmed": False,
            }
        return {"ok": True, "execution_state": "completed", "action": name}

    def _preempt(*, mode="early_stop", reason="preempt"):
        preempt_calls.append((mode, reason))
        return {"ok": True, "stop_confirmed": True, "stop_evidence": {"stop_confirmed": True}}

    def _cancel(reason="cancelled"):
        cancel_calls.append(reason)
        if inv_entered.is_set():
            inv_cancelled.set()
        return {"ok": True, "stop_confirmed": True}

    def _hold(reason="operator"):
        hold_calls.append(reason)
        impl.held = True
        return {"ok": True, "held": True, "stop_confirmed": True, "stop_evidence": {"stop_confirmed": True}}

    def _release():
        impl.held = False
        return {"ok": True, "held": False}

    impl = SimpleNamespace(
        name="fixture-sp-race",
        family="mobile_base",
        version="1.2.3",
        held=False,
        actions=lambda: [
            {"name": "stream_velocity", "kind": "primitive", "description": "s", "parameters": {}},
            {"name": "drive_velocity", "kind": "primitive", "description": "d", "parameters": {}},
        ],
        observe=lambda: ({}, []),
        invoke=_invoke,
        setpoint=_setpoint,
        preempt=_preempt,
        status=lambda: {"held": impl.held, "stop_evidence": {"stop_confirmed": True}},
        stream_jpeg=lambda: None,
        sensor_names=lambda: [],
        config_options=lambda: [],
        set_option=lambda k, v: {"ok": True},
        hold=_hold,
        cancel_current=_cancel,
        release=_release,
        execution_status=lambda: {"running": False},
        close=lambda: None,
    )
    node = BodyNode(impl, guidance="test", stop=StopFlag(), armed=True, require_control=require_control)
    return node, impl, {
        "cancel_calls": cancel_calls,
        "preempt_calls": preempt_calls,
        "hold_calls": hold_calls,
        "sp_entered": sp_entered,
        "sp_release": sp_release,
        "inv_entered": inv_entered,
        "inv_cancelled": inv_cancelled,
    }


def test_body_node_setpoint_wedged_post_recovery_does_not_cancel_new_invoke():
    # Subtest A: preempt escalation -> hold() -> release() -> re-arm -> new invoke("drive_velocity").
    node_a, _impl_a, ev_a = _make_invoke_race_fixture(require_control=False)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            sp_fut = pool.submit(
                node_a.setpoint,
                execution_id="exec-a",
                seq=1,
                ttl_ms=500.0,
                target={"vx": 0.2},
            )
            assert ev_a["sp_entered"].wait(timeout=2.0)

            pre_code, pre_res = node_a.preempt(mode="early_stop", reason="wedged", timeout_s=0.05)
            assert pre_code == 200 and pre_res["escalated_to_hold"] is True
            assert "preempt_escalation" in ev_a["hold_calls"]

            assert node_a.release()["ok"] is True
            assert node_a.set_config("armed", "true")["armed"] is True
            ev_a["cancel_calls"].clear()

            inv_fut = pool.submit(node_a.invoke, "drive_velocity", vx=0.1)
            assert ev_a["inv_entered"].wait(timeout=2.0)
            ev_a["sp_release"].set()

            sp_code, _sp_res = sp_fut.result(timeout=2.0)
            inv_res = inv_fut.result(timeout=2.0)

        assert sp_code == 409
        assert "setpoint_fenced" not in ev_a["cancel_calls"]
        assert inv_res["ok"] is True
        assert inv_res["execution_state"] == "completed"
    finally:
        ev_a["sp_release"].set()
        node_a.close_timers()

    # Subtest B: disarm -> re-arm -> new invoke("drive_velocity") mid-flight.
    node_b, _impl_b, ev_b = _make_invoke_race_fixture(require_control=False)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            sp_fut = pool.submit(
                node_b.setpoint,
                execution_id="exec-b",
                seq=1,
                ttl_ms=500.0,
                target={"vx": 0.2},
            )
            assert ev_b["sp_entered"].wait(timeout=2.0)

            assert node_b.set_config("armed", "false")["armed"] is False
            assert ev_b["cancel_calls"] == ["disarmed"]
            assert node_b.set_config("armed", "true")["armed"] is True
            ev_b["cancel_calls"].clear()

            inv_fut = pool.submit(node_b.invoke, "drive_velocity", vx=0.1)
            assert ev_b["inv_entered"].wait(timeout=2.0)
            ev_b["sp_release"].set()

            sp_code, _sp_res = sp_fut.result(timeout=2.0)
            inv_res = inv_fut.result(timeout=2.0)

        assert sp_code == 409
        assert "setpoint_fenced" not in ev_b["cancel_calls"]
        assert inv_res["ok"] is True
        assert inv_res["execution_state"] == "completed"
    finally:
        ev_b["sp_release"].set()
        node_b.close_timers()

    # Subtest C: require_control=False -> /control/claim -> new invoke("drive_velocity") mid-flight.
    node_c, _impl_c, ev_c = _make_invoke_race_fixture(require_control=False)
    app_c = build_app(node_c, [])
    try:
        with TestClient(app_c) as client, ThreadPoolExecutor(max_workers=2) as pool:
            sp_fut = pool.submit(
                node_c.setpoint,
                execution_id="exec-c",
                seq=1,
                ttl_ms=500.0,
                target={"vx": 0.2},
            )
            assert ev_c["sp_entered"].wait(timeout=2.0)

            claim = client.post(
                "/control/claim",
                json={
                    "token": "tok-c",
                    "owner": "agent-c",
                    "generation": 1,
                    "allowed_actions": ["stream_velocity", "drive_velocity"],
                    "max_runtime_s": 10.0,
                    "action_budget": 5,
                },
            ).json()
            assert claim["ok"] is True

            inv_fut = pool.submit(node_c.invoke, "drive_velocity", vx=0.1)
            assert ev_c["inv_entered"].wait(timeout=2.0)
            ev_c["sp_release"].set()

            sp_code, _sp_res = sp_fut.result(timeout=2.0)
            inv_res = inv_fut.result(timeout=2.0)

        assert sp_code == 409
        assert "setpoint_fenced" not in ev_c["cancel_calls"]
        assert inv_res["ok"] is True
        assert inv_res["execution_state"] == "completed"
    finally:
        ev_c["sp_release"].set()
        node_c.close_timers()


def test_body_node_setpoint_budget_exhausted_or_disallowed_does_not_cancel_concurrent_invoke():
    # Subtest A: require_control=True, action_budget=1; concurrent invoke() consumes last budget.
    node_a, _impl_a, ev_a = _make_invoke_race_fixture(require_control=True)
    app_a = build_app(node_a, [])
    try:
        with TestClient(app_a) as client:
            claim = client.post(
                "/control/claim",
                json={
                    "token": "tok-budget",
                    "owner": "agent-budget",
                    "generation": 1,
                    "allowed_actions": ["stream_velocity", "drive_velocity"],
                    "max_runtime_s": 10.0,
                    "action_budget": 1,
                },
            ).json()
            assert claim["ok"] is True

            with ThreadPoolExecutor(max_workers=2) as pool:
                sp_fut = pool.submit(
                    node_a.setpoint,
                    token="tok-budget",
                    generation=1,
                    execution_id="exec-budget",
                    seq=1,
                    ttl_ms=500.0,
                    target={"vx": 0.2},
                    action="stream_velocity",
                )
                assert ev_a["sp_entered"].wait(timeout=2.0)

                inv_fut = pool.submit(node_a.invoke, "drive_velocity", _nerv_control="tok-budget", vx=0.1)
                assert ev_a["inv_entered"].wait(timeout=2.0)
                ev_a["sp_release"].set()

                sp_code, sp_res = sp_fut.result(timeout=2.0)
                inv_res = inv_fut.result(timeout=2.0)

            assert sp_code == 409
            assert sp_res["ok"] is False
            assert sp_res["message"] == "control action budget exhausted"
            assert "setpoint_fenced" not in ev_a["cancel_calls"]
            assert ev_a["preempt_calls"] == []
            assert inv_res["ok"] is True
            assert inv_res["execution_state"] == "completed"
    finally:
        ev_a["sp_release"].set()
        node_a.close_timers()

    # Subtest B: action disallowed mid-flight returns 409 without calling cancel_current("setpoint_fenced").
    node_b, _impl_b, ev_b = _make_invoke_race_fixture(require_control=True)
    app_b = build_app(node_b, [])
    try:
        with TestClient(app_b) as client:
            claim = client.post(
                "/control/claim",
                json={
                    "token": "tok-scheme",
                    "owner": "agent-scheme",
                    "generation": 1,
                    "allowed_actions": ["stream_velocity", "drive_velocity"],
                    "max_runtime_s": 10.0,
                    "action_budget": 4,
                },
            ).json()
            assert claim["ok"] is True

            with ThreadPoolExecutor(max_workers=2) as pool:
                sp_fut = pool.submit(
                    node_b.setpoint,
                    token="tok-scheme",
                    generation=1,
                    execution_id="exec-scheme",
                    seq=1,
                    ttl_ms=500.0,
                    target={"vx": 0.2},
                    action="stream_velocity",
                )
                assert ev_b["sp_entered"].wait(timeout=2.0)

                inv_fut = pool.submit(node_b.invoke, "drive_velocity", _nerv_control="tok-scheme", vx=0.1)
                assert ev_b["inv_entered"].wait(timeout=2.0)
                with node_b._control_lock:
                    node_b._allowed_actions = frozenset(["drive_velocity"])
                ev_b["sp_release"].set()

                sp_code, sp_res = sp_fut.result(timeout=2.0)
                inv_res = inv_fut.result(timeout=2.0)

            assert sp_code == 409
            assert sp_res["ok"] is False
            assert sp_res["message"] == "action not permitted by active control scheme"
            assert "setpoint_fenced" not in ev_b["cancel_calls"]
            assert ev_b["preempt_calls"] == []
            assert inv_res["ok"] is True
            assert inv_res["execution_state"] == "completed"
    finally:
        ev_b["sp_release"].set()
        node_b.close_timers()


def test_body_node_setpoint_wedged_post_cancel_or_deadman_does_not_cancel_new_invoke():
    # Subtest A: cancel() -> new invoke("drive_velocity") under require_control=False.
    node_a, _impl_a, ev_a = _make_invoke_race_fixture(require_control=False)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            sp_fut = pool.submit(
                node_a.setpoint,
                execution_id="exec-cancel-inv",
                seq=1,
                ttl_ms=500.0,
                target={"vx": 0.2},
            )
            assert ev_a["sp_entered"].wait(timeout=2.0)

            cancel_res = node_a.cancel("operator_stop")
            assert cancel_res["ok"] is True
            ev_a["cancel_calls"].clear()

            inv_fut = pool.submit(node_a.invoke, "drive_velocity", vx=0.1)
            assert ev_a["inv_entered"].wait(timeout=2.0)
            ev_a["sp_release"].set()

            sp_code, _sp_res = sp_fut.result(timeout=2.0)
            inv_res = inv_fut.result(timeout=2.0)

        assert sp_code == 409
        assert "setpoint_fenced" not in ev_a["cancel_calls"]
        assert inv_res["ok"] is True
        assert inv_res["execution_state"] == "completed"
    finally:
        ev_a["sp_release"].set()
        node_a.close_timers()

    # Subtest B: deadman_ttl_expired -> new invoke("drive_velocity") under require_control=False.
    node_b, impl_b, ev_b = _make_invoke_race_fixture(require_control=False)
    orig_sp_b = impl_b.setpoint

    def _sp_seq2_blocks(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        if seq == 1:
            return {"ok": True, "execution_id": execution_id, "seq": seq}
        return orig_sp_b(
            execution_id=execution_id,
            seq=seq,
            ttl_ms=ttl_ms,
            target=target,
            latest_frame_seq=latest_frame_seq,
        )

    impl_b.setpoint = _sp_seq2_blocks
    try:
        assert node_b.setpoint(execution_id="exec-dm-inv", seq=1, ttl_ms=60.0, target={"vx": 0.1})[0] == 200
        with ThreadPoolExecutor(max_workers=2) as pool:
            sp_fut = pool.submit(
                node_b.setpoint,
                execution_id="exec-dm-inv",
                seq=2,
                ttl_ms=500.0,
                target={"vx": 0.2},
            )
            assert ev_b["sp_entered"].wait(timeout=2.0)

            deadline = time.monotonic() + 2.0
            while ("deadman_ttl_expired" not in ev_b["cancel_calls"] or node_b._stopping) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert "deadman_ttl_expired" in ev_b["cancel_calls"]
            assert node_b._stopping is False
            ev_b["cancel_calls"].clear()

            inv_fut = pool.submit(node_b.invoke, "drive_velocity", vx=0.1)
            assert ev_b["inv_entered"].wait(timeout=2.0)
            ev_b["sp_release"].set()

            sp_code, _sp_res = sp_fut.result(timeout=2.0)
            inv_res = inv_fut.result(timeout=2.0)

        assert sp_code == 409
        assert "setpoint_fenced" not in ev_b["cancel_calls"]
        assert inv_res["ok"] is True
        assert inv_res["execution_state"] == "completed"
    finally:
        ev_b["sp_release"].set()
        node_b.close_timers()


def test_body_node_release_drains_will_fence_preempt_and_prevents_stale_rehold():
    from nerv_runtime_sdk.control import DispatchAuthority

    # Subtest A: preempt() escalates to hold() while Phase 3 will_fence_preempt is in-flight;
    # node.release() must drain Phase 3 before releasing and never be re-latched by stale hold().
    dispatch_a = DispatchAuthority()
    dispatch_a.enable(True)
    hold_calls_a: list[str] = []
    sp_entered_a = threading.Event()
    sp_release_a = threading.Event()
    pre_entered_a = threading.Event()
    pre_release_a = threading.Event()
    fence_entered_a = threading.Event()
    fence_release_a = threading.Event()

    def _sp_a(*, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
        sp_entered_a.set()
        assert sp_release_a.wait(timeout=3.0)
        return {"ok": True, "execution_id": execution_id, "seq": seq}

    def _preempt_a(*, mode="early_stop", reason="preempt"):
        if reason == "setpoint_fenced":
            fence_entered_a.set()
            assert fence_release_a.wait(timeout=3.0)
            return {"ok": False, "held": dispatch_a.held, "message": "Runtime is held"}
        pre_entered_a.set()
        assert pre_release_a.wait(timeout=3.0)
        return {"ok": False, "safety_breach": True, "message": "breach"}

    def _hold_a(reason="operator"):
        hold_calls_a.append(reason)
        dispatch_a.revoke(hold=True)
        return {"ok": True, "held": True, "stop_confirmed": True, "stop_evidence": {"stop_confirmed": True}}

    def _release_a():
        dispatch_a.release()
        return {"ok": True, "held": False, "message": "Hold released"}

    def _set_armed_a(enabled: bool):
        dispatch_a.enable(enabled)

    class _ReleaseFenceImpl:
        name = "fixture-release-fence"
        family = "mobile_base"
        version = "1.2.3"

        @property
        def held(self):
            return dispatch_a.held

        def actions(self):
            return [{"name": "stream_velocity", "kind": "primitive", "description": "s", "parameters": {}}]

        def observe(self):
            return {}, []

        def invoke(self, name, *, _progress=None, **kw):
            return {"ok": True}

        setpoint = staticmethod(_sp_a)
        preempt = staticmethod(_preempt_a)

        def status(self):
            return {"held": dispatch_a.held, "stop_evidence": {"stop_confirmed": True}}

        def stream_jpeg(self):
            return None

        def sensor_names(self):
            return []

        def config_options(self):
            return []

        def set_option(self, k, v):
            return {"ok": True}

        set_armed = staticmethod(_set_armed_a)
        hold = staticmethod(_hold_a)

        def cancel_current(self, reason="cancelled"):
            return {"ok": True, "stop_confirmed": True}

        release = staticmethod(_release_a)

        def execution_status(self):
            return {"running": False}

        def close(self):
            return None

    impl_a = _ReleaseFenceImpl()
    node_a = BodyNode(impl_a, guidance="test", stop=StopFlag(), armed=True, require_control=False)
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            sp_fut = pool.submit(
                node_a.setpoint,
                execution_id="exec-rel",
                seq=1,
                ttl_ms=500.0,
                target={"vx": 0.2},
            )
            assert sp_entered_a.wait(timeout=2.0)

            pre_fut = pool.submit(node_a.preempt, mode="early_stop", reason="op_preempt", timeout_s=1.0)
            assert pre_entered_a.wait(timeout=2.0)

            # Release Phase 2 setpoint so it enters Phase 3 will_fence_preempt before hold() runs.
            sp_release_a.set()
            assert fence_entered_a.wait(timeout=2.0)

            # Now let preempt() escalate to hold() while will_fence_preempt is in-flight.
            pre_release_a.set()
            pre_code, pre_res = pre_fut.result(timeout=2.0)
            assert pre_code == 200 and pre_res["escalated_to_hold"] is True
            assert impl_a.held is True

            # Call node.release() while will_fence_preempt is about to return ok=False, held=True.
            rel_fut = pool.submit(node_a.release)
            time.sleep(0.05)
            fence_release_a.set()

            rel_res = rel_fut.result(timeout=2.0)
            sp_code, _sp_res = sp_fut.result(timeout=2.0)

        assert sp_code == 409
        assert rel_res["ok"] is True
        assert rel_res["held"] is False
        assert impl_a.held is False
        arm_res = node_a.set_config("armed", "true")
        assert arm_res["ok"] is True and arm_res["armed"] is True
        assert hold_calls_a == ["preempt_escalation"]
    finally:
        sp_release_a.set()
        pre_release_a.set()
        fence_release_a.set()
        node_a.close_timers()

    # Subtest B: legitimate will_fence_preempt safety breach without prior hold() still escalates.
    node_b, impl_b, ev_b = _make_invoke_race_fixture(require_control=False)
    pre_entered_b = threading.Event()
    pre_release_b = threading.Event()

    def _preempt_b(*, mode="early_stop", reason="preempt"):
        ev_b["preempt_calls"].append((mode, reason))
        if reason == "setpoint_fenced":
            return {"ok": False, "safety_breach": True, "message": "fenced breach"}
        pre_entered_b.set()
        assert pre_release_b.wait(timeout=3.0)
        return {"ok": True, "stop_confirmed": True, "stop_evidence": {"stop_confirmed": True}}

    impl_b.preempt = _preempt_b
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            sp_fut = pool.submit(
                node_b.setpoint,
                execution_id="exec-breach",
                seq=1,
                ttl_ms=500.0,
                target={"vx": 0.2},
            )
            assert ev_b["sp_entered"].wait(timeout=2.0)
            pre_fut = pool.submit(node_b.preempt, mode="early_stop", reason="op_preempt", timeout_s=1.0)
            assert pre_entered_b.wait(timeout=2.0)
            ev_b["sp_release"].set()
            sp_code, _sp_res = sp_fut.result(timeout=2.0)
            pre_release_b.set()
            pre_code, pre_res = pre_fut.result(timeout=2.0)
        assert sp_code == 409
        assert "preempt_escalation" in ev_b["hold_calls"]
        assert impl_b.held is True
        assert pre_code == 200 and pre_res["escalated_to_hold"] is True and pre_res["held"] is True
    finally:
        ev_b["sp_release"].set()
        pre_release_b.set()
        node_b.close_timers()




