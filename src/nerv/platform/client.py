"""Clients for the nodes the platform talks to.

RemoteBody  — NERV/Body over MCP (tools, observation, guidance, config, capabilities) plus the
              control plane over HTTP (/health, /status, /config, /stream).
RemoteTool  — NERV/Tool over MCP (tools only), short deadline.
WorldControl — NERV/World control plane over HTTP (health, epoch, status, ambient sensors).
Every call is recorded in the session log; capabilities are fetched once and cached; a node's
text reaches the brain only after the operator approved its manifest.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from typing import Any, Callable, Optional

import httpx
from pydantic import AnyUrl
from nerv_runtime_sdk.contracts import CONTROL_META_KEY
from nerv_runtime_sdk.node import detect_image_format

from .. import config
from ..nerve.body import (CAPABILITIES_URI, CONFIG_URI, GUIDANCE_PROMPT, KIND_PRIMITIVE,
                          KIND_READ, OBSERVATION_URI, ActionResult, Capabilities, Observation,
                          ToolSpec)
from ..nerve import world as W
from . import mcp_bridge, trust
from .mcp_bridge import run_sync, with_session
from .session import log


class _McpNode:
    """Shared handshake/trust/invoke machinery for body and tool nodes."""
    log_kind = "body_call"
    what = "node"

    def __init__(self, name: str, base_url: str, timeout: float = config.NODE_TIMEOUT, *,
                 trust_key: str | None = None) -> None:
        self.name = name
        self.key = f"{self.what}:{name}"          # instance identity; the launcher uses the same key
        self.trust_key = trust_key or self.key    # trust identity (profile+mode for managed nodes)
        self.base = base_url.rstrip("/")
        self.mcp_url = self.base + "/mcp/"
        self.timeout = timeout
        self._http = httpx.Client(timeout=timeout)
        self._caps_lock = threading.RLock()
        self._caps_key: tuple[str, int] | None = None
        self._caps: Capabilities | None = None
        self._raw: Capabilities | None = None
        self._trust: trust.TrustDecision | None = None

    # -- trust ----------------------------------------------------------------------------
    def trust_decision(self) -> trust.TrustDecision:
        self.capabilities()
        return self._trust

    def raw_capabilities(self) -> Capabilities:
        self.capabilities()
        return self._raw

    def approve(self, store: trust.TrustStore | None = None, expected_hash: str | None = None) -> str:
        if expected_hash is not None:
            self.refresh()
        raw = self.raw_capabilities()
        if expected_hash is not None and trust.manifest_hash(trust.manifest(self.base, raw.operations, raw.guidance)) != expected_hash:
            raise ValueError("Capabilities changed — review again")
        h = (store or trust.TrustStore()).approve(self.trust_key, raw.operations, raw.guidance, self.name, url=self.base)
        self.refresh()
        return h

    def refresh(self) -> None:
        with self._caps_lock:
            self._caps = self._raw = self._trust = self._caps_key = None

    def _apply_trust(self, raw: Capabilities) -> Capabilities:
        self._trust = trust.TrustStore().check(self.trust_key, raw.operations, raw.guidance, url=self.base)
        if self._trust.allowed:
            self._caps = raw
        else:
            self._caps = Capabilities(
                name=self.name,
                version=raw.version,
                guidance="",
                config=raw.config,
                family=raw.family,
                sensors=raw.sensors,
                prepare_state=raw.prepare_state,
                runtime_epoch=raw.runtime_epoch,
                manifest_revision=raw.manifest_revision,
            )
        return self._caps

    # -- capabilities ---------------------------------------------------------------------
    def capabilities(self) -> Capabilities:
        with self._caps_lock:
            if self._caps is not None and self._raw is not None and self._caps_key is not None:
                h = self.health()
                if isinstance(h, dict) and h.get("ok") is not False:
                    epoch = h.get("epoch")
                    rev = h.get("manifest_revision")
                    prep = h.get("prepare_state", "ready")
                    if (isinstance(epoch, str) and bool(epoch) and type(rev) is int
                            and prep == "ready" and (epoch, rev) == self._caps_key):
                        return self._apply_trust(self._raw)

            self._caps = self._raw = self._trust = self._caps_key = None

            async def op(s):
                tl = await s.list_tools()
                kinds: dict = {}
                family, sensors, version = "", [], ""
                cfg: dict = {}
                meta: dict = {}
                try:
                    rl = await s.list_resources()
                    uris = {str(r.uri) for r in rl.resources}
                    if CAPABILITIES_URI in uris:
                        rd = await s.read_resource(AnyUrl(CAPABILITIES_URI))
                        for c in rd.contents:
                            if getattr(c, "text", None):
                                meta = json.loads(c.text) or {}
                                kinds = meta.get("robot_actions" if self.what == "body" else "tools") or {}
                                family = meta.get("family", "")
                                sensors = list(meta.get("sensors") or [])
                                version = str(meta.get("version", ""))
                                break
                    if CONFIG_URI in uris:
                        rd = await s.read_resource(AnyUrl(CONFIG_URI))
                        for c in rd.contents:
                            if getattr(c, "text", None):
                                cfg = json.loads(c.text) or {}
                                break
                except Exception:
                    if self.what == "body":
                        raise
                tools = []
                for t in tl.tools:
                    ro = bool(t.annotations and t.annotations.readOnlyHint)
                    kind = (kinds.get(t.name) or {}).get("kind") or (KIND_READ if ro else KIND_PRIMITIVE)
                    tools.append(ToolSpec(name=t.name, description=t.description or "",
                                          parameters=t.inputSchema or {"type": "object", "properties": {}},
                                          kind=kind))
                guidance = ""
                try:
                    pl = await s.list_prompts()
                    if any(p.name == GUIDANCE_PROMPT for p in pl.prompts):
                        gp = await s.get_prompt(GUIDANCE_PROMPT, {})
                        guidance = "".join(m.content.text for m in gp.messages
                                           if getattr(m.content, "text", None))
                except Exception:
                    pass
                if meta.get("prepare_state", "ready") != "ready":
                    raise ValueError("Runtime capabilities are not ready: " + meta["prepare_state"])
                if self.what == "body" and "robot_actions" in meta and set(kinds) != {t.name for t in tools}:
                    raise ValueError("Runtime capabilities changed during discovery; observe again")
                return tools, guidance, cfg, family, sensors, version, meta

            t0 = time.perf_counter()
            tools, guidance, cfg, family, sensors, version, meta = run_sync(
                with_session(self.mcp_url, op, self.timeout), self.timeout + config.BRIDGE_GRACE_S)
            epoch = meta.get("epoch", "")
            rev = meta.get("manifest_revision", 0)
            self._raw = Capabilities(name=self.name, version=version, **{"robot_actions" if self.what == "body" else "agent_tools": tools}, guidance=guidance,
                                     config=cfg, family=family, sensors=sensors,
                                     prepare_state=meta.get("prepare_state", "ready"),
                                     runtime_epoch=epoch,
                                     manifest_revision=rev)
            self._caps_key = (epoch, rev) if isinstance(epoch, str) and bool(epoch) and type(rev) is int else None
            caps = self._apply_trust(self._raw)
            log.record_node(self.log_kind, self.name, "capabilities", "handshake [mcp]",
                            (time.perf_counter() - t0) * 1000,
                            {"n_tools": len(tools), "tools": [t.name for t in tools],
                             "trusted": self._trust.allowed, "family": family})
            return caps

    # -- invoke ---------------------------------------------------------------------------
    def invoke(self, name: str, *, _on_progress: Optional[Callable] = None,
               _should_abort: Optional[Callable[[], bool]] = None, _control_token: str | None = None, **kwargs: Any) -> ActionResult:
        if "_nerv_control" in kwargs:
            return ActionResult(False, "Runtime control must use the dedicated transport credential")
        self.capabilities()
        t0 = time.perf_counter()
        beat = mcp_bridge.Beat()

        def safe_message(value) -> str:
            text = str(value or "")
            return text.replace(_control_token, "[redacted runtime control]") if _control_token else text

        async def _cb(progress: float, total, message) -> None:
            beat.touch()
            message = safe_message(message)
            log.record_node(self.log_kind, self.name, "progress", f"{name}: {message or ''}",
                            (time.perf_counter() - t0) * 1000, {"progress": progress})
            if _on_progress is not None:
                try:
                    _on_progress(message or "", progress, total)
                except Exception:
                    pass

        async def op(s):
            if _should_abort and _should_abort():
                raise mcp_bridge.CallAborted()
            metadata = {CONTROL_META_KEY: {"token": _control_token}} if _control_token else None
            r = await s.call_tool(name, kwargs, progress_callback=_cb, meta=metadata)
            text = "".join(c.text for c in r.content if getattr(c, "text", None))
            return (not bool(getattr(r, "isError", False))), text, (r.structuredContent or {})

        try:
            ok, text, data = mcp_bridge.run_alive(
                with_session(self.mcp_url, op, config.NODE_CONNECT_TIMEOUT,
                             read_timeout=config.NODE_LIVENESS_TIMEOUT + config.BRIDGE_GRACE_S),
                beat=beat, liveness_s=config.NODE_LIVENESS_TIMEOUT,
                hard_cap_s=config.NODE_INVOKE_HARD_CAP, should_abort=_should_abort)
            res = ActionResult(ok=ok, message=text, data=data)
        except mcp_bridge.LivenessTimeout:
            res = ActionResult(False, f"Lost contact with the {self.what}: no sign of life for "
                                      f"{config.NODE_LIVENESS_TIMEOUT:g}s")
        except mcp_bridge.HardCapTimeout:
            res = ActionResult(False, f"The action exceeded its overall cap of "
                                      f"{config.NODE_INVOKE_HARD_CAP:g}s; gave up waiting")
        except mcp_bridge.CallAborted:
            res = ActionResult(False, "Execution context invalidated while the action was running",
                               {"execution_status":"interrupted", "reason":"context_invalidated",
                                "stop_confirmed":False, "stop_state":"stop_unconfirmed"})
        except Exception as e:
            res = ActionResult(False, f"(The call to the {self.what} failed: {type(e).__name__}: {e})")
        res.message = safe_message(res.message)
        log.record_node(self.log_kind, self.name, "invoke", f"{name}({kwargs})",
                        (time.perf_counter() - t0) * 1000,
                        {"ok": res.ok, "message": res.message[:500], "has_data": bool(res.data)})
        return res

    # -- control plane ----------------------------------------------------------------------
    def online(self) -> bool:
        try:
            self._http.get(self.base + "/health", timeout=config.NODE_PROBE_TIMEOUT)
            return True
        except Exception:
            return False

    def health(self) -> dict | None:
        try:
            r = self._http.get(self.base + "/health", timeout=config.NODE_PROBE_TIMEOUT)
            return r.json() if r.status_code == 200 else None
        except Exception:
            return None

    def status(self) -> dict | None:
        try:
            r = self._http.get(self.base + "/status", timeout=config.NODE_STATUS_TIMEOUT)
            return r.json() if r.status_code == 200 else None
        except Exception:
            return None

    def set_config(self, key: str, value) -> dict:
        try:
            r = self._http.post(self.base + "/config", json={"key": key, "value": value},
                                timeout=config.NODE_STATUS_TIMEOUT)
            return r.json()
        except Exception as e:
            return {"ok": False, "message": f"The {self.what} `{self.name}` did not answer: {e}"}

    def post(self, path: str, payload: dict | None = None) -> dict:
        """One control-plane POST (never the brain's path); a dead node answers as a refusal."""
        try:
            # A stop may join an in-flight Runtime stop for NODE_TIMEOUT.
            # Keep the normal status budget as positive response headroom;
            # transport expiry must still remain an unconfirmed stop.
            timeout = config.NODE_TIMEOUT + config.NODE_STATUS_TIMEOUT if path == "/stop" else config.NODE_STATUS_TIMEOUT
            r = self._http.post(self.base + path, json=payload or {}, timeout=timeout)
            return r.json()
        except Exception as e:
            return {"ok": False, "message": f"The {self.what} `{self.name}` did not answer: {e}"}

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass


class RemoteBody(_McpNode):
    log_kind = "body_call"
    what = "body"

    # control plane: the emergency stop that keeps the pose, and its release
    def hold(self, reason: str = "operator") -> dict:
        return self.post("/hold", {"reason": reason})

    def release(self) -> dict:
        return self.post("/release")

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._last_state: dict | None = None

    def perceive(self) -> Observation:
        async def op(s):
            rd = await s.read_resource(AnyUrl(OBSERVATION_URI))
            state: dict = {}
            blobs: list[tuple[bytes, str]] = []
            for c in rd.contents:
                if getattr(c, "text", None) is not None:
                    try:
                        state = json.loads(c.text) or {}
                    except Exception:
                        state = {}
                elif getattr(c, "blob", None) is not None:
                    blobs.append((base64.b64decode(c.blob), str(getattr(c, "mimeType", None) or "")))
            return state, blobs

        t0 = time.perf_counter()
        try:
            state, blobs = run_sync(with_session(self.mcp_url, op, self.timeout),
                                    self.timeout + config.BRIDGE_GRACE_S)
        except Exception as e:
            state, blobs = {"error": f"observation unavailable: {type(e).__name__}"}, []
        names = state.get("cameras") if isinstance(state.get("cameras"), list) else []
        images = []
        for i, (raw_blob, mime_hint) in enumerate(blobs):
            detected = detect_image_format({"data": raw_blob, "mimeType": mime_hint})
            if detected is None:
                continue
            payload, _ext, mime = detected
            images.append({
                "name": (names[i] if i < len(names) else ""),
                "data": payload,
                "mime": mime,
                "png": payload,
            })
        obs = Observation(state=state, images=images)
        log.record_node(self.log_kind, self.name, "perceive", "perceive()",
                        (time.perf_counter() - t0) * 1000,
                        {"n_images": len(blobs), "img_bytes": sum(len(b) for b, _ in blobs),
                         "state": state})
        self._last_state = state
        return obs

    def last_state(self) -> dict | None:
        return self._last_state

    def snapshot(self) -> bytes | None:
        try:
            r = self._http.get(self.base + "/snapshot", timeout=config.NODE_STATUS_TIMEOUT)
            return r.content if r.status_code == 200 and r.content else None
        except Exception:
            return None

    def stream_jpeg(self) -> bytes | None:
        return self.snapshot()

    def sensor_jpeg(self, sensor_id: str) -> bytes | None:
        health = self.health() or {}
        if health.get("safe_sensor_jpeg") is not True:
            return self.snapshot()
        try:
            r = self._http.get(f"{self.base}/snapshots/{sensor_id}", timeout=config.NODE_STATUS_TIMEOUT)
            return r.content if r.status_code == 200 and r.content else None
        except Exception:
            return None


class RemoteTool(_McpNode):
    log_kind = "tool_call"
    what = "tool"

    def __init__(self, name: str, base_url: str) -> None:
        super().__init__(name, base_url, timeout=config.TOOL_TIMEOUT)


class WorldControl:
    """The world node's control plane. The brain never sees any of this."""

    def __init__(self, name: str, base_url: str) -> None:
        self.name = name
        self.base = base_url.rstrip("/")
        self._http = httpx.Client(timeout=config.NODE_STATUS_TIMEOUT)

    def health(self) -> dict | None:
        try:
            r = self._http.get(self.base + W.HEALTH, timeout=config.NODE_PROBE_TIMEOUT)
            return r.json() if r.status_code == 200 else None
        except Exception:
            return None

    def control_get(self):
        response = self._http.get(self.base + "/control")
        response.raise_for_status()
        return response.json()

    def control_post(self, payload):
        response = self._http.post(self.base + "/control", json=payload)
        response.raise_for_status()
        return response.json()

    def scene_get(self, resource: str) -> dict:
        response = self._http.get(self.base + "/scene/" + resource)
        response.raise_for_status()
        return response.json()

    def scene_post(self, operation: str, payload: dict) -> dict:
        response = self._http.post(self.base + "/scene/" + operation, json=payload)
        response.raise_for_status()
        return response.json()

    def scene_frame(self, credentials: dict):
        response = self._http.get(self.base + "/scene/frame", params=credentials)
        response.raise_for_status()
        return response.content, response.headers.get("X-Sim-Time", "")

    def online(self) -> bool:
        return self.health() is not None

    def epoch(self) -> str:
        h = self.health() or {}
        return str(h.get("epoch", ""))

    def status(self) -> dict | None:
        try:
            r = self._http.get(self.base + W.STATUS)
            return r.json() if r.status_code == 200 else None
        except Exception:
            return None

    def sensors(self) -> list[str]:
        try:
            r = self._http.get(self.base + W.SENSORS)
            return list(r.json().get("sensors", [])) if r.status_code == 200 else []
        except Exception:
            return []

    def sensor(self, name: str) -> tuple[bytes, str] | None:
        """One frame of an ambient sensor stream: (data, mime). Sensors only — never truth."""
        t0 = time.perf_counter()
        try:
            r = self._http.get(self.base + W.SENSORS + "/" + name)
            if r.status_code != 200:
                return None
            log.record_node("world_call", self.name, "sensor", name, (time.perf_counter() - t0) * 1000,
                            {"bytes": len(r.content), "mime": r.headers.get("content-type", "")})
            return r.content, r.headers.get("content-type", "application/octet-stream")
        except Exception:
            return None

    def reset(self) -> dict:
        try:
            return self._http.post(self.base + W.RESET).json()
        except Exception as e:
            return {"ok": False, "message": str(e)}

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass
