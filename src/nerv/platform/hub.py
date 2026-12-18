"""The hub: everything the CLI and the HTTP backend share.

Registry + launcher + sessions + gate + node clients, and the two operations that matter:
create a session (compatibility → launch → trust) and run a turn (epoch check → Turn).
"""
from __future__ import annotations

import queue
import threading
import time
import uuid
import hashlib
import json
from functools import wraps
from typing import Callable, Iterator

from .. import config

from ..nerve import operator as op
from . import interrupt, messages
from .client import RemoteBody, RemoteTool, WorldControl
from .gate import SafetyGate
from .launcher import Launcher
from .registry import Registry
from .registry.compat import check as compat_check
from ..brain_core.execution import ExecutionTurn as Turn
from .session import SessionStore
from .session import log as slog
from .scene_tests import SceneTests


def resolve_world_spec(hub, world_id: str | None):
    """Resolve a static scene name or Brain Core world_<hex> instance ID to its WorldSpec."""
    if not world_id:
        return None
    spec = hub.registry.worlds.get(world_id)
    if spec is not None:
        return spec
    projects = getattr(hub, "project_service", None)
    if projects is not None and getattr(projects, "worlds", None) is not None:
        try:
            record = projects.worlds.get(world_id)
            scene = record.get("world") if isinstance(record, dict) else ""
            if scene and scene in hub.registry.worlds:
                return hub.registry.worlds[scene]
        except (KeyError, ValueError, OSError):
            pass
    for handle in hub.launcher.nodes.values():
        if (handle.name == f"shared_world:{world_id}"
                or handle.name.startswith(f"world:{world_id}/")
                or handle.meta.get("world") == world_id):
            scene = (handle.meta.get("scene")
                     or (handle.meta.get("configuration") or {}).get("world")
                     or "")
            if scene and scene in hub.registry.worlds:
                return hub.registry.worlds[scene]
    return None


def _node_lifecycle(method):
    """Serialize launch/stop operations without delaying emergency controls."""
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._node_lock:
            if self._shutting_down:
                raise ValueError("NERV is shutting down")
            return method(self, *args, **kwargs)
    return locked


class Nerv:
    def __init__(self, registry: Registry | None = None, store: SessionStore | None = None,
                 gate: SafetyGate | None = None, launcher: Launcher | None = None) -> None:
        self.registry = registry or Registry()
        self.store = store or SessionStore()
        from .projects import ProjectStore
        self.project_store = ProjectStore()
        self.gate = gate or SafetyGate()
        self.launcher = launcher or Launcher(self.registry)
        self._bodies: dict[str, RemoteBody] = {}
        self._worlds: dict[str, WorldControl] = {}
        self._tools: dict[str, RemoteTool] = {}
        self._brains: dict = {}
        self._node_lock = threading.RLock()
        self._arm_locks: dict[str, threading.RLock] = {}
        self._arm_locks_guard = threading.Lock()
        self.scene_tests = SceneTests(self)
        self._shutting_down = False
        self._runs: dict[str, threading.Event] = {}
        self._runs_lock = threading.RLock()
        self._voice_confirmations: set[tuple[str, str]] = set()
        self._bound_runtime: tuple | None = None
        self._control_owner = uuid.uuid4().hex
        self._control_generation = 0
        self._body_generations: dict[str, int] = {}
        for session in self.store.all():
            if session.body:
                self.store.set_armed(session.id, False)
                self.store.set_status(session.id, op.SESSION_RECONNECT)
            memory = self.store.memory(session.id)
            before = len(memory.events())
            memory.recover_runs()
            if len(memory.events()) > before:
                self.store.set_armed(session.id, False)
                if session.body:
                    self.store.set_status(session.id, op.SESSION_RECONNECT)
                self.store.append(session.id, {"role": "assistant", "brain": "operator",
                    "text": "Host restarted: unfinished execution outcome is unknown. No actions were replayed; reconnect and observe before any new task."})
        from .control_schemes import SchemeStore
        self.schemes = SchemeStore()
        from .robot_tasks import RobotTasks
        self.tasks = RobotTasks(self)
        from .world_controls import WorldControls
        self.world_controls = WorldControls(self)
        self._agent_serial: dict[str, threading.Lock] = {}

    def new_role_model(self, name, effort=..., frozen_spec=None):
        raise ValueError("Internal AI agents were retired in 0.9.1; connect an external Agent through Brain Core")

    def claim_robot(self, sid, *, allowed_actions=None, max_runtime_s=None, action_budget=None):
        session = self.store.get(sid)
        if error := self._control_error(session):
            raise ValueError(error["message"])
        with self.body_control_lock(session.body):
            self._control_generation += 1
            token = uuid.uuid4().hex
            client = self.body_client(session.body)
            if client is None:
                raise ValueError("Robot is unavailable")
            result = client.post("/control/claim", {"token": token, "owner": self._control_owner,
                                                   "generation": self._control_generation,
                                                   "allowed_actions": allowed_actions or [],
                                                   "max_runtime_s": max_runtime_s or config.TURN_TIME_BUDGET_S,
                                                   "action_budget": action_budget or 1})
            if not result.get("ok"):
                raise ValueError("Runtime refused control")
            self._body_generations[sid] = self._control_generation
            return token

    def claim_generation(self, sid: str) -> int:
        return int(self._body_generations.get(sid, 1))

    def stop_robot(self, sid, expected_control=None):
        from .. import config
        session = self.store.get(sid)
        # An exact Runtime token is already scoped to its execution generation.
        # Stopping it must not depend on a separate World probe succeeding.
        if expected_control is None:
            if error := self._control_error(session):
                return error
        client = self.body_client(session.body) if session.body else None
        if client is None:
            return {"ok": not session.body, "message": "Robot unavailable"}
        result = client.post("/stop", {"expected_control": expected_control} if expected_control else {})
        if not result.get("ok"):
            return result
        deadline = time.monotonic() + config.SCENE_ENTRY_TIMEOUT_S
        while time.monotonic() < deadline:
            status = client.post("/executions/status")
            if status.get("running") is False:
                return {**result, "ok": True, "execution_stopped": True,
                        "message": "Execution ended; inspect stop_confirmed for physical stopping"}
            time.sleep(config.SCENE_ENTRY_POLL_S)
        return {"ok": False, "message": "Stop requested but execution termination is unconfirmed"}

    def stop_reply(self, sid):
        with self._runs_lock:
            if token := self._runs.get(sid):
                token.set()

    # -- node clients ---------------------------------------------------------------------
    def body_client(self, name: str) -> RemoteBody | None:
        h = self.launcher.nodes.get(f"body:{name}")
        if h is None:
            return None
        trust_key = None
        if not h.attached:
            robot_profile = h.meta.get("robot_profile")
            mode = h.meta.get("mode")
            if robot_profile and mode:
                trust_key = f"body:{robot_profile}:{mode}"
        expected_trust_key = trust_key or f"body:{name}"
        c = self._bodies.get(name)
        if c is None or c.base != h.url or c.trust_key != expected_trust_key:
            c = RemoteBody(name, h.url, trust_key=trust_key)
            self._bodies[name] = c
        return c

    def world_client(self, world: str, body: str) -> WorldControl | None:
        h = self.launcher.nodes.get(f"world:{world}/{body}")
        if h is None:
            return None
        key = f"{world}/{body}"
        c = self._worlds.get(key)
        if c is None or c.base != h.url:
            c = WorldControl(key, h.url)
            self._worlds[key] = c
        return c

    def tool_client(self, name: str) -> RemoteTool | None:
        h = self.launcher.nodes.get(f"tool:{name}")
        if h is None:
            return None
        c = self._tools.get(name)
        if c is None or c.base != h.url:
            c = RemoteTool(name, h.url)
            self._tools[name] = c
        return c

    def node_client(self, key: str):
        kind, _, name = key.partition(":")
        if kind == "body":
            return self.body_client(name)
        if kind == "tool":
            return self.tool_client(name)
        return None

    def brain(self, name: str):
        raise ValueError("Internal AI agents were retired in 0.9.1; connect an external Agent through Brain Core")

    @_node_lifecycle
    def stop_simulation(self, key: str, expected_world: str, expected_epoch: str,
                        session_id: str | None = None) -> dict:
        """Stop an owned body/world pair; retain every session and observation."""
        handle = self.launcher.nodes.get(key)
        if handle is None or handle.kind != "body":
            raise ValueError("select a running body node")
        body = key.partition(":")[2]
        world = handle.meta.get("world", "")
        if (not expected_epoch or world != expected_world or handle.meta.get("epoch") != expected_epoch):
            raise ValueError("the simulation changed; refresh the page before stopping it")
        if session_id:
            session = self.store.get(session_id)
            if session.body != body or session.world != world or self._control_error(session):
                raise ValueError("this session no longer controls the simulation; refresh the page")
        world_spec = resolve_world_spec(self, world)
        if not world or world_spec is None or world_spec.kind != "sim":
            raise ValueError("only a local simulated body and world can be stopped here")
        world_key = f"world:{world}/{body}"
        pair = [key, world_key]
        for node_key in pair:
            node = self.launcher.nodes.get(node_key)
            if node is None or node.attached or node.proc is None:
                raise ValueError("cannot stop an incomplete or externally managed simulation")
        frozen = []
        for session in self.store.all():
            if session.body == body and (session.status != op.SESSION_FROZEN or session.armed):
                self.stop_reply(session.id)
                if token := self.tasks._tokens.get(session.id):
                    token.set()
                interrupt.request(session.id)
                session.status = op.SESSION_FROZEN
                session.armed = False
                self.store.save(session)
                self.scene_tests.interrupt(session.id)
                frozen.append(session.id)
        # Stop the command producer before physics, then discard cached clients.
        for node_key in pair:
            self.launcher.stop(node_key)
        if body_client := self._bodies.pop(body, None):
            body_client.close()
        if world_client := self._worlds.pop(f"{world}/{body}", None):
            world_client.close()
        self._bound_runtime = None
        for sid in frozen:
            if self.tasks._jobs.get(sid, {}).get("status") in {"starting", "running", "updating", "stopping"}:
                self.tasks._save(sid, status="cancelled", outcome="cancelled", message="Simulation instance ended")
        slog.record("operator", {"event": "simulation_stopped", "nodes": pair, "frozen": frozen})
        return {"ok": True, "stopped": pair, "frozen": frozen}

    def _control_error(self, s) -> dict | None:
        projects = getattr(self, 'project_service', None)
        if s.status == op.SESSION_ACTIVE and s.world_instance_id and projects is not None:
            world = projects.worlds.get(s.world_instance_id)
            if world.get('health', {}).get('state') == 'unknown':
                self.store.set_armed(s.id, False)
                return {'ok':False, 'reason':'health_unconfirmed',
                        'message':'World health is unconfirmed; motion remains disabled'}
        if s.status != op.SESSION_ACTIVE or not self._epoch_ok(s):
            status = self.store.get(s.id).status
            if status == op.SESSION_ACTIVE:
                return {'ok':False, 'reason':'health_unconfirmed',
                        'message':'Robot or World health is unconfirmed; read current state before retrying'}
            return {"ok": False, "message": messages.SESSION_NOT_ACTIVE.format(status=status)}
        return None

    # -- sessions ---------------------------------------------------------------------------
    @_node_lifecycle
    def new_session(self, brain: str, body: str | None, world: str | None,
                    sensors: list[str] | None = None, tools: list[str] | None = None,
                    mode: str = "sim", world_configuration: dict | None = None, *, operator_workspace=False,
                    project_id="", run_id="", project_revision=0) -> dict:
        if brain == "operator" and not operator_workspace:
            raise ValueError("Select a configured chat model; use the operator workspace for device operations")
        if body and any(s.world_instance_id and s.world == s.world_instance_id
                        and s.status == op.SESSION_ACTIVE for s in self.store.all()):
            raise ValueError("Use the allocated Brain in the active shared World")
        if body:
            from .robot_tasks import ACTIVE
            for previous in self.store.all():
                if previous.body == body and (self.tasks.snapshot(previous.id).get("task") or {}).get("status") in ACTIVE:
                    raise ValueError("Return to the running task before creating another robot session")
            from .module_jobs import jobs
            if any(job["state"] in ("queued", "running") for job in jobs()):
                raise ValueError("Wait for component installation before creating a robot instance")
        if brain != "operator":
            raise ValueError("Internal model sessions are retired; use a Brain instance")
        if world and not body:
            raise ValueError("a simulated world requires a robot profile")
        if world:
            mode = self.registry.world(world).kind
        if body and mode == "sim" and not world:
            raise ValueError("select a simulation world")
        if world_configuration and mode != "sim":
            raise ValueError("World configuration is simulation-only")
        from ..world.configuration import resolve_configuration
        values = resolve_configuration(self.registry.world(world).configuration, world_configuration or {}) if world else {}
        if world and self._bound_runtime:
            existing = self.world_client(world, body)
            if existing and (existing.health() or {}).get("configuration", {}).get("configuration", {}) != values:
                raise ValueError("End the current instance before changing world configuration")
        binding = (body, mode, world)
        if body and self._bound_runtime and self._bound_runtime != binding:
            raise ValueError("this NERV instance is bound to one robot/environment; close the instance before selecting another")
        epoch = ""
        tool_names = list(tools) if tools is not None else list(self.registry.tools)
        if body and world:
            bspec, wspec = self.registry.body(body), self.registry.world(world)
            ok, reason = compat_check(wspec, bspec)
            if not ok:
                raise ValueError(reason)
            self.launcher.check_body_binding(bspec, wspec)
            old_nodes = set(self.launcher.nodes)
            try:
                wh = self.launcher.ensure_world(wspec, bspec, values)
                self.launcher.ensure_body(bspec, wspec, wh)
                wc = self.world_client(world, body)
                epoch = wc.epoch() if wc else ""
                offered = set(wc.sensors()) if wc else set()
                bad = [s for s in (sensors or []) if s not in offered]
                if bad:
                    raise ValueError(f"world `{world}` does not publish sensor streams {bad}; it offers {sorted(offered)}")
            except Exception:
                for key in list(self.launcher.nodes):
                    if key not in old_nodes:
                        self.launcher.stop(key)
                        if key.startswith("world:"):
                            self._worlds.pop(key.removeprefix("world:"), None)
                        elif key.startswith("body:"):
                            self._bodies.pop(key.removeprefix("body:"), None)
                raise
        elif body:
            spec = self.registry.body(body)
            if mode not in spec.buses:
                raise ValueError("this robot has no registered binding for the selected environment")
            handle = self.launcher.ensure_runtime(spec, mode)
            epoch = str(handle.meta.get("epoch", ""))
        if body:
            self._bound_runtime = binding
        previous = [s for s in self.store.all() if s.body and s.status == op.SESSION_ACTIVE]
        enabled = False  # Every new session requires a fresh operator motion authorization.
        for old in previous:
            self.stop(old.id)
        for t in tool_names:
            try:
                self.launcher.ensure_tool(self.registry.tool(t))
            except Exception as e:
                slog.record("operator", {"event": "tool_launch_failed", "tool": t, "error": str(e)})
                tool_names = [x for x in tool_names if x != t]
        s, frozen = self.store.new(brain, body, world, sensors=sensors, tools=tool_names, epoch=epoch,
            project_id=project_id, run_id=run_id, project_revision=project_revision, mode=mode)
        s.mode, s.binding, s.armed = mode, f"{body}:{mode}:{world or ''}" if body else "", enabled
        s.project_id, s.run_id, s.project_revision = project_id, run_id, project_revision
        self.store.save(s)
        for sid in frozen:
            interrupt.request(sid)
            self.scene_tests.interrupt(sid)
        slog.record("operator", {"event": "session_new", "session": s.id, "brain": brain,
                                 "body": body, "world": world, "frozen": frozen})
        return s.summary()

    def body_control_lock(self, body: str):
        # Arming changes are ordered per body. Emergency stop and lease
        # interruption never take this lock or wait for a slow config request.
        with self._arm_locks_guard:
            return self._arm_locks.setdefault(body, threading.RLock())

    def arm(self, sid: str, armed: bool, *, _guard: Callable[[], None] | None = None) -> dict:
        with self.body_control_lock(self.store.get(sid).body):
            if _guard is not None:
                _guard()
            return self._set_armed(sid, armed)

    def _set_armed(self, sid: str, armed: bool) -> dict:
        s = self.store.get(sid)
        if error := self._control_error(s):
            return {**error, "armed": False}
        if not s.body:
            return {"ok": False, "armed": False, "message": "a conversation-only session has nothing to arm"}
        if armed and self.scene_tests.blocks(s.body):
            return {"ok": False, "armed": False, "message": "End scene testing before arming the body"}
        c = self.body_client(s.body)
        if c is None:
            return {"ok": False, "armed": False, "message": f"the body `{s.body}` is not reachable"}
        forwarded = c.set_config("armed", "true" if armed else "false")
        if not forwarded.get("ok"):
            return {"ok": False, "armed": s.armed, "body": forwarded,
                    "message": forwarded.get("message", "body refused the arming change")}
        self.store.set_armed(sid, armed)
        slog.record("operator", {"event": "arm", "session": sid, "armed": armed, "body": forwarded})
        return {"ok": True, "armed": armed, "body": forwarded}

    def stop(self, sid: str) -> None:
        self.stop_reply(sid)
        interrupt.request(sid)
        self.scene_tests.interrupt(sid)
        self.tasks.cancel(sid)

    # -- operator control plane: emergency stop (hold the pose), release, reset --------------
    def _operator_note(self, sid: str, event: str, text: str, **fields) -> None:
        """Log it and put a line in the session, so the brain sees what the operator did."""
        slog.record("operator", {"event": event, "session": sid, **fields})
        self.store.append(sid, {"role": "assistant", "brain": "operator", "text": text, "tool_calls": []})

    def estop(self, sid: str) -> dict:
        """Hold the pose now: interrupt the turn, stop the skill, latch the joints. Never a power cut."""
        with self._runs_lock:
            if sid in self._runs:
                self._runs[sid].set()
        interrupt.request(sid)
        with self.tasks._lock:
            self.tasks._generation[sid] = self.tasks._generation.get(sid, 0) + 1
            if token := self.tasks._tokens.get(sid):
                token.set()
        self.scene_tests.interrupt(sid)
        s = self.store.get(sid)
        if error := self._control_error(s):
            return error
        if not s.body:
            return {"ok": False, "held": False, "message": "a conversation-only session has no body to stop"}
        c = self.body_client(s.body)
        if c is None:
            return {"ok": False, "held": False, "message": f"the body `{s.body}` is not reachable"}
        res = c.hold("operator")
        self.store.set_armed(sid, False)
        self.store.set_core_task(sid, "")
        if sid in self.tasks._jobs:
            self.tasks._save(sid, status="cancelled" if res.get("ok") else "failed",
                             outcome="cancelled" if res.get("ok") else "unknown", message="Emergency stop", stop_result=res)
        self._operator_note(sid, "estop", messages.ESTOP_NOTE, body=res)
        return {"ok": bool(res.get("ok")), "held": bool(res.get("held", res.get("ok"))),
                "message": str(res.get("message", ""))}

    def release(self, sid: str) -> dict:
        s = self.store.get(sid)
        if error := self._control_error(s):
            return error
        if not s.body:
            return {"ok": False, "held": False, "message": "a conversation-only session has no body"}
        c = self.body_client(s.body)
        if c is None:
            return {"ok": False, "held": True, "message": f"the body `{s.body}` is not reachable"}
        res = c.release()
        if res.get("ok"):
            self.store.set_armed(sid, False)
            self.store.set_core_task(sid, "")
            self._operator_note(sid, "release", messages.RELEASE_NOTE, body=res)
        else:
            slog.record("operator", {"event": "release_refused", "session": sid, "body": res})
        return {"ok": bool(res.get("ok")), "held": bool(res.get("held", not res.get("ok"))),
                "message": str(res.get("message", ""))}

    def reset_world(self, sid: str) -> dict:
        """Reset the entire simulated scene, including passive objects, preserving its time phase."""
        import httpx
        s = self.store.get(sid)
        if error := self._control_error(s):
            return error
        if not (s.body and s.world):
            return {"ok": False, "message": "this session has no world to reset"}
        if s.mode != "sim":
            return {"ok": False, "message": "World control is simulation-only"}
        spec = resolve_world_spec(self, s.world)
        if spec is not None and self.world_controls._is_multi_robot_shared_world(s, spec):
            return {"ok": False, "message": "Per-robot reset is not supported in a shared multi-robot world; stop and restart the world instance instead."}
        interrupt.request(sid)
        self.tasks.cancel(sid, reason="World reset", strict=True)
        self.scene_tests.cancel(sid)
        wc = self.world_client(s.world, s.body)
        if wc is None:
            return {"ok": False, "message": f"the world `{s.world}` is not reachable"}
        try:
            descriptor = wc.control_get()
            res = wc.control_post({"instance_id": s.epoch, "revision": descriptor["revision"],
                                   "request_id": uuid.uuid4().hex, "command": "reset", "arguments": {}})
        except httpx.HTTPError as error:
            detail = ""
            if isinstance(error, httpx.HTTPStatusError):
                try:
                    detail = str((error.response.json() or {}).get("detail") or "")
                except ValueError:
                    detail = error.response.text.strip()
            msg = detail or f"World reset refused ({type(error).__name__})"
            slog.record("operator", {"event": "reset_refused", "session": sid, "error": msg})
            return {"ok": False, "message": msg, "body": None}
        body = None
        if res.get("ok"):
            c = self.body_client(s.body)
            body = c.release() if c is not None else None
            self.store.set_armed(sid, False)
            if c:
                c.set_config("armed", "false")
            self._operator_note(sid, "reset_world", messages.RESET_NOTE, world=res, body=body)
        else:
            slog.record("operator", {"event": "reset_refused", "session": sid, "world": res})
        return {"ok": bool(res.get("ok")), "message": str(res.get("message", "")), "body": body}

    def _epoch_ok(self, s) -> bool:
        if not s.body:
            return True
        if not s.world:
            client = self.body_client(s.body)
            now = (client.health() or {}).get("epoch", "") if client else ""
            if not now or (s.epoch and now != s.epoch):
                self.store.set_status(s.id, op.SESSION_RECONNECT)
                self.store.set_armed(s.id, False)
                return False
            return True
        handle = self.launcher.nodes.get(f"body:{s.body}")
        if handle and handle.meta.get("world") and handle.meta["world"] != s.world:
            self.store.set_status(s.id, op.SESSION_RECONNECT)
            self.store.set_armed(s.id, False)
            return False
        wc = self.world_client(s.world, s.body)
        shared = bool(s.world_instance_id and s.world == s.world_instance_id)
        if wc is None:
            if shared:
                self.store.set_status(s.id, op.SESSION_RECONNECT)
                self.store.set_armed(s.id, False)
            return not shared
        health = wc.health()
        from .node_health import classify
        state, _ = classify(health, s.epoch)
        if state == 'unknown':
            self.store.set_armed(s.id, False)
            return False
        now = (health or {}).get('epoch', '')
        if state == 'failed':
            self.store.set_status(s.id, op.SESSION_RECONNECT)
            self.store.set_armed(s.id, False)
            slog.record("operator", {"event": "epoch_changed", "session": s.id, "was": s.epoch, "now": now})
            return False
        return True

    def binding_signature(self):
        if not self._bound_runtime:
            return None
        body, mode, world = self._bound_runtime
        client = self.body_client(body)
        health, state = (client.health(), client.status()) if client else (None, None)
        if not health or not state or (mode == "real" and not state.get("prepared")):
            return None
        payload = {"profile": self.registry.body(body).model_dump(), "mode": mode, "world": world,
                   "epoch": health.get("epoch"), "preparation": state.get("preparation", {}),
                   "runtime_manifest": health.get("runtime_manifest", {}),
                   "artifacts": [{k: v for k, v in policy.items() if k != "loaded"}
                                 for policy in state.get("policies", [])]}
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    # -- turns ------------------------------------------------------------------------------
    def _turn(self, sid: str, emit, token=None, operator=False) -> Turn:
        if not operator:
            raise ValueError("Internal AI agents are retired")
        s = self.store.get(sid)
        body = self.body_client(s.body) if s.body else None
        world = self.world_client(s.world, s.body) if s.world and s.body else None
        nodes = [self.tool_client(name) for name in s.agent_tools]
        return Turn(self.store, s, None, body, world, [n for n in nodes if n is not None], self.gate, emit,
                    world_name=s.world or "", current=(lambda: not token.is_set()) if token else None,
                    guard=self._runs_lock, control_token=getattr(token, "control_token", None))

    def _claim_run(self, sid, session, robot=True):
        with self._runs_lock:
            if self._shutting_down:
                raise ValueError("NERV is shutting down")
            if old := self._runs.get(sid):
                old.set()
            token = threading.Event()
            self._runs[sid] = token
            token.control_token = uuid.uuid4().hex
            self._control_generation += 1
            if body := self.body_client(session.body) if session.body and robot else None:
                claimed = body.post("/control/claim", {"token": token.control_token, "owner": self._control_owner,
                                                      "generation": self._control_generation,
                                                   "allowed_actions": self.schemes.get(session.control_scheme, session.control_scheme_revision).actions if session.control_scheme else [],
                                                      "max_runtime_s": config.TURN_TIME_BUDGET_S,
                                                      "action_budget": config.MAX_STEPS})
                if not claimed.get("ok"):
                    token.set()
                    raise RuntimeError("runtime refused the control generation")
            interrupt.clear(sid)
        return token

    def handle_stream(self, sid: str, text: str) -> Iterator[dict]:
        raise ValueError("Internal AI agents were retired in 0.9.1; connect an external Agent through Brain Core")

    def handle(self, sid: str, text: str) -> dict:
        events = list(self.handle_stream(sid, text))
        reply = ""
        stop = None
        for ev in events:
            if ev.get("type") == op.EV_REPLY:
                reply = ev.get("text", "")
                stop = ev.get("stop_reason")
        error = next(({"code": ev["code"], "message": ev["message"]} for ev in events if ev.get("type") == "model_error"), None)
        return {"reply": reply, "events": events, "stop_reason": stop, "error": error}

    def tool_sheet(self, sid: str) -> list[dict]:
        """The tools the brain would see in this session, with origin and kind — for the remote control."""
        s = self.store.get(sid)
        if s.status != op.SESSION_ACTIVE:
            return []
        turn = self._turn(sid, lambda ev: None, operator=True)
        out = []
        for spec in turn.tools():
            origin, node, _ = turn._routes[spec.name]
            out.append({"name": spec.name, "kind": spec.kind, "domain": "robot_actions" if origin == "body" else "agent_tools", "origin": origin, "node": getattr(node, "name", "session-memory"),
                        "description": spec.description, "parameters": spec.parameters})
        return out

    def teleop_stream(self, sid: str, name: str, arguments: dict) -> Iterator[dict]:
        """The operator calls one tool directly. Same gate, same nodes, same log as the brain —
        recorded in the session as a step taken by the operator so the brain sees it next turn."""
        from ..nerve.brain import CallTool
        s = self.store.get(sid)
        if s.body and self.scene_tests.blocks(s.body):
            yield {"type": op.EV_TOOL_RESULT, "name": name, "ok": False,
                   "message": "End scene testing before moving the body"}
            yield {"type": op.EV_DONE}
            return
        if s.status != op.SESSION_ACTIVE:
            yield {"type": op.EV_TOOL_RESULT, "name": name, "ok": False,
                   "message": messages.SESSION_NOT_ACTIVE.format(status=s.status)}
            yield {"type": op.EV_DONE}
            return
        if error := self._control_error(s):
            yield {"type": op.EV_TOOL_RESULT, "name": name, "ok": False,
                   "message": error['message']}
            yield {"type": op.EV_DONE}
            return
        token = threading.Event()
        q: queue.Queue = queue.Queue()
        def manual_event(event):
            if event.get("type") in (op.EV_TOOL_CALL, op.EV_TOOL_RESULT, op.EV_PROGRESS):
                self.store.memory(sid).append("robot_activity", {
                    "instance_id": s.epoch, "task_id": None, "execution_id": getattr(token, "control_token", None),
                    "version": None, "source": "system1", "requested_by": "operator", "type": event["type"],
                    "name": event.get("name"), "ok": event.get("ok"),
                    "text": event.get("message") or event.get("name", "")})
            q.put(event)
        turn = self._turn(sid, manual_event, token, operator=True)
        turn.tools()
        route = turn._routes.get(name)
        if (route and route[0] == "body" and "confirmation_id" in arguments
                and route[2].parameters.get("properties", {}).get("confirmation_id", {}).get("x-operator-transcript")):
            # Claim a voice confirmation before takeover. A repeated HTTP request must
            # never stop the execution it just started, even across overlapping requests.
            fields = route[2].parameters.get("properties", {})
            speech = fields.get("task", {}).get("x-speech-aliases", {})
            token_id, transcript = arguments.get("confirmation_id"), arguments.get("spoken_text")
            valid = (isinstance(token_id, str) and len(token_id) == 36 and isinstance(transcript, str)
                     and speech.get(transcript.strip().rstrip("。.!！?？").strip()) == arguments.get("task")
                     and arguments.get("task") in fields.get("task", {}).get("enum", []))
            if valid:
                try:
                    valid = str(uuid.UUID(token_id)) == token_id
                except ValueError:
                    valid = False
            with self._runs_lock:
                already_seen = valid and (sid, token_id) in self._voice_confirmations
                if valid and not already_seen:
                    self._voice_confirmations.add((sid, token_id))
            if not valid or already_seen:
                yield {"type": op.EV_TOOL_RESULT, "name": name, "ok": False,
                       "message": "Voice confirmation already received" if already_seen else "Invalid voice confirmation"}
                yield {"type": op.EV_DONE}
                return
        if route and route[0] == "body" and route[2].kind != "read":
            stopped = self.tasks.cancel(sid, reason="Manual control takeover", only_if_active=True)
            if not stopped.get("ok"):
                yield {"type": op.EV_TOOL_RESULT, "name": name, "ok": False, "message": stopped.get("message", "")}
                yield {"type": op.EV_DONE}
                return
            with self._runs_lock:
                if previous := self._runs.get(sid):
                    previous.set()
                self._runs[sid] = token
            try:
                token.control_token = self.claim_robot(sid, allowed_actions=[route[2].name])
                turn.control_token = token.control_token
                if token.is_set() or self._control_error(s):
                    raise ValueError('Manual execution context changed during control acquisition')
            except Exception as error:
                token.set()
                if control := getattr(token, 'control_token', None):
                    self.stop_robot(sid, expected_control=control)
                with self._runs_lock:
                    if self._runs.get(sid) is token:
                        self._runs.pop(sid)
                yield {"type":op.EV_TOOL_RESULT, "name":name, "ok":False, "message":str(error)}
                yield {"type":op.EV_DONE}
                return
        call_id = f"teleop-{int(time.time() * 1000)}"

        def _run():
            with slog.session_scope(sid):
                try:
                    interrupt.clear(sid)
                    turn.session.brain = "operator"
                    if route and route[0] == "body" and route[2].kind in ("primitive", "skill"):
                        turn.observe()
                    turn.call_tool(CallTool(call_id, name, arguments))
                except Exception as error:
                    q.put({"type": op.EV_TOOL_RESULT, "name": name, "ok": False, "message": str(error)})
                finally:
                    with self._runs_lock:
                        if self._runs.get(sid) is token:
                            self._runs.pop(sid, None)
                    q.put(None)

        th = threading.Thread(target=_run, daemon=True)
        th.start()
        yield {"type": op.EV_START, "brain": "operator", "model": "teleop"}
        while True:
            ev = q.get()
            if ev is None:
                break
            yield ev
        th.join()
        yield {"type": op.EV_DONE}

    def perceive(self, sid: str):
        s = self.store.get(sid)
        if not s.body or self._control_error(s):
            return None
        from .observe import assemble
        observation = assemble(self.body_client(s.body), self.world_client(s.world, s.body) if s.world else None,
                               s.sensors)
        # A stopped/rebound session must not receive an in-flight observation.
        return None if self._control_error(self.store.get(sid)) else observation

    def request_shutdown(self) -> None:
        self._shutting_down = True
        with self._runs_lock:
            for token in self._runs.values():
                token.set()
        with self.tasks._lock:
            for token in self.tasks._tokens.values():
                token.set()

    def shutdown(self) -> None:
        self.request_shutdown()
        from .project_api import shutdown as shutdown_projects
        shutdown_projects(self)
        self.tasks.shutdown()
        if hasattr(self.store, "close"):
            self.store.close()
        self.launcher.stop_all()
        for mapping in (self._bodies, self._tools, self._worlds):
            for client in list(mapping.values()):
                try:
                    client.close()
                except Exception:
                    pass
            mapping.clear()
