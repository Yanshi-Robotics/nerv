"""Dual-plane authenticated loopback endpoints: Streamable HTTP MCP + binary WebSockets."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import math
import re
import secrets
import struct
import threading
import time
from urllib.parse import urlsplit
import uuid

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from jsonschema import validate
from jsonschema.exceptions import ValidationError

from .. import __version__, config
from ..brain_core.core import OPERATIONS
from ..brain_core.discovery import DISCOVERY_OPERATIONS
from .mcp_host import content_blocks
from .project_api import services

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"})
_MOTION_URI_RE = re.compile(r"^nerv://projects/([A-Za-z0-9_-]+)/motion$")


def _host_without_port(raw_host: str) -> str:
    value = raw_host.strip()
    if value.startswith("["):
        end = value.find("]")
        return value[1:end].lower() if end != -1 else value.lower()
    if value.count(":") > 1:
        return value.lower()
    return value.split(":", 1)[0].lower()


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower()
    return h in _LOOPBACK_HOSTS or h.startswith("127.")


def is_loopback_request(conn: Request | WebSocket) -> bool:
    client_host = (conn.client.host if conn.client else "") or ""
    is_testclient = client_host == "testclient"
    if not (is_testclient or _is_loopback_host(client_host)):
        return False

    forwarded = conn.headers.get("x-forwarded-for")
    if forwarded:
        for hop in forwarded.split(","):
            if not _is_loopback_host(hop):
                return False

    origin = conn.headers.get("origin")
    if origin:
        parsed_origin = urlsplit(origin)
        if not parsed_origin.hostname or not _is_loopback_host(parsed_origin.hostname):
            return False

    host_hdr = conn.headers.get("host")
    if host_hdr:
        host_name = _host_without_port(host_hdr)
        if not (_is_loopback_host(host_name) or (host_name == "testserver" and is_testclient)):
            return False

    return True


def _bearer_token(headers) -> str | None:
    auth = headers.get("authorization") or ""
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:].strip()
    return token or None


def _compute_motion_snapshot(hub, core, projects, pid: str) -> dict:
    control = core.control(pid)
    active = projects.active_run(pid)
    phase = "idle"
    held = False
    task_status = None
    task_id = None
    running = False
    if active and active.get("session_id"):
        sid = active["session_id"]
        phase = hub.tasks.motion_phase(sid)
        task = hub.tasks.active_task_header(sid) or {}
        task_status = task.get("status")
        task_id = task.get("task_id")
        try:
            session = hub.store.get(sid)
        except KeyError:
            session = None
        robot = hub.body_client(session.body) if session and session.body else None
        if robot is not None:
            try:
                health = robot.health() or {}
                held = bool(health.get("held", False))
            except Exception:
                held = False
    return {
        "uri": f"nerv://projects/{pid}/motion",
        "motion_phase": phase,
        "state": {
            "project_id": pid,
            "control_generation": control.get("control_generation", 0),
            "accepting": bool(control.get("accepting", False)),
            "held": held,
            "task_id": task_id,
            "task_status": task_status,
            "running": running or phase in ("moving", "decelerating"),
        },
    }


@dataclass
class _McpHttpSession:
    session_id: str
    client_id: str
    token: str
    brain_id: str | None = None
    transport_id: str | None = None
    subscriptions: set[str] = field(default_factory=set)
    last_snapshots: dict[str, dict] = field(default_factory=dict)
    queues: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = field(default_factory=set)
    closed: bool = False
    lock: threading.RLock = field(default_factory=threading.RLock)


class _McpHttpRegistry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, _McpHttpSession] = {}

    def create(self, client_id: str, token: str) -> _McpHttpSession:
        sid = "mcp_" + uuid.uuid4().hex
        sess = _McpHttpSession(session_id=sid, client_id=client_id, token=token)
        with self._lock:
            self._sessions[sid] = sess
        return sess

    def get(self, sid: str | None) -> _McpHttpSession | None:
        if not sid:
            return None
        with self._lock:
            sess = self._sessions.get(sid)
            return None if (sess is None or sess.closed) else sess

    def remove(self, sid: str | None) -> _McpHttpSession | None:
        if not sid:
            return None
        with self._lock:
            sess = self._sessions.pop(sid, None)
        if sess is not None:
            self._close_session(sess)
        return sess

    @staticmethod
    def _close_session(sess: _McpHttpSession) -> None:
        with sess.lock:
            sess.closed = True
            queues = list(sess.queues)
        for loop, q in queues:
            try:
                loop.call_soon_threadsafe(q.put_nowait, None)
            except Exception:
                pass

    def publish_motion_update(self, hub, core, projects, pid: str) -> None:
        uri = f"nerv://projects/{pid}/motion"
        with self._lock:
            sessions = list(self._sessions.values())
        if not sessions:
            return
        snap = _compute_motion_snapshot(hub, core, projects, pid)
        for sess in sessions:
            if sess.closed:
                continue
            with sess.lock:
                if uri not in sess.subscriptions:
                    continue
                if sess.last_snapshots.get(uri) == snap:
                    continue
                sess.last_snapshots[uri] = snap
                queues = list(sess.queues)
            msg = {
                "jsonrpc": "2.0",
                "method": "notifications/resources/updated",
                "params": {
                    "uri": uri,
                    "motion_phase": snap["motion_phase"],
                    "state": snap["state"],
                },
            }
            for loop, q in queues:
                try:
                    loop.call_soon_threadsafe(q.put_nowait, msg)
                except Exception:
                    pass

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            self._close_session(sess)


_registry = _McpHttpRegistry()


def shutdown_all() -> None:
    _registry.close_all()


def _jsonrpc_error(req_id, code: int, message: str, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
    )


def _tool_schemas(ops: dict) -> list[dict]:
    return [
        {"name": name, "description": desc, "inputSchema": schema}
        for name, (desc, schema) in ops.items()
    ]


def register_routes(app: FastAPI, get_hub, shutdown_event: threading.Event) -> None:
    def _authenticate_http(request: Request):
        if not is_loopback_request(request):
            raise HTTPException(403, "Loopback transport required")
        token = _bearer_token(request.headers)
        if not token:
            raise HTTPException(401, "Agent pairing is required")
        instance = getattr(request.app.state, "agent_host_instance", None)
        supplied = request.headers.get("x-nerv-host-instance", "")
        if instance and supplied and not secrets.compare_digest(instance, supplied):
            raise HTTPException(409, "Host instance changed; reconnect the MCP client")
        hub = get_hub()
        projects, core = services(hub)
        try:
            record = core._authenticate(token)
        except PermissionError as err:
            raise HTTPException(403, "Invalid or revoked Agent credential") from err
        return hub, projects, core, record, token

    @app.api_route("/api/agent/mcp", methods=["GET", "POST", "DELETE"])
    async def agent_mcp(request: Request):
        if shutdown_event.is_set():
            raise HTTPException(503, "NERV is shutting down")
        hub, projects, core, record, token = _authenticate_http(request)
        sid_hdr = request.headers.get("mcp-session-id")

        if request.method == "DELETE":
            sess = _registry.remove(sid_hdr)
            if sess is not None and sess.client_id == record["id"] and sess.brain_id and sess.transport_id:
                try:
                    await asyncio.to_thread(
                        core.transport,
                        token,
                        "disconnect",
                        brain_id=sess.brain_id,
                        transport_id=sess.transport_id,
                    )
                except Exception:
                    pass
            return Response(status_code=204)

        if request.method == "GET":
            sess = _registry.get(sid_hdr)
            if sess is None or sess.client_id != record["id"]:
                raise HTTPException(404, "Unknown MCP session")
            if sess.brain_id and sess.transport_id:
                await asyncio.to_thread(core.refresh_transport, sess.brain_id, record["id"], sess.transport_id)

            loop = asyncio.get_running_loop()
            q: asyncio.Queue = asyncio.Queue()
            entry = (loop, q)
            with sess.lock:
                sess.queues.add(entry)
                sub_uris = list(sess.subscriptions)

            async def _sse_gen():
                last_refresh = time.monotonic()
                try:
                    # Emit initial state for any already-subscribed URIs if not sent yet.
                    for uri in sub_uris:
                        m = _MOTION_URI_RE.match(uri)
                        if not m:
                            continue
                        pid = m.group(1)
                        snap = await asyncio.to_thread(_compute_motion_snapshot, hub, core, projects, pid)
                        with sess.lock:
                            prev = sess.last_snapshots.get(uri)
                            if prev != snap:
                                sess.last_snapshots[uri] = snap
                                msg = {
                                    "jsonrpc": "2.0",
                                    "method": "notifications/resources/updated",
                                    "params": {
                                        "uri": uri,
                                        "motion_phase": snap["motion_phase"],
                                        "state": snap["state"],
                                    },
                                }
                                yield f"event: message\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"

                    while not shutdown_event.is_set() and not sess.closed:
                        if await request.is_disconnected():
                            break
                        try:
                            item = await asyncio.wait_for(q.get(), timeout=0.05)
                            if item is None:
                                break
                            yield f"event: message\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
                        except asyncio.TimeoutError:
                            pass

                        # Poll subscribed motion resources for transitions.
                        with sess.lock:
                            uris_now = list(sess.subscriptions)
                        for uri in uris_now:
                            m = _MOTION_URI_RE.match(uri)
                            if not m:
                                continue
                            pid = m.group(1)
                            snap = await asyncio.to_thread(_compute_motion_snapshot, hub, core, projects, pid)
                            with sess.lock:
                                if sess.last_snapshots.get(uri) != snap:
                                    sess.last_snapshots[uri] = snap
                                    msg = {
                                        "jsonrpc": "2.0",
                                        "method": "notifications/resources/updated",
                                        "params": {
                                            "uri": uri,
                                            "motion_phase": snap["motion_phase"],
                                            "state": snap["state"],
                                        },
                                    }
                                    yield f"event: message\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"

                        now = time.monotonic()
                        if sess.brain_id and sess.transport_id and (now - last_refresh) >= min(5.0, config.NODE_LIVENESS_TIMEOUT / 3.0):
                            await asyncio.to_thread(core.refresh_transport, sess.brain_id, record["id"], sess.transport_id)
                            last_refresh = now
                finally:
                    with sess.lock:
                        sess.queues.discard(entry)

            return StreamingResponse(
                _sse_gen(),
                media_type="text/event-stream",
                headers={"Mcp-Session-Id": sess.session_id, "Cache-Control": "no-cache"},
            )

        # POST JSON-RPC
        try:
            body = await request.json()
        except Exception:
            return _jsonrpc_error(None, -32700, "Parse error", status_code=400)
        if not isinstance(body, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request", status_code=400)

        method = body.get("method")
        req_id = body.get("id")
        params = body.get("params") if isinstance(body.get("params"), dict) else {}

        if method == "initialize":
            sess = _registry.create(record["id"], token)
            return JSONResponse(
                status_code=200,
                headers={"Mcp-Session-Id": sess.session_id},
                content={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {
                            "tools": {"listChanged": True},
                            "resources": {"subscribe": True, "listChanged": False},
                        },
                        "serverInfo": {"name": "nerv-host", "version": __version__},
                    },
                },
            )

        sess = _registry.get(sid_hdr)
        if sess is None:
            # Allow stateless direct calls if Mcp-Session-Id omitted only? No: if header provided and invalid -> 404.
            if sid_hdr:
                raise HTTPException(404, "Unknown MCP session")
            sess = _registry.create(record["id"], token)
        elif sess.client_id != record["id"]:
            raise HTTPException(403, "MCP session does not belong to credential")

        if sess.brain_id and sess.transport_id:
            await asyncio.to_thread(core.refresh_transport, sess.brain_id, record["id"], sess.transport_id)

        if method == "notifications/initialized" or req_id is None:
            return Response(status_code=202, headers={"Mcp-Session-Id": sess.session_id})

        if method == "ping":
            return JSONResponse(
                content={"jsonrpc": "2.0", "id": req_id, "result": {}},
                headers={"Mcp-Session-Id": sess.session_id},
            )

        if method == "tools/list":
            if sess.brain_id or not record.get("world_grants"):
                ops = OPERATIONS
            else:
                ops = DISCOVERY_OPERATIONS
            return JSONResponse(
                content={"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tool_schemas(ops)}},
                headers={"Mcp-Session-Id": sess.session_id},
            )

        if method == "tools/call":
            op_name = str(params.get("name") or "")
            raw_args = params.get("arguments")
            if raw_args is not None and not isinstance(raw_args, dict):
                return _jsonrpc_error(req_id, -32602, "Tool arguments must be an object")
            op_args = dict(raw_args or {})
            allowed_ops = OPERATIONS if (sess.brain_id or not record.get("world_grants")) else DISCOVERY_OPERATIONS
            if op_name not in allowed_ops and op_name not in DISCOVERY_OPERATIONS:
                return JSONResponse(
                    headers={"Mcp-Session-Id": sess.session_id},
                    content={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"Unknown operation: {op_name}"}],
                            "isError": True,
                        },
                    },
                )
            schema = allowed_ops.get(op_name, DISCOVERY_OPERATIONS.get(op_name))[1]
            try:
                validate(op_args, schema)
                result = await asyncio.to_thread(
                    core.invoke,
                    token,
                    op_name,
                    op_args,
                    brain_id=sess.brain_id,
                    transport_id=sess.transport_id,
                )
                if op_name == "brain_attach" and isinstance(result, dict) and result.get("brain_instance_id"):
                    sess.brain_id = result["brain_instance_id"]
                    tr = await asyncio.to_thread(core.transport, token, "connect", brain_id=sess.brain_id)
                    sess.transport_id = tr["transport_id"]
                if op_name in ("action", "action_preempt", "task_start", "task_cancel", "run_end") and op_args.get("project_id"):
                    _registry.publish_motion_update(hub, core, projects, str(op_args["project_id"]))
                blocks = [b.model_dump(exclude_none=True) for b in content_blocks(result)]
                return JSONResponse(
                    headers={"Mcp-Session-Id": sess.session_id},
                    content={"jsonrpc": "2.0", "id": req_id, "result": {"content": blocks, "isError": False}},
                )
            except (ValidationError, ValueError, PermissionError, KeyError, RuntimeError) as err:
                msg = getattr(err, "message", None) or str(err)
                return JSONResponse(
                    headers={"Mcp-Session-Id": sess.session_id},
                    content={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": str(msg)}], "isError": True},
                    },
                )

        if method == "resources/list":
            resources = [
                {
                    "uri": f"nerv://projects/{pid}/motion",
                    "name": f"motion:{pid}",
                    "mimeType": "application/json",
                    "description": "Live robot motion phase and control state for project.",
                }
                for pid in record["projects"]
            ]
            return JSONResponse(
                headers={"Mcp-Session-Id": sess.session_id},
                content={"jsonrpc": "2.0", "id": req_id, "result": {"resources": resources}},
            )

        if method == "resources/read":
            uri = str(params.get("uri") or "")
            m = _MOTION_URI_RE.match(uri)
            if not m or m.group(1) not in record["projects"]:
                return _jsonrpc_error(req_id, -32602, "Unknown or unauthorized resource URI")
            snap = await asyncio.to_thread(_compute_motion_snapshot, hub, core, projects, m.group(1))
            return JSONResponse(
                headers={"Mcp-Session-Id": sess.session_id},
                content={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": [
                            {
                                "uri": uri,
                                "mimeType": "application/json",
                                "text": json.dumps(snap, ensure_ascii=False),
                            }
                        ]
                    },
                },
            )

        if method == "resources/subscribe":
            uri = str(params.get("uri") or "")
            m = _MOTION_URI_RE.match(uri)
            if not m or m.group(1) not in record["projects"]:
                return _jsonrpc_error(req_id, -32602, "Unknown or unauthorized resource URI")
            pid = m.group(1)
            snap = await asyncio.to_thread(_compute_motion_snapshot, hub, core, projects, pid)
            with sess.lock:
                sess.subscriptions.add(uri)
                sess.last_snapshots[uri] = snap
            return JSONResponse(
                headers={"Mcp-Session-Id": sess.session_id},
                content={"jsonrpc": "2.0", "id": req_id, "result": {"subscribed": uri}},
            )

        if method == "resources/unsubscribe":
            uri = str(params.get("uri") or "")
            with sess.lock:
                sess.subscriptions.discard(uri)
                sess.last_snapshots.pop(uri, None)
            return JSONResponse(
                headers={"Mcp-Session-Id": sess.session_id},
                content={"jsonrpc": "2.0", "id": req_id, "result": {"unsubscribed": uri}},
            )

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    @app.websocket("/api/agent/stream/{project_id}")
    async def ws_agent_stream(websocket: WebSocket, project_id: str):
        if shutdown_event.is_set() or not is_loopback_request(websocket):
            await websocket.close(code=1008)
            return
        token = _bearer_token(websocket.headers)
        if not token:
            await websocket.close(code=1008)
            return
        hub = get_hub()
        projects, core = services(hub)
        try:
            record = await asyncio.to_thread(core._authenticate, token)
            if project_id not in record["projects"] or "observe" not in record["permissions"]:
                raise PermissionError("Unauthorized project stream")
        except Exception:
            await websocket.close(code=1008)
            return

        fps_raw = websocket.query_params.get("fps")
        try:
            fps = float(fps_raw) if fps_raw is not None else 12.0
        except ValueError:
            fps = 12.0
        if not math.isfinite(fps):
            fps = 12.0
        fps = max(2.0, min(30.0, fps))
        period_s = 1.0 / fps

        await websocket.accept()
        seq = 0
        try:
            while not shutdown_event.is_set():
                started = time.perf_counter()
                try:
                    session = await asyncio.to_thread(projects.require_session, project_id)
                except Exception:
                    await websocket.close(code=1008)
                    return
                robot = await asyncio.to_thread(hub.body_client, session.body)
                if robot is None:
                    await asyncio.sleep(period_s)
                    continue

                health = await asyncio.to_thread(lambda: robot.health() or {})
                safe_sensor = health.get("safe_sensor_jpeg") is True
                jpg: bytes | None = None
                cam_name = "camera:preview"

                # B5 strict guard: never call sensor_jpeg / /snapshots/{sensor_id} unless runtime
                # explicitly advertises safe_sensor_jpeg=True (never True on BuiltinRuntime).
                if safe_sensor and hasattr(robot, "sensor_jpeg"):
                    sensors = health.get("supervision_sensors") or []
                    if sensors:
                        cam_name = str(sensors[0])
                        jpg = await asyncio.to_thread(robot.sensor_jpeg, cam_name)
                if jpg is None:
                    if hasattr(robot, "snapshot"):
                        jpg = await asyncio.to_thread(robot.snapshot)
                    elif hasattr(robot, "stream_jpeg"):
                        jpg = await asyncio.to_thread(robot.stream_jpeg)

                if jpg:
                    seq += 1
                    ctrl = await asyncio.to_thread(core.control, project_id)
                    phase = await asyncio.to_thread(hub.tasks.motion_phase, session.id)
                    header = {
                        "seq": seq,
                        "is_preview": True,
                        "sim_time": float(time.monotonic()),
                        "motion_phase": phase,
                        "state": {
                            "control_generation": ctrl.get("control_generation", 0),
                            "held": bool(health.get("held", False)),
                        },
                        "camera": cam_name,
                        "mimeType": "image/jpeg",
                    }
                    hdr_bytes = json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                    await websocket.send_bytes(struct.pack("!I", len(hdr_bytes)) + hdr_bytes + bytes(jpg))

                remaining = period_s - (time.perf_counter() - started)
                if remaining > 0:
                    await asyncio.sleep(remaining)
        except WebSocketDisconnect:
            return
        except Exception:
            try:
                await websocket.close(code=1011)
            except Exception:
                pass

    @app.websocket("/api/agent/setpoint/{project_id}")
    async def ws_agent_setpoint(websocket: WebSocket, project_id: str):
        if shutdown_event.is_set() or not is_loopback_request(websocket):
            await websocket.close(code=1008)
            return
        token = _bearer_token(websocket.headers)
        if not token:
            await websocket.close(code=1008)
            return
        hub = get_hub()
        projects, core = services(hub)
        try:
            record = await asyncio.to_thread(core._authenticate, token)
            if project_id not in record["projects"] or "control" not in record["permissions"]:
                raise PermissionError("Unauthorized project setpoint")
            await asyncio.to_thread(core._owns, record, project_id)
        except Exception:
            await websocket.close(code=1008)
            return

        await websocket.accept()
        ws_seq_by_exec: dict[tuple[int, str], int] = {}
        try:
            while not shutdown_event.is_set():
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    return
                raw = msg.get("bytes")
                if raw is None:
                    raw_text = msg.get("text")
                    if raw_text is None:
                        continue
                    raw = raw_text
                try:
                    payload = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
                except Exception:
                    await websocket.send_json({"ok": False, "error": "invalid_json"})
                    continue
                if not isinstance(payload, dict):
                    await websocket.send_json({"ok": False, "error": "invalid_payload"})
                    continue

                try:
                    record = await asyncio.to_thread(core._authenticate, token)
                    await asyncio.to_thread(core._owns, record, project_id)
                except PermissionError:
                    await websocket.send_json({"ok": False, "error": "control_not_owned"})
                    await websocket.close(code=1008)
                    return

                ctrl = await asyncio.to_thread(core.control, project_id)
                gen = payload.get("control_generation")
                if type(gen) is not int or gen != ctrl.get("control_generation"):
                    await websocket.send_json(
                        {
                            "ok": False,
                            "error": "stale_control_generation",
                            "control_generation": ctrl.get("control_generation"),
                        }
                    )
                    continue

                exec_id = str(payload.get("execution_id") or "")
                seq = payload.get("seq")
                ttl_ms = payload.get("ttl_ms")
                target = payload.get("target")
                latest_frame_seq = payload.get("latest_frame_seq")
                if (
                    not exec_id
                    or type(seq) is not int
                    or seq < 0
                    or type(ttl_ms) not in (int, float)
                    or isinstance(ttl_ms, bool)
                    or not math.isfinite(ttl_ms)
                    or ttl_ms <= 0
                    or not isinstance(target, dict)
                ):
                    await websocket.send_json({"ok": False, "error": "invalid_setpoint_frame"})
                    continue

                seq_key = (gen, exec_id)
                last_ws_seq = ws_seq_by_exec.get(seq_key, -1)
                if seq <= last_ws_seq:
                    await websocket.send_json({"ok": False, "error": "stale_seq", "seq": last_ws_seq})
                    continue

                try:
                    session = await asyncio.to_thread(projects.require_session, project_id)
                except Exception as err:
                    await websocket.send_json({"ok": False, "error": str(err)})
                    continue

                res = await asyncio.to_thread(
                    hub.tasks.apply_setpoint,
                    session.id,
                    execution_id=exec_id,
                    seq=seq,
                    ttl_ms=float(ttl_ms),
                    target=target,
                    latest_frame_seq=latest_frame_seq,
                    action=payload.get("action"),
                )
                if res.get("ok"):
                    ws_seq_by_exec[seq_key] = seq
                    _registry.publish_motion_update(hub, core, projects, project_id)
                await websocket.send_json(res)
        except WebSocketDisconnect:
            return
        except Exception:
            try:
                await websocket.close(code=1011)
            except Exception:
                pass
