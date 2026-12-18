"""The body node: NERV/Body over MCP plus the control plane over HTTP.

Wraps a family implementation (a BodyImpl) and exposes:
  MCP  tools/list, tools/call (with progress), resources nerv://observation | nerv://config |
       nerv://capabilities, prompt "guidance"
  HTTP /health, /status, /config (GET/POST: armed …), /stream (MJPEG of the first camera),
       /sensors, /stop, /
Arming lives here as a second switch under the platform's: while the node is disarmed every
mutating tool is refused, whatever the platform said. Real-hardware buses start disarmed.
Hold is the emergency stop that keeps the pose (`POST /hold`, `POST /release`): the family latches
the current joint targets and stops thinking; mutating verbs are refused until released.
"""
from __future__ import annotations

from .contracts import PROTOCOL_MAJOR, PROTOCOL_MINOR

import asyncio
import contextlib
import functools
import io
import json
import os
import time
import math
import uuid
import threading
from concurrent.futures import Future, TimeoutError
from typing import Any, Protocol

import anyio
import anyio.from_thread
import anyio.to_thread
import mcp.types as t
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from .contracts import (CAPABILITIES_URI, CONFIG_URI, CONTROL_META_KEY, CONTROL_TRANSPORT, GUIDANCE_PROMPT, MUTATING_KINDS,
                          NON_MUTATING_KINDS, OBSERVATION_URI)
from .control import StopFlag

# Default for standalone nodes; simulated nodes inherit their world's stream budget.
DEFAULT_STREAM_FPS = 12.0
# Standalone fallback for joining an existing stop. Managed workers receive
# NODE_TIMEOUT; the Host adds its status budget as HTTP response headroom.
# This does not bound the first provider call or change physical stop criteria.
DEFAULT_STOP_JOIN_TIMEOUT_S = 30.0


class BodyImpl(Protocol):
    name: str
    family: str
    version: str

    def actions(self) -> list[dict]: ...                       # [{name, description, parameters, kind}]

    def observe(self) -> tuple[dict, list[tuple[str, bytes]]]: ...   # state, [(stream, png)]

    def invoke(self, name: str, *, _progress=None, **args) -> dict: ...

    def status(self) -> dict: ...

    def stream_jpeg(self) -> bytes | None: ...

    def sensor_names(self) -> list[str]: ...

    def config_options(self) -> list[dict]: ...

    def set_option(self, key: str, value: str) -> dict: ...

    def hold(self, reason: str = "operator") -> dict: ...      # emergency stop: keep the pose, stop thinking

    def release(self) -> dict: ...                             # back to the family's normal control

    @property
    def held(self) -> bool: ...

    def close(self) -> None: ...


class BodyNode:
    def __init__(self, impl: BodyImpl, *, guidance: str, stop: StopFlag, armed: bool,
                 world: str = "", bus_kind: str = "", stream_fps: float = DEFAULT_STREAM_FPS, require_control: bool = False,
                 stop_join_timeout_s: float = DEFAULT_STOP_JOIN_TIMEOUT_S) -> None:
        if not math.isfinite(stream_fps) or stream_fps <= 0:
            raise ValueError("stream_fps must be finite and positive")
        if type(stop_join_timeout_s) not in (int, float) or not math.isfinite(stop_join_timeout_s) or stop_join_timeout_s <= 0:
            raise ValueError("stop_join_timeout_s must be finite and positive")
        self._control_lock = threading.RLock()
        self._control_token = None
        self._control_owner = None
        self._control_generation = 0
        self._allowed_actions = frozenset()
        self._control_deadline = 0.0
        self._action_budget = 0
        self._stopping = False
        self._stop_operation = None
        self.stop_join_timeout_s = stop_join_timeout_s
        self.require_control = require_control
        self.impl = impl
        self.guidance = guidance
        self.stop = stop
        self.armed = armed
        self.world = world
        self.bus_kind = bus_kind
        self.stream_fps = stream_fps
        self.epoch = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
        self.prepare_state = "unprepared" if hasattr(impl, "prepare") else "ready"
        self.manifest_revision = 0
        self._prepare_lock = threading.Lock()
        self._kinds = {td["name"]: td.get("kind", "primitive") for td in self.actions()}

    def actions(self):
        if hasattr(self.impl, "actions"):
            return self.impl.actions()
        if self.require_control:
            raise ValueError("Runtime protocol 3 requires actions()")
        return self.impl.tools()  # Explicit legacy standalone family adapter.

    # -- config (armed + family options) -------------------------------------------------
    def config(self) -> dict:
        opts = [{"key": "armed", "label": "Armed", "value": "true" if self.armed else "false",
                 "description": "Only an armed body carries out mutating actions.",
                 "choices": [{"value": "true", "label": "armed"}, {"value": "false", "label": "disarmed"}]}]
        opts += list(self.impl.config_options() or [])
        config = {"options": opts}
        if hasattr(self.impl, "external_supervision_config"):
            config["external_supervision"] = self.impl.external_supervision_config()
        if hasattr(self.impl, "skill_transition_config"):
            config["skill_transitions"] = self.impl.skill_transition_config()
        return config

    def set_config(self, key: str, value: str) -> dict:
        if key == "armed":
            enabled = str(value).strip().lower() in ("1", "true", "yes", "on", "armed")
            if hasattr(self.impl, "set_armed"):
                self.impl.set_armed(enabled)
            if not enabled:
                self.invalidate_control()
                self.stop.request()
                if hasattr(self.impl, "cancel_current"):
                    self.impl.cancel_current("disarmed")
            self.armed = enabled
            return {"ok": True, "message": f"body {'armed' if self.armed else 'disarmed'}",
                    "armed": self.armed}
        return self.impl.set_option(key, value)

    def invoke(self, name: str, *, _progress=None, **args) -> dict:
        control = args.pop("_nerv_control", None)
        kind = self._kinds.get(name, "primitive")
        if kind in MUTATING_KINDS or kind == "control":
            with self.control_guard(control):
                if self.require_control:
                    if name not in self._allowed_actions or self._action_budget <= 0:
                        raise InterruptedError("Action is outside the control scheme or its budget")
                    self._action_budget -= 1
            if getattr(self.impl, "guarded_dispatch", False):
                args["_control_guard"] = lambda: self.control_guard(control)
        if kind in MUTATING_KINDS and not self.armed:
            return {"ok": False, "message": ("the body is not armed, so it will not move. "
                                             "The operator arms it on the body node's page "
                                             "or through NERV.")}
        if kind in MUTATING_KINDS and self.impl.held:
            # Cancellation, supervision loss and an operator stop can all hold a
            # Runtime. Report measured provenance without inventing the cause.
            try:
                reason = (self.impl.status() or {}).get("hold_reason")
            except Exception:
                reason = None
            data = {"held": True, "executed": False, "reason": "runtime_held"}
            if isinstance(reason, str) and reason:
                data["hold_reason"] = reason
            return {"ok": False, "message": "The Runtime is held; explicit control recovery is required before motion.",
                    "data": data}
        return self.impl.invoke(name, _progress=_progress, **args)

    @contextlib.contextmanager
    def control_guard(self, token):
        with self._control_lock:
            if self.require_control and (not token or token != self._control_token or time.monotonic() >= self._control_deadline):
                raise InterruptedError("stale or missing control request")
            yield

    def invalidate_control(self):
        with self._control_lock:
            self._control_token = None

    def cancel(self, reason="cancelled", expected=None):
        with self._control_lock:
            if self._stopping:
                operation = self._stop_operation
                if (expected and (expected != operation['token'] or operation['generation'] != self._control_generation
                                  or operation['epoch'] != self.epoch)):
                    return {"ok": False, "message": "Stop belongs to an old execution"}
                first = False
            else:
                if expected and expected != self._control_token:
                    return {"ok": False, "message": "Stop belongs to an old execution"}
                operation = dict(id=uuid.uuid4().hex, token=self._control_token,
                    generation=self._control_generation, epoch=self.epoch, result=Future())
                self._stop_operation = operation
                self._stopping = True
                self.invalidate_control()
                self.stop.request()
                first = True
        if not first:
            # Lease expiry, task expiry and an operator can request the same
            # stop concurrently. Join outside the dispatch lock; never reuse a
            # completed operation as evidence for a later independent stop.
            try:
                return dict(operation['result'].result(timeout=self.stop_join_timeout_s))
            except TimeoutError:
                return {"ok": False, "accepted": True, "dispatch_revoked": self.require_control or not self.armed,
                        "stop_confirmed": False, "stop_state": "stopping",
                        "stop_operation_id": operation['id'], "runtime_control_generation": operation['generation'],
                        "runtime_epoch": operation['epoch'],
                        "message": "Stop completion wait timed out"}
        result = None
        try:
            # Do not hold the dispatch lock while waiting for an execution thread:
            # it may need that lock to observe revoked authority and terminate.
            if hasattr(self.impl, "cancel_current"):
                result = self.impl.cancel_current(reason)
            else:
                result = {"ok": True, "message": "stop requested"}
            if not isinstance(result, dict):
                result = {"ok": False, "stop_confirmed": False, "stop_state": "stop_unconfirmed",
                          "message": "Stop provider returned an invalid result"}
        except Exception as error:
            result = {"ok": False, "stop_confirmed": False, "stop_state": "stop_unconfirmed",
                      "message": "Stop failed: " + str(error)}
        finally:
            with self._control_lock:
                result = {**(result or {"ok": False, "stop_confirmed": False,
                    "stop_state": "stop_unconfirmed", "message": "Stop completion was interrupted"}),
                    "accepted": True, "dispatch_revoked": self.require_control or not self.armed,
                    "stop_operation_id": operation['id'], "runtime_control_generation": operation['generation'],
                    "runtime_epoch": operation['epoch']}
                operation['result'].set_result(result)
                self._stopping = False
        return dict(result)

    def hold(self, reason: str = "operator") -> dict:
        self.invalidate_control()
        self.armed = False
        self.stop.request()
        return self.impl.hold(reason or "operator")

    def release(self) -> dict:
        result = self.impl.release()
        if result.get("ok"):
            self.armed = False
        return result


def build_app(node: BodyNode, cors_origins: list[str]) -> FastAPI:
    impl = node.impl
    srv = Server(impl.name)

    @srv.list_tools()
    async def _list_tools():
        out = []
        for td in node.actions():
            kind = td.get("kind", "primitive")
            out.append(t.Tool(name=td["name"], description=td.get("description", ""),
                              inputSchema=td.get("parameters") or {"type": "object", "properties": {}},
                              annotations=t.ToolAnnotations(readOnlyHint=(kind in NON_MUTATING_KINDS))))
        return out

    @srv.call_tool()
    async def _call_tool(name, arguments):
        kwargs = dict(arguments or {})
        ctx = srv.request_context
        # Control is transport metadata, never a provider's business argument.
        # Leave its input schema intact so MCP still rejects invalid business
        # input before dispatch, including additionalProperties:false.
        if "_nerv_control" in kwargs:
            raise ValueError("Runtime control belongs in MCP request metadata")
        metadata = ctx.meta.model_dump(exclude_none=True) if ctx.meta else {}
        if CONTROL_META_KEY in metadata:
            control = metadata[CONTROL_META_KEY]
            if (not isinstance(control, dict) or set(control) != {"token"}
                    or not isinstance(control["token"], str) or not 1 <= len(control["token"]) <= 128):
                raise ValueError("Invalid Runtime control metadata")
            kwargs["_nerv_control"] = control["token"]
        token = ctx.meta.progressToken if ctx.meta else None
        session, req_id = ctx.session, ctx.request_id

        def _report(progress: float, message: str = "") -> None:
            if token is None:
                return
            anyio.from_thread.run(functools.partial(
                session.send_progress_notification, token, float(progress), total=1.0,
                message=str(message) or None, related_request_id=req_id))

        res = await anyio.to_thread.run_sync(functools.partial(node.invoke, name, _progress=_report, **kwargs))
        if not isinstance(res, dict):
            res = {"ok": True, "message": str(res)}
        ok = bool(res.get("ok", True))
        msg = res.get("message", "") or ("ok" if ok else "failed")
        return t.CallToolResult(content=[t.TextContent(type="text", text=msg)],
                                structuredContent=res.get("data") or None, isError=not ok)

    @srv.list_resources()
    async def _list_resources():
        return [
            t.Resource(uri=OBSERVATION_URI, name="observation", mimeType="application/json",
                       description="what the body senses right now: state JSON, then image blobs"),
            t.Resource(uri=CONFIG_URI, name="config", mimeType="application/json",
                       description="what is configurable and what it is set to (change it over HTTP)"),
            t.Resource(uri=CAPABILITIES_URI, name="capabilities", mimeType="application/json",
                       description="family, tool kinds (read/primitive/skill), sensor streams"),
        ]

    @srv.read_resource()
    async def _read_resource(uri):
        u = str(uri)
        if u == CONFIG_URI:
            return [ReadResourceContents(content=json.dumps(node.config()), mime_type="application/json")]
        if u == CAPABILITIES_URI:
            meta = {"family": impl.family, "version": impl.version,
                    "robot_actions": {td["name"]: {"kind": td.get("kind", "primitive")} for td in node.actions()},
                    "sensors": impl.sensor_names(), "armed": node.armed, "epoch": node.epoch,
                    "prepare_state": node.prepare_state, "manifest_revision": node.manifest_revision}
            return [ReadResourceContents(content=json.dumps(meta), mime_type="application/json")]
        state, images = await anyio.to_thread.run_sync(impl.observe)
        state = dict(state or {})
        state["cameras"] = [n for n, b in images if b]
        state["armed"] = node.armed
        state["held"] = bool(impl.held)
        out = [ReadResourceContents(content=json.dumps(state, default=str), mime_type="application/json")]
        for _n, blob in images:
            if blob:
                out.append(ReadResourceContents(content=blob, mime_type=detect_image_mime(blob)))
        return out

    @srv.list_prompts()
    async def _list_prompts():
        return [t.Prompt(name=GUIDANCE_PROMPT, description="the body's own description of itself")] \
            if node.guidance else []

    @srv.get_prompt()
    async def _get_prompt(name, arguments):
        return t.GetPromptResult(description="guidance", messages=[
            t.PromptMessage(role="user", content=t.TextContent(type="text", text=node.guidance))])

    sm = StreamableHTTPSessionManager(app=srv, json_response=False, stateless=True)

    async def mcp_asgi(scope, receive, send):
        await sm.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with sm.run():
            try:
                yield
            finally:
                try:
                    impl.close()
                except Exception:
                    pass

    app = FastAPI(title=f"NERV body · {impl.name}", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=cors_origins, allow_methods=["*"], allow_headers=["*"])
    app.mount("/mcp", mcp_asgi)

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "node": "body", "body": impl.name, "family": impl.family,
                "launch_token": os.environ.get("NERV_LAUNCH_TOKEN", ""),
                "version": impl.version, "world": node.world, "bus": node.bus_kind,
                "armed": node.armed, "held": bool(impl.held), "epoch": node.epoch,
                "prepare_state": node.prepare_state, "manifest_revision": node.manifest_revision,
                "protocol_major": PROTOCOL_MAJOR, "protocol_minor": PROTOCOL_MINOR, "runtime_manifest": getattr(node, "manifest", {}),
                "control_transport": CONTROL_TRANSPORT,
                "supervision_sensors": impl.supervision_sensors() if hasattr(impl, "supervision_sensors") else []}

    @app.get("/status")
    def status() -> dict:
        return impl.status()

    @app.get("/sensors")
    def sensors() -> dict:
        return {"sensors": impl.sensor_names()}

    @app.get("/config")
    def get_config() -> dict:
        return node.config()

    @app.post("/config")
    def set_config(body: dict) -> dict:
        key = str(body.get("key", ""))
        if not key or "value" not in body:
            return {"ok": False, "message": "give key and value"}
        return node.set_config(key, str(body.get("value")))

    @app.post("/control/claim")
    def claim_control(body: dict) -> dict:
        token = str(body.get("token", ""))
        if not token or len(token) > 128:
            return {"ok": False, "message": "invalid control token"}
        owner, generation = body.get("owner"), body.get("generation")
        allowed = body.get("allowed_actions")
        duration, budget = body.get("max_runtime_s"), body.get("action_budget")
        if (not isinstance(allowed, list) or not allowed or any(not isinstance(x, str) or x not in node._kinds for x in allowed)
                or not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0
                or not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0):
            return {"ok": False, "message": "A bounded action grant is required"}
        with node._control_lock:
            if node._stopping:
                return {"ok": False, "message": "Wait for stop confirmation"}
            if not owner or not isinstance(generation, int) or generation <= node._control_generation:
                return {"ok": False, "message": "stale control generation"}
            if node._control_owner is not None and node._control_owner != owner:
                return {"ok": False, "message": "runtime belongs to another controller; restart the worker for a new instance"}
            if hasattr(impl, "execution_status") and impl.execution_status().get("running"):
                return {"ok": False, "message": "Confirm the old execution stopped before claiming control"}
            node._control_owner, node._control_generation = owner, generation
            node._control_token = token
            node._allowed_actions = frozenset(allowed)
            node._control_deadline = time.monotonic() + duration
            node._action_budget = budget
        def expire():
            time.sleep(duration)
            node.cancel("control_grant_expired", expected=token)
        threading.Thread(target=expire, daemon=True, name="control-expiry").start()
        return {"ok": True}

    @app.post("/stop")
    def stop(body: dict | None = None) -> dict:
        return node.cancel(expected=(body or {}).get("expected_control"))

    @app.post("/prepare")
    def prepare() -> dict:
        if not hasattr(impl, "prepare"):
            return {"ok": True, "prepared": True}
        with node._prepare_lock:
            node.prepare_state = "preparing"
            node.manifest_revision += 1
            try:
                result = impl.prepare()
                node._kinds = {td["name"]: td.get("kind", "primitive") for td in node.actions()}
                node.prepare_state = "ready" if result.get("ok") is True else "failed"
                return {**result, "prepare_state": node.prepare_state,
                        "manifest_revision": node.manifest_revision + 1, "epoch": node.epoch}
            except Exception:
                node.prepare_state = "failed"
                raise
            finally:
                node.manifest_revision += 1

    @app.get("/policies")
    def policies() -> dict:
        return {"policies": impl.policies() if hasattr(impl, "policies") else []}

    @app.post("/policies/load")
    def load_policy(body: dict) -> dict:
        if not hasattr(impl, "load_policy"):
            return {"ok": False, "message": "runtime does not expose policy loading"}
        return impl.load_policy(str(body.get("id", "")))

    @app.post("/policies/check")
    def check_policy():
        if node.armed or not hasattr(impl, "dry_run"):
            return {"ok": False, "message": "Disarm a compatible device before checking"}
        return impl.dry_run()

    @app.post("/device/close")
    def close_device():
        node.invalidate_control()
        node.armed = False
        node.prepare_state = "unprepared"
        node.manifest_revision += 1
        impl.close()
        return {"ok": True, "prepared": False}

    @app.post("/device/torque-off")
    def torque_off():
        node.invalidate_control()
        node.armed = False
        if not hasattr(impl, "torque_off"):
            return {"ok": False, "message": "Runtime does not offer torque release"}
        return impl.torque_off()

    @app.post("/operator/supervise")
    def operator_supervise(body: dict):
        if not hasattr(impl, "supervise"):
            return {"ok": False, "message": "Runtime has no supervision channel"}
        return impl.supervise(body.get("frame_seq"))

    @app.post("/executions/status")
    def executions() -> dict:
        return impl.execution_status() if hasattr(impl, "execution_status") else {"running": False}

    @app.post("/supervision")
    def supervision(body: dict) -> dict:
        if body.get("epoch") != node.epoch:
            return {"ok": False, "message": "runtime epoch changed"}
        if hasattr(impl, "supervise"):
            return impl.supervise(body.get("frame_seq"))
        return {"ok": True}

    @app.post("/hold")
    def hold(body: dict | None = None) -> dict:
        """Emergency stop that keeps the pose. Not a power cut: the joints stay commanded where they are."""
        return node.hold(str((body or {}).get("reason") or "operator"))

    @app.post("/release")
    def release() -> dict:
        return node.release()

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        async def gen():
            while True:
                started = time.perf_counter()
                try:
                    jpg = await anyio.to_thread.run_sync(impl.stream_jpeg)
                    if jpg is not None:
                        yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
                except Exception:
                    pass  # Skip a failed frame; never serve an invented or cached image.
                await asyncio.sleep(max(0.0, 1.0 / node.stream_fps - (time.perf_counter() - started)))
        return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")

    @app.get("/snapshot")
    def snapshot() -> Response:
        jpg = impl.stream_jpeg()
        return Response(content=jpg or b"", media_type="image/jpeg", status_code=200 if jpg else 503)

    def named_frame(sensor_id: str):
        if sensor_id not in impl.sensor_names():
            return None
        if hasattr(impl, "sensor_jpeg"):
            return impl.sensor_jpeg(sensor_id)
        _state, images = impl.observe()
        return next(
            (
                blob if detect_image_mime(blob) == "image/jpeg" else jpeg_from_png(blob)
                for name, blob in images
                if name == sensor_id and blob
            ),
            None,
        )

    @app.get("/snapshots/{sensor_id:path}")
    def named_snapshot(sensor_id: str):
        jpg = named_frame(sensor_id)
        return Response(jpg or b"", media_type="image/jpeg", status_code=200 if jpg else 503,
                        headers={"Cache-Control": "no-store"})

    @app.get("/streams/{sensor_id:path}")
    async def named_stream(sensor_id: str):
        async def gen():
            while True:
                jpg = await anyio.to_thread.run_sync(named_frame, sensor_id)
                if jpg:
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
                await asyncio.sleep(1 / node.stream_fps)
        return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")

    @app.get("/", response_class=HTMLResponse)
    def home() -> str:
        return (f"<html><body style='font-family:system-ui;margin:2rem'><h2>NERV body · {impl.name}</h2>"
                f"<p>family {impl.family} · world {node.world or '-'} · bus {node.bus_kind} · "
                f"armed <b id=a>{node.armed}</b></p>"
                f"<p><button onclick=\"fetch('/config',{{method:'POST',headers:{{'content-type':'application/json'}},"
                f"body:JSON.stringify({{key:'armed',value:'true'}})}}).then(()=>location.reload())\">Arm</button> "
                f"<button onclick=\"fetch('/config',{{method:'POST',headers:{{'content-type':'application/json'}},"
                f"body:JSON.stringify({{key:'armed',value:'false'}})}}).then(()=>location.reload())\">Disarm</button> "
                f"<button onclick=\"fetch('/stop',{{method:'POST'}})\">Stop</button></p>"
                f"<img src='/stream' style='max-width:640px;border:1px solid #ccc'>"
                f"<p><a href='/status'>/status</a> · <a href='/config'>/config</a> · <a href='/sensors'>/sensors</a></p>"
                f"</body></html>")

    return app


def detect_image_mime(data: bytes, declared_mime: str = "") -> str:
    """Detect canonical image MIME type from magic bytes with declared MIME fallback."""
    payload = bytes(data) if not isinstance(data, bytes) else data
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith(b"\x89PNG"):
        return "image/png"
    mime = str(declared_mime or "").split(";", 1)[0].strip().lower()
    if mime in ("image/jpeg", "image/jpg"):
        return "image/jpeg"
    return "image/png"


def detect_image_format(img: dict) -> tuple[bytes, str, str] | None:
    """Extract (payload_bytes, file_extension, mime_type) from an image dictionary."""
    if not isinstance(img, dict):
        return None
    raw = img.get("data")
    if raw is None:
        raw = img.get("png")
    if not raw:
        return None
    payload = bytes(raw) if not isinstance(raw, bytes) else raw
    declared = str(img.get("mime") or img.get("mimeType") or "")
    mime = detect_image_mime(payload, declared)
    ext = ".jpg" if mime == "image/jpeg" else ".png"
    return payload, ext, mime


def jpeg_from_png(png: bytes) -> bytes:
    from PIL import Image
    im = Image.open(io.BytesIO(png)).convert("RGB")
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def png_from_rgb(arr: Any) -> bytes:
    from PIL import Image
    im = Image.fromarray(arr)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()
