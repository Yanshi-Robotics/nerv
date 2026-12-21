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
from collections.abc import Callable
import contextlib
import functools
import inspect
import io
import json
import os
from pathlib import Path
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
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import ValidationError

from .contracts import (CAPABILITIES_URI, CONFIG_URI, CONTROL_META_KEY, CONTROL_TRANSPORT, GUIDANCE_PROMPT, MUTATING_KINDS,
                          NON_MUTATING_KINDS, OBSERVATION_URI)
from .control import StopFlag
from .dof import canonical_dof_order
from .skill_v2 import SkillIntegrityError, SkillPackageManifest, SkillReloadRequest, SkillReloadResult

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
                 stop_join_timeout_s: float = DEFAULT_STOP_JOIN_TIMEOUT_S,
                 capabilities_revision: int | None = None,
                 on_skills_reload: Callable[[SkillReloadRequest], SkillReloadResult | dict[str, Any]] | None = None) -> None:
        if not math.isfinite(stream_fps) or stream_fps <= 0:
            raise ValueError("stream_fps must be finite and positive")
        if type(stop_join_timeout_s) not in (int, float) or not math.isfinite(stop_join_timeout_s) or stop_join_timeout_s <= 0:
            raise ValueError("stop_join_timeout_s must be finite and positive")
        if capabilities_revision is not None and (
            isinstance(capabilities_revision, bool)
            or not isinstance(capabilities_revision, int)
            or capabilities_revision < 0
        ):
            raise ValueError("capabilities_revision must be a non-negative integer")
        self._control_lock = threading.RLock()
        self._setpoint_call_lock = threading.Lock()
        self._setpoint_idle = threading.Condition(self._control_lock)
        self._setpoint_call_seq = 0
        self._setpoint_completed_seq = 0
        self._cancel_epoch = 0
        self._preempt_epoch = 0
        self._hold_epoch = 0
        self._arm_epoch = 0
        self._invoke_epoch = 0
        self._setpoint_commit_gen = 0
        self._preempting = 0
        self._setpoint_fencing = 0
        self._control_token = None
        self._control_owner = None
        self._control_generation = 0
        self._allowed_actions = frozenset()
        self._control_deadline = 0.0
        self._action_budget = 0
        self._stopping = False
        self._stop_operation = None
        self._setpoint_active = False
        self._setpoint_exec_id = ""
        self._setpoint_seq: dict[str, int] = {}
        self._setpoint_timer: threading.Timer | None = None
        self._control_expiry_timer: threading.Timer | None = None
        self._setpoint_last_target: dict | None = None
        self._setpoint_last_dof_groups: tuple[str, ...] | None = None
        self._setpoint_last_lease_id: str | None = None
        self._setpoint_deadline = 0.0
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
        self.manifest_revision = int(capabilities_revision) if capabilities_revision is not None else 0
        self._prepare_lock = threading.Lock()
        self._skills_reload_lock = threading.Lock()
        self._on_skills_reload = on_skills_reload
        self._kinds = {td["name"]: td.get("kind", "primitive") for td in self.actions()}

    @property
    def capabilities_revision(self) -> int:
        return self.manifest_revision

    @capabilities_revision.setter
    def capabilities_revision(self, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("capabilities_revision must be a non-negative integer")
        self.manifest_revision = value

    def _protocol_impl(self, method: str) -> Any:
        if hasattr(self.impl, method):
            return self.impl
        inner = getattr(self.impl, "_impl", None)
        if inner is not None and hasattr(inner, method):
            return inner
        return None

    def execution_status(self) -> dict:
        outer = dict(self.impl.execution_status() or {}) if hasattr(self.impl, "execution_status") else {}
        inner_obj = getattr(self.impl, "_impl", None)
        inner = (
            dict(inner_obj.execution_status() or {})
            if (inner_obj is not None and hasattr(inner_obj, "execution_status"))
            else {}
        )
        if inner:
            merged = {**outer, **inner}
            merged["running"] = bool(outer.get("running") or inner.get("running"))
            if outer.get("execution") and not merged.get("execution"):
                merged["execution"] = outer["execution"]
            return merged
        return outer or {"running": False}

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
                with self._control_lock:
                    self.invalidate_control()
                    self.armed = False
                    self._arm_epoch += 1
                    self.stop.request()
                if hasattr(self.impl, "cancel_current"):
                    self.impl.cancel_current("disarmed")
            else:
                with self._control_lock:
                    self._drain_setpoint_fencing_locked(min(1.0, self.stop_join_timeout_s))
                    self.armed = True
                    self._arm_epoch += 1
            return {"ok": True, "message": f"body {'armed' if self.armed else 'disarmed'}",
                    "armed": self.armed}
        return self.impl.set_option(key, value)

    def invoke(self, name: str, *, _progress=None, **args) -> dict:
        control = args.pop("_nerv_control", None)
        kind = self._kinds.get(name, "primitive")
        if kind in MUTATING_KINDS or kind == "control":
            with self._control_lock:
                self._drain_setpoint_fencing_locked(min(1.0, self.stop_join_timeout_s))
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
        if kind in MUTATING_KINDS or kind == "control":
            with self._control_lock:
                self._drain_setpoint_fencing_locked(min(1.0, self.stop_join_timeout_s))
                if kind in MUTATING_KINDS and not self.armed:
                    return {"ok": False, "message": ("the body is not armed, so it will not move. "
                                                     "The operator arms it on the body node's page "
                                                     "or through NERV.")}
                if self.require_control and (
                    not control or control != self._control_token or time.monotonic() >= self._control_deadline
                ):
                    raise InterruptedError("stale or missing control request")
                self._invoke_epoch += 1
        return self.impl.invoke(name, _progress=_progress, **args)

    @contextlib.contextmanager
    def control_guard(self, token):
        with self._control_lock:
            if self.require_control and (not token or token != self._control_token or time.monotonic() >= self._control_deadline):
                raise InterruptedError("stale or missing control request")
            yield

    def _cancel_setpoint_timer_locked(self) -> None:
        timer = self._setpoint_timer
        self._setpoint_timer = None
        if timer is not None:
            timer.cancel()
        self._setpoint_active = False

    def _cancel_control_expiry_timer_locked(self) -> None:
        timer = self._control_expiry_timer
        self._control_expiry_timer = None
        if timer is not None:
            timer.cancel()

    def _drain_setpoint_fencing_locked(self, timeout_s: float = 1.0) -> None:
        if self._setpoint_fencing <= 0:
            return
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        while self._setpoint_fencing > 0:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            self._setpoint_idle.wait(timeout=rem)

    def setpoint_active(self) -> bool:
        with self._control_lock:
            return bool(self._setpoint_active and time.monotonic() < self._setpoint_deadline)

    def close_timers(self) -> None:
        with self._control_lock:
            self._cancel_setpoint_timer_locked()
            self._cancel_control_expiry_timer_locked()
            self._cancel_epoch += 1

    def invalidate_control(self):
        with self._control_lock:
            self._cancel_setpoint_timer_locked()
            self._cancel_control_expiry_timer_locked()
            self._setpoint_seq.clear()
            self._control_token = None
            self._cancel_epoch += 1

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
        with self._control_lock:
            self.invalidate_control()
            self.armed = False
            self._hold_epoch += 1
            self.stop.request()
        return self.impl.hold(reason or "operator")

    def release(self) -> dict:
        with self._control_lock:
            self._drain_setpoint_fencing_locked(min(1.0, self.stop_join_timeout_s))
        result = self.impl.release()
        if result.get("ok"):
            with self._control_lock:
                self.armed = False
                self._hold_epoch += 1
        return result

    def preempt(
        self,
        *,
        mode: str = "early_stop",
        reason: str = "preempt",
        token: str | None = None,
        generation: int | None = None,
        timeout_s: float = 2.0,
    ) -> tuple[int, dict]:
        if mode not in ("early_stop", "retarget"):
            return 400, {"ok": False, "message": "Unsupported preempt mode"}
        with self._control_lock:
            if self.require_control:
                if not token or token != self._control_token or time.monotonic() >= self._control_deadline:
                    return 401, {"ok": False, "message": "stale or missing control token"}
                if type(generation) is not int or generation != self._control_generation:
                    return 409, {"ok": False, "message": "stale control generation"}
            elif generation is not None and (type(generation) is not int or generation != self._control_generation):
                return 409, {"ok": False, "message": "stale control generation"}
            gen = self._control_generation
            self._cancel_setpoint_timer_locked()
            self._preempt_epoch += 1
            self._preempting += 1
            wait_for_call_seq = self._setpoint_call_seq
            preempt_impl = self._protocol_impl("preempt")

        try:
            if getattr(self.impl, "held", False):
                st = self.impl.status() if hasattr(self.impl, "status") else {}
                return 409, {
                    "ok": False,
                    "held": True,
                    "mode": mode,
                    "control_generation": gen,
                    "stop_confirmed": False,
                    "stop_evidence": (st or {}).get("stop_evidence") or {"stop_confirmed": False},
                    "message": "Runtime is held",
                }
            was_running = bool(self.execution_status().get("running"))
            if was_running and preempt_impl is None:
                with self._control_lock:
                    if not self._stopping:
                        self.stop.request()

            res: dict = {}
            preempt_error: Exception | None = None
            try:
                if preempt_impl is not None:
                    res = preempt_impl.preempt(mode=mode, reason=reason) or {}
                elif was_running and hasattr(self.impl, "cancel_current"):
                    res = self.impl.cancel_current(reason) or {}
                else:
                    res = {"ok": True, "message": f"Preempted ({mode})"}
            except Exception as exc:
                preempt_error = exc

            if not isinstance(res, dict):
                res = {"ok": False, "message": "Invalid preempt result"}

            breach = (
                preempt_error is not None
                or res.get("safety_breach") is True
                or res.get("fallen") is True
                or res.get("reason") in ("safety_breach", "fallen")
                or res.get("ok") is False
            )
            if breach:
                hold_res = self.hold("preempt_escalation")
                hold_ev = (
                    (hold_res.get("stop_evidence") if isinstance(hold_res, dict) else None)
                    or (self.impl.status() or {}).get("stop_evidence")
                    or {"stop_confirmed": bool(isinstance(hold_res, dict) and hold_res.get("stop_confirmed"))}
                )
                return 200, {
                    "ok": False,
                    "escalated_to_hold": True,
                    "held": True,
                    "mode": mode,
                    "control_generation": gen,
                    "stop_confirmed": bool(hold_ev.get("stop_confirmed")),
                    "stop_evidence": hold_ev,
                    "message": "Preempt failed or breached safety boundary; escalated to hold",
                }

            deadline = time.monotonic() + max(0.05, float(timeout_s))
            stop_confirmed = False
            evidence = None
            exec_running = False
            while True:
                exec_st = self.execution_status()
                impl_st = (self.impl.status() or {}) if hasattr(self.impl, "status") else {}
                exec_running = bool(exec_st.get("running"))
                evidence = res.get("stop_evidence") or impl_st.get("stop_evidence")
                stop_confirmed = bool(res.get("stop_confirmed")) or (
                    isinstance(evidence, dict) and evidence.get("stop_confirmed") is True
                )
                if impl_st.get("fallen") is True or impl_st.get("safety_breach") is True:
                    hold_res = self.hold("preempt_escalation")
                    hold_ev = (
                        (hold_res.get("stop_evidence") if isinstance(hold_res, dict) else None)
                        or {"stop_confirmed": bool(isinstance(hold_res, dict) and hold_res.get("stop_confirmed"))}
                    )
                    return 200, {
                        "ok": False,
                        "escalated_to_hold": True,
                        "held": True,
                        "mode": mode,
                        "control_generation": gen,
                        "stop_confirmed": bool(hold_ev.get("stop_confirmed")),
                        "stop_evidence": hold_ev,
                        "message": "Preempt detected safety breach; escalated to hold",
                    }
                if not exec_running and (stop_confirmed or evidence is None):
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)

            with self._control_lock:
                while self._setpoint_completed_seq < wait_for_call_seq:
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        break
                    self._setpoint_idle.wait(timeout=rem)
                still_in_flight = self._setpoint_completed_seq < wait_for_call_seq

            if wait_for_call_seq > 0 and not still_in_flight:
                exec_st = self.execution_status()
                impl_st = (self.impl.status() or {}) if hasattr(self.impl, "status") else {}
                exec_running = bool(exec_st.get("running"))
                evidence = res.get("stop_evidence") or impl_st.get("stop_evidence") or evidence
                stop_confirmed = bool(res.get("stop_confirmed")) or (
                    isinstance(evidence, dict) and evidence.get("stop_confirmed") is True
                )
                if (
                    getattr(self.impl, "held", False)
                    or impl_st.get("fallen") is True
                    or impl_st.get("safety_breach") is True
                ):
                    hold_res = self.hold("preempt_escalation") if not getattr(self.impl, "held", False) else impl_st
                    hold_ev = (
                        (hold_res.get("stop_evidence") if isinstance(hold_res, dict) else None)
                        or {"stop_confirmed": bool(isinstance(hold_res, dict) and hold_res.get("stop_confirmed"))}
                    )
                    return 200, {
                        "ok": False,
                        "escalated_to_hold": True,
                        "held": True,
                        "mode": mode,
                        "control_generation": gen,
                        "stop_confirmed": bool(hold_ev.get("stop_confirmed")),
                        "stop_evidence": hold_ev,
                        "message": "Preempt detected safety breach; escalated to hold",
                    }

            if (
                still_in_flight
                or exec_running
                or (isinstance(evidence, dict) and evidence.get("stop_confirmed") is False and not stop_confirmed)
            ):
                hold_res = self.hold("preempt_escalation")
                hold_ev = (
                    (hold_res.get("stop_evidence") if isinstance(hold_res, dict) else None)
                    or (self.impl.status() or {}).get("stop_evidence")
                    or {"stop_confirmed": bool(isinstance(hold_res, dict) and hold_res.get("stop_confirmed"))}
                )
                return 200, {
                    "ok": False,
                    "escalated_to_hold": True,
                    "held": True,
                    "mode": mode,
                    "control_generation": gen,
                    "stop_confirmed": bool(hold_ev.get("stop_confirmed")),
                    "stop_evidence": hold_ev,
                    "message": "Preempt timed out waiting for stop confirmation; escalated to hold",
                }

            if was_running and preempt_impl is None:
                with self._control_lock:
                    if not self._stopping and not getattr(self.impl, "held", False) and self._control_token is not None:
                        self.stop.clear()

            return 200, {
                "ok": True,
                "escalated_to_hold": False,
                "held": bool(getattr(self.impl, "held", False)),
                "mode": mode,
                "control_generation": gen,
                "stop_confirmed": stop_confirmed or (evidence is None),
                "stop_evidence": evidence or {"stop_confirmed": True},
                "message": str(res.get("message") or f"Preempted ({mode})"),
            }
        finally:
            with self._control_lock:
                self._preempting = max(0, self._preempting - 1)

    def _on_setpoint_deadman_expired(
        self, expected_token: str | None, expected_gen: int, exec_id: str, seq: int
    ) -> None:
        with self._control_lock:
            if (
                not self._setpoint_active
                or self._setpoint_exec_id != exec_id
                or self._setpoint_seq.get(exec_id) != seq
                or self._control_generation != expected_gen
                or (self.require_control and self._control_token != expected_token)
            ):
                return
            self._setpoint_active = False
            self._setpoint_timer = None
            self._cancel_epoch += 1
        self.cancel("deadman_ttl_expired", expected=expected_token if self.require_control else None)

    def setpoint(
        self,
        *,
        token: str | None = None,
        generation: int | None = None,
        execution_id: str = "",
        seq: int = 0,
        ttl_ms: float = 0.0,
        target: dict | None = None,
        latest_frame_seq: int | None = None,
        action: str | None = None,
        dof_groups: list[str] | tuple[str, ...] | None = None,
        lease_id: str | None = None,
    ) -> tuple[int, dict]:
        if type(seq) is not int or seq < 0:
            return 400, {"ok": False, "message": "seq must be a non-negative integer"}
        if type(ttl_ms) not in (int, float) or isinstance(ttl_ms, bool) or not math.isfinite(ttl_ms) or ttl_ms <= 0:
            return 400, {"ok": False, "message": "ttl_ms must be finite and positive"}
        if not isinstance(target, dict):
            return 400, {"ok": False, "message": "target must be an object"}
        canonical_groups: tuple[str, ...] | None = None
        if dof_groups is not None:
            if isinstance(dof_groups, (str, bytes)) or not isinstance(dof_groups, (list, tuple)) or not dof_groups:
                return 400, {"ok": False, "message": "dof_groups must be a non-empty list of DoFGroup names"}
            try:
                canonical_groups = tuple(g.value for g in canonical_dof_order(dof_groups))
            except ValueError as exc:
                return 400, {"ok": False, "message": str(exc)}
        clean_lease_id: str | None = None
        if lease_id is not None:
            if not isinstance(lease_id, str) or not 1 <= len(lease_id.strip()) <= 128:
                return 400, {"ok": False, "message": "lease_id must be a non-empty string up to 128 characters"}
            clean_lease_id = lease_id.strip()
        exec_id = str(execution_id or "default")
        ttl_s = float(ttl_ms) / 1000.0

        with self._setpoint_call_lock:
            if getattr(self.impl, "held", False):
                return 409, {"ok": False, "held": True, "message": "the runtime is held"}

            with self._control_lock:
                if self._stopping:
                    return 409, {"ok": False, "message": "Setpoint rejected while stopping/preempting"}
                if self._preempting > 0:
                    return 409, {"ok": False, "message": "Setpoint rejected while stopping/preempting"}
                if self.require_control:
                    if not token or token != self._control_token or time.monotonic() >= self._control_deadline:
                        return 401, {"ok": False, "message": "stale or missing control token"}
                    if type(generation) is not int or generation != self._control_generation:
                        return 409, {"ok": False, "message": "stale control generation"}
                    if self._action_budget <= 0 or not self._allowed_actions:
                        return 409, {"ok": False, "message": "action budget exhausted"}
                    if action is not None and action not in self._allowed_actions:
                        return 403, {"ok": False, "message": "action outside control scheme"}
                elif generation is not None and (type(generation) is not int or generation != self._control_generation):
                    return 409, {"ok": False, "message": "stale control generation"}

                if not self.armed:
                    return 403, {"ok": False, "message": "the body is not armed"}

                last_seq = self._setpoint_seq.get(exec_id, -1)
                if seq <= last_seq:
                    return 409, {"ok": False, "message": "stale setpoint seq", "seq": last_seq}

                expected_token = self._control_token
                expected_gen = self._control_generation
                entry_cancel_epoch = self._cancel_epoch
                entry_preempt_epoch = self._preempt_epoch
                entry_hold_epoch = self._hold_epoch
                entry_arm_epoch = self._arm_epoch
                entry_invoke_epoch = self._invoke_epoch
                entry_commit_gen = self._setpoint_commit_gen
                setpoint_impl = self._protocol_impl("setpoint")
                preempt_impl = self._protocol_impl("preempt")
                self._setpoint_call_seq += 1
                call_id = self._setpoint_call_seq

            will_fence_preempt = False
            will_fence_cancel = False
            try:
                if setpoint_impl is not None:
                    try:
                        sp_kwargs: dict[str, Any] = {
                            "execution_id": exec_id,
                            "seq": seq,
                            "ttl_ms": float(ttl_ms),
                            "target": dict(target),
                            "latest_frame_seq": latest_frame_seq,
                        }
                        if canonical_groups is not None or clean_lease_id is not None:
                            sig = inspect.signature(setpoint_impl.setpoint)
                            has_var_kw = any(
                                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                            )
                            if canonical_groups is not None and (has_var_kw or "dof_groups" in sig.parameters):
                                sp_kwargs["dof_groups"] = list(canonical_groups)
                            if clean_lease_id is not None and (has_var_kw or "lease_id" in sig.parameters):
                                sp_kwargs["lease_id"] = clean_lease_id
                        res = setpoint_impl.setpoint(**sp_kwargs)
                    except Exception as exc:
                        return 409, {"ok": False, "message": str(exc)}
                    if isinstance(res, dict) and res.get("ok") is False:
                        return 409, res

                held_now = bool(getattr(self.impl, "held", False))
                with self._control_lock:
                    cancelled = (
                        self._stopping
                        or self._cancel_epoch != entry_cancel_epoch
                        or not self.armed
                        or held_now
                        or self._control_generation != expected_gen
                        or (
                            self.require_control
                            and (
                                not token
                                or token != self._control_token
                                or time.monotonic() >= self._control_deadline
                            )
                        )
                    )
                    budget_exhausted = self.require_control and self._action_budget <= 0
                    action_disallowed = self.require_control and (
                        not self._allowed_actions
                        or (action is not None and action not in self._allowed_actions)
                    )
                    preempted = self._preempting > 0 or self._preempt_epoch != entry_preempt_epoch
                    cross_exec_conflict = (
                        self._setpoint_commit_gen != entry_commit_gen
                        and self._setpoint_active
                        and self._setpoint_exec_id != exec_id
                    )
                    stale_seq = seq <= self._setpoint_seq.get(exec_id, -1)

                    if (
                        not cancelled
                        and not budget_exhausted
                        and not action_disallowed
                        and not preempted
                        and not cross_exec_conflict
                        and not stale_seq
                    ):
                        self._cancel_setpoint_timer_locked()
                        self._setpoint_commit_gen += 1
                        self._setpoint_seq[exec_id] = seq
                        self._setpoint_exec_id = exec_id
                        self._setpoint_active = True
                        self._setpoint_last_target = dict(target)
                        self._setpoint_last_dof_groups = canonical_groups
                        self._setpoint_last_lease_id = clean_lease_id
                        self._setpoint_deadline = time.monotonic() + ttl_s
                        timer = threading.Timer(
                            ttl_s,
                            self._on_setpoint_deadman_expired,
                            args=(expected_token, expected_gen, exec_id, seq),
                        )
                        timer.daemon = True
                        self._setpoint_timer = timer
                        timer.start()
                        reply: dict[str, Any] = {
                            "ok": True,
                            "execution_id": exec_id,
                            "seq": seq,
                            "ttl_ms": float(ttl_ms),
                            "control_generation": expected_gen,
                        }
                        if canonical_groups is not None:
                            reply["dof_groups"] = list(canonical_groups)
                        if clean_lease_id is not None:
                            reply["lease_id"] = clean_lease_id
                        return 200, reply

                    if preempted and not cancelled:
                        will_fence_preempt = True
                        self._setpoint_fencing += 1
                    elif cancelled:
                        if (
                            not held_now
                            and self._hold_epoch == entry_hold_epoch
                            and self._arm_epoch == entry_arm_epoch
                            and self._invoke_epoch == entry_invoke_epoch
                            and self._control_generation == expected_gen
                            and hasattr(self.impl, "cancel_current")
                        ):
                            will_fence_cancel = True
                            self._setpoint_fencing += 1

                if will_fence_preempt:
                    if preempt_impl is not None:
                        escalate_needed = False
                        try:
                            fence_res = preempt_impl.preempt(mode="early_stop", reason="setpoint_fenced") or {}
                        except Exception:
                            escalate_needed = True
                        else:
                            if isinstance(fence_res, dict) and (
                                fence_res.get("safety_breach") is True
                                or fence_res.get("fallen") is True
                                or fence_res.get("reason") in ("safety_breach", "fallen")
                                or fence_res.get("ok") is False
                            ):
                                escalate_needed = True
                        if escalate_needed:
                            held_before_escalate = bool(getattr(self.impl, "held", False))
                            with self._control_lock:
                                should_escalate = (
                                    self._hold_epoch == entry_hold_epoch
                                    and self._arm_epoch == entry_arm_epoch
                                    and not held_before_escalate
                                )
                            if should_escalate:
                                self.hold("preempt_escalation")
                    elif hasattr(self.impl, "cancel_current"):
                        try:
                            self.impl.cancel_current("setpoint_fenced")
                        except Exception:
                            pass
                    return 409, {"ok": False, "message": "Setpoint rejected while stopping/preempting"}

                if cancelled:
                    if will_fence_cancel:
                        try:
                            self.impl.cancel_current("setpoint_fenced")
                        except Exception:
                            pass
                    return 409, {"ok": False, "held": held_now, "message": "Setpoint rejected while stopping/preempting"}

                if budget_exhausted:
                    return 409, {"ok": False, "message": "control action budget exhausted"}

                if action_disallowed:
                    return 409, {"ok": False, "message": "action not permitted by active control scheme"}

                return 409, {"ok": False, "message": "stale or superseded setpoint"}
            finally:
                with self._control_lock:
                    if will_fence_preempt or will_fence_cancel:
                        self._setpoint_fencing = max(0, self._setpoint_fencing - 1)
                    self._setpoint_completed_seq = call_id
                    self._setpoint_idle.notify_all()

    def reload_skills(self, payload: dict[str, Any] | SkillReloadRequest | None = None) -> tuple[int, dict[str, Any]]:
        """Atomically verify and hot-reload skill packages via the registered runtime callback."""
        callback = self._on_skills_reload
        if callback is None:
            reload_impl = self._protocol_impl("reload_skills")
            if reload_impl is not None:
                callback = reload_impl.reload_skills
        if callback is None:
            rev = self.capabilities_revision
            return 501, {
                "ok": False,
                "capabilities_revision": rev,
                "manifest_revision": rev,
                "message": "skill hot-reload callback is not registered on this runtime",
            }

        if isinstance(payload, SkillReloadRequest):
            req = payload
        elif isinstance(payload, dict):
            try:
                req = SkillReloadRequest.model_validate(payload)
            except ValidationError as exc:
                rev = self.capabilities_revision
                return 400, {
                    "ok": False,
                    "capabilities_revision": rev,
                    "manifest_revision": rev,
                    "message": f"invalid skill reload request: {exc}",
                }
        else:
            rev = self.capabilities_revision
            return 400, {
                "ok": False,
                "capabilities_revision": rev,
                "manifest_revision": rev,
                "message": "skill reload payload must be a JSON object",
            }

        with self._skills_reload_lock:
            manifest = req.manifest
            if req.package_dir is not None:
                pkg_dir = Path(req.package_dir)
                if pkg_dir.is_symlink() or not pkg_dir.is_dir():
                    rev = self.capabilities_revision
                    return 400, {
                        "ok": False,
                        "capabilities_revision": rev,
                        "manifest_revision": rev,
                        "message": f"skill package_dir must be a non-symlink directory: {req.package_dir}",
                    }
                if manifest is None:
                    json_manifest = pkg_dir / "skill.json"
                    yaml_manifest = pkg_dir / "skill.yaml"
                    manifest_file = (
                        json_manifest
                        if json_manifest.is_file()
                        else (yaml_manifest if yaml_manifest.is_file() else None)
                    )
                    if manifest_file is None:
                        rev = self.capabilities_revision
                        return 400, {
                            "ok": False,
                            "capabilities_revision": rev,
                            "manifest_revision": rev,
                            "message": "missing skill.json or skill.yaml in package_dir",
                        }
                    if manifest_file.is_symlink():
                        rev = self.capabilities_revision
                        return 400, {
                            "ok": False,
                            "capabilities_revision": rev,
                            "manifest_revision": rev,
                            "message": f"symlink manifest forbidden in package_dir: {manifest_file.name}",
                        }
                    try:
                        raw_text = manifest_file.read_text(encoding="utf-8")
                        if manifest_file.suffix == ".json":
                            parsed_manifest = json.loads(raw_text)
                        else:
                            import yaml
                            parsed_manifest = yaml.safe_load(raw_text)
                        manifest = SkillPackageManifest.model_validate(parsed_manifest)
                    except (OSError, ValueError, ValidationError, ImportError) as exc:
                        rev = self.capabilities_revision
                        return 400, {
                            "ok": False,
                            "capabilities_revision": rev,
                            "manifest_revision": rev,
                            "message": f"invalid {manifest_file.name} manifest: {exc}",
                        }
                if req.verify_sha256:
                    try:
                        manifest.verify_tree(pkg_dir)
                    except (SkillIntegrityError, ValueError) as exc:
                        rev = self.capabilities_revision
                        return 400, {
                            "ok": False,
                            "capabilities_revision": rev,
                            "manifest_revision": rev,
                            "message": f"skill package integrity check failed: {exc}",
                        }
                if req.manifest is None:
                    req = req.model_copy(update={"manifest": manifest})

            try:
                raw_result = callback(req)
            except (ValidationError, SkillIntegrityError, ValueError) as exc:
                rev = self.capabilities_revision
                return 400, {
                    "ok": False,
                    "capabilities_revision": rev,
                    "manifest_revision": rev,
                    "message": str(exc),
                }
            except Exception as exc:
                rev = self.capabilities_revision
                return 500, {
                    "ok": False,
                    "capabilities_revision": rev,
                    "manifest_revision": rev,
                    "message": f"skill reload callback error: {type(exc).__name__}: {exc}",
                }

            if isinstance(raw_result, SkillReloadResult):
                res_dict = raw_result.model_dump(mode="json")
            elif isinstance(raw_result, dict):
                res_dict = dict(raw_result)
            else:
                rev = self.capabilities_revision
                return 500, {
                    "ok": False,
                    "capabilities_revision": rev,
                    "manifest_revision": rev,
                    "message": "skill reload callback returned invalid result type",
                }

            if res_dict.get("ok") is not True:
                rev = self.capabilities_revision
                return 400, {
                    **res_dict,
                    "ok": False,
                    "capabilities_revision": rev,
                    "manifest_revision": rev,
                }

            refreshed_actions = self.actions()
            with self._control_lock:
                self._kinds = {td["name"]: td.get("kind", "primitive") for td in refreshed_actions}
                self.manifest_revision += 1
                new_rev = self.capabilities_revision

            return 200, {
                **res_dict,
                "ok": True,
                "capabilities_revision": new_rev,
                "manifest_revision": new_rev,
            }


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
                    "prepare_state": node.prepare_state, "manifest_revision": node.manifest_revision,
                    "capabilities_revision": node.capabilities_revision}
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
                node.close_timers()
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
                "capabilities_revision": node.capabilities_revision,
                "protocol_major": PROTOCOL_MAJOR, "protocol_minor": PROTOCOL_MINOR, "runtime_manifest": getattr(node, "manifest", {}),
                "control_transport": CONTROL_TRANSPORT,
                "safe_sensor_jpeg": bool(getattr(impl, "safe_sensor_jpeg", False)),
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
        if node.execution_status().get("running"):
            return {"ok": False, "message": "Confirm the old execution stopped before claiming control"}
        with node._control_lock:
            node._drain_setpoint_fencing_locked(min(1.0, node.stop_join_timeout_s))
            if node._stopping or node._preempting > 0 or node.setpoint_active():
                return {"ok": False, "message": "Wait for stop confirmation"}
            if not owner or not isinstance(generation, int) or generation <= node._control_generation:
                return {"ok": False, "message": "stale control generation"}
            if node._control_owner is not None and node._control_owner != owner:
                return {"ok": False, "message": "runtime belongs to another controller; restart the worker for a new instance"}
            node._control_owner, node._control_generation = owner, generation
            node._control_token = token
            node._allowed_actions = frozenset(allowed)
            node._control_deadline = time.monotonic() + duration
            node._action_budget = budget
            node._cancel_setpoint_timer_locked()
            node._cancel_control_expiry_timer_locked()
            node._setpoint_seq.clear()
            node._cancel_epoch += 1
            timer = threading.Timer(
                duration,
                node.cancel,
                args=("control_grant_expired",),
                kwargs={"expected": token},
            )
            timer.daemon = True
            timer.name = "control-expiry"
            node._control_expiry_timer = timer
            timer.start()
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
                        "manifest_revision": node.manifest_revision + 1,
                        "capabilities_revision": node.manifest_revision + 1, "epoch": node.epoch}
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
        with node._control_lock:
            node.invalidate_control()
            node.armed = False
            node._arm_epoch += 1
            node.prepare_state = "unprepared"
            node.manifest_revision += 1
        impl.close()
        return {"ok": True, "prepared": False}

    @app.post("/device/torque-off")
    def torque_off():
        with node._control_lock:
            node.invalidate_control()
            node.armed = False
            node._arm_epoch += 1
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
        status_res = node.execution_status()
        if node.setpoint_active() and not status_res.get("running"):
            status_res["running"] = True
            status_res.setdefault("execution_id", node._setpoint_exec_id)
        return status_res

    @app.post("/executions/preempt")
    def preempt(body: dict | None = None) -> JSONResponse:
        payload = body or {}
        gen = payload.get("generation", payload.get("control_generation"))
        code, res = node.preempt(
            mode=str(payload.get("mode", "early_stop")),
            reason=str(payload.get("reason", "preempt")),
            token=payload.get("token"),
            generation=gen,
        )
        return JSONResponse(status_code=code, content=res)

    @app.post("/executions/setpoint")
    def setpoint(body: dict | None = None) -> JSONResponse:
        payload = body or {}
        gen = payload.get("generation", payload.get("control_generation"))
        code, res = node.setpoint(
            token=payload.get("token"),
            generation=gen,
            execution_id=str(payload.get("execution_id") or ""),
            seq=payload.get("seq", -1),
            ttl_ms=payload.get("ttl_ms", 0),
            target=payload.get("target"),
            latest_frame_seq=payload.get("latest_frame_seq"),
            action=payload.get("action"),
            dof_groups=payload.get("dof_groups"),
            lease_id=payload.get("lease_id"),
        )
        return JSONResponse(status_code=code, content=res)

    @app.post("/skills/reload")
    def skills_reload(body: dict | None = None) -> JSONResponse:
        code, res = node.reload_skills(body)
        return JSONResponse(status_code=code, content=res)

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
