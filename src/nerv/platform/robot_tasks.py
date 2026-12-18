"""Journaled tasks using the operator-selected execution scheme."""
from __future__ import annotations

import collections
import threading
import time
import uuid

from .. import config
from ..brain_core.execution import ExternalExecution, object_schema
from .task_store import TaskStore

ACTIVE = frozenset({"starting", "running", "updating", "stopping"})
TERMINAL = frozenset({"finished", "cancelled", "failed", "interrupted"})


class RobotTasks:
    def __init__(self, hub):
        self.hub = hub
        self._lock = threading.RLock()
        self._operations = threading.RLock()
        self._session_operations = {}
        self._jobs = {}
        self._tokens = {}
        self._threads = {}
        self._external_turns = {}
        self._skill_history = {}  # (robot node, world epoch), independent of task restarts.
        self._generation = {}
        self._stopping = set()
        self._unknown_executions = {}
        self._progress_ring: dict[str, collections.deque[dict]] = {}
        self._last_progress_persist: dict[str, float] = {}
        self._pending_progress: dict[str, tuple[str, int, dict]] = {}
        self._motion_phases: dict[str, str] = {}
        self._setpoint_seqs: dict[tuple[str, str], int] = {}
        for session in hub.store.all():
            states = [e["data"] for e in hub.store.memory(session.id).events() if e["kind"] == "robot_task"]
            if states:
                state = dict(states[-1])
                self._jobs[session.id] = state
                if state["status"] in ACTIVE:
                    self._save(session.id, status="interrupted", outcome="unknown",
                               message="Host restarted; no task or action was replayed.")

    def _session_operation(self, sid):
        with self._operations:
            return self._session_operations.setdefault(sid, threading.RLock())

    def stopping(self, sid):
        with self._lock:
            return (sid in self._stopping or sid in self._unknown_executions
                    or self._jobs.get(sid, {}).get('status') == 'stopping')

    @staticmethod
    def capabilities():
        text = {"type": "string", "minLength": 1}
        version = {"type": "integer", "minimum": 1}
        return [
            ("start", "Start one independently supervised robot task.",
             object_schema({"goal": text, "constraints": {"type": "string"}}, ["goal"])),
            ("status", "Read current robot task progress without interrupting it.", object_schema()),
            ("update", "Stop the old execution and revise the current task. Does not retarget a fixed policy.",
             object_schema({"goal": text, "constraints": {"type": "string"}, "expected_version": version},
                           ["expected_version"])),
            ("cancel", "Cancel the task locally without waiting for a model response.", object_schema()),
        ]

    def _flush_pending_progress_locked(self, sid: str, task_id: str | None, version: int | None) -> None:
        pending = self._pending_progress.pop(sid, None)
        if pending is None:
            return
        p_task_id, p_version, payload = pending
        if task_id is not None and (p_task_id != task_id or (version is not None and p_version != version)):
            return
        self.hub.store.memory(sid).append("robot_activity", payload, durable=False)
        self._last_progress_persist[sid] = time.monotonic()

    def _save(self, sid, **fields):
        with self._lock:
            session = self.hub.store.get(sid)
            identity = {key: getattr(session, key, "") for key in ("brain_instance_id", "robot_instance_id", "world_instance_id", "run_id", "binding_generation", "world_generation", "robot_epoch")}
            identity["world_epoch"] = session.epoch
            previous = self._jobs.get(sid, {})
            if fields.get("task_id", previous.get("task_id")) != previous.get("task_id"):
                previous = {}
            identity["control_generation"] = fields.get("supervisor", previous.get("supervisor", {})).get("control_generation")
            state = {**previous, **fields, **identity, "updated_at": time.time()}
            self._flush_pending_progress_locked(sid, state.get("task_id"), state.get("version"))
            # Durable before it becomes visible or may authorize an action.
            self.hub.store.memory(sid).append("robot_task", state)
            self._jobs[sid] = state
            return dict(state)

    def event(self, sid, task_id, version, event):
        with self._lock:
            state = self._jobs.get(sid, {})
            if (state.get("task_id") != task_id or state.get("version") != version
                    or state.get("status") not in {"starting", "running", "updating"}):
                return
            kind = event.get("type", "")
            source = "system2" if kind in ("thinking", "reply", "perception", "start", "model_phase", "model_error") else "system1"
            # No image payloads or provider reasoning are sent to activity bubbles.
            payload = {**{key:state.get(key) for key in ("brain_instance_id","run_id","robot_instance_id","world_instance_id","binding_generation","world_generation","control_generation","robot_epoch","world_epoch")},
                       "task_id": task_id, "version": version,
                       "instance_id": state["instance_id"], "source": source,
                       "execution_id": event.get("execution_id"), "type": kind, "text": event.get("text") or event.get("message", ""),
                       "name": event.get("name", ""), "ok": False if kind == "model_error" else event.get("ok"),
                       "observation": event.get("state", {}).get("frame_seq")}
            if kind == "progress":
                ring = self._progress_ring.get(sid)
                if ring is None:
                    ring = collections.deque(maxlen=config.SIGNAL_LOG_MAXLEN)
                    self._progress_ring[sid] = ring
                ring.append({**payload, "time": time.time()})
                now = time.monotonic()
                last = self._last_progress_persist.get(sid)
                if last is None or (now - last) >= config.ROBOT_EVENTS_POLL_S:
                    self.hub.store.memory(sid).append("robot_activity", payload, durable=False)
                    self._last_progress_persist[sid] = now
                    self._pending_progress.pop(sid, None)
                else:
                    self._pending_progress[sid] = (task_id, version, payload)
                return
            self._flush_pending_progress_locked(sid, task_id, version)
            self.hub.store.memory(sid).append("robot_activity", payload)

    def active_task_header(self, sid: str) -> dict | None:
        with self._lock:
            state = self._jobs.get(sid)
            return dict(state) if state else None

    def progress_recent(self, sid: str) -> list[dict]:
        with self._lock:
            return list(self._progress_ring.get(sid, ()))

    def snapshot(self, sid, after=0):
        with self._lock:
            state = dict(self._jobs.get(sid, {}))
            if state:
                self._flush_pending_progress_locked(sid, state.get("task_id"), state.get("version"))
        events = self.hub.store.memory(sid).events()
        activity = [{"source": "host", "type": e["kind"], **e["data"], "seq": e["seq"], "time": e["time"]}
                    for e in events if e["seq"] > after and e["kind"] in ("robot_activity", "robot_task", "external_agent_activity")]
        return {"ok": True, "task": state or None, "events": activity,
                "cursor": events[-1]["seq"] if events else 0}

    def allow_operator_supervision(self, sid):
        state = self.active_task_header(sid) or {}
        if state.get("status") in ACTIVE and state.get("supervisor", {}).get("kind") == "external_agent":
            raise ValueError("External tasks require acknowledged Agent observations")
        if state.get("status") in ACTIVE and state.get("scheme", {}).get("template") != "fixed_policy":
            raise ValueError("Decision tasks use their own supervision")
        return True

    def invoke(self, sid, operation, arguments, current=lambda: True):
        if not current():
            raise ValueError("Agent decision superseded")
        if operation == "status":
            return self.snapshot(sid)
        if operation == "start":
            return self.start(sid, current=current, **arguments)
        if operation == "update":
            return self.update(sid, current=current, **arguments)
        if operation == "cancel":
            return self.cancel(sid)
        raise ValueError("unknown robot task operation")

    def start(self, sid, goal, constraints="", current=lambda: True, supervisor=None):
        with self._session_operation(sid):
            if self.hub._shutting_down:
                raise ValueError("NERV is shutting down")
            session = self.hub.store.get(sid)
            if not session.body or self.hub._control_error(session):
                raise ValueError("An active robot binding is required")
            if not goal.strip():
                raise ValueError("A task goal is required")
            if self.hub.scene_tests.blocks(session.body):
                raise ValueError("End scene testing before starting a task")
            if self._jobs.get(sid, {}).get("status") in ACTIVE:
                raise ValueError("Update or cancel the existing task first")
            with self._lock:
                if self.stopping(sid):
                    raise ValueError("Robot is still stopping")
                generation = self._generation.get(sid, 0)
            from .control_schemes import resolve
            if not session.control_scheme:
                raise ValueError("Select a control scheme before starting a task")
            scheme = resolve(self.hub, session, self.hub.schemes.get(session.control_scheme, session.control_scheme_revision))
            model = scheme["decision_model"]
            brain = None
            spec = getattr(getattr(brain, "llm", None), "spec", None)
            state = self._save(sid, model_config=spec.model_dump() if spec else None, task_id="task_" + uuid.uuid4().hex, instance_id=session.epoch,
                               goal=goal, constraints=constraints, supervisor=supervisor or {"kind": "operator"}, version=1, status="starting",
                               model=model, effort=scheme["effort"], scheme=scheme, outcome=None, message="Task accepted")
            self._launch(sid, state, brain, generation, current)
            state = dict(self._jobs[sid])
            return {"ok": state["status"] not in {"cancelled", "failed"}, "message": state["message"], "data": state}

    def _launch(self, sid, state, brain, generation, current=lambda: True):
        token = threading.Event()
        with self._lock:
            if self.hub._shutting_down or not current() or generation != self._generation.get(sid, 0) or self.stopping(sid):
                self._save(sid, status="cancelled", outcome="cancelled", message="Launch cancelled")
                return
            try:
                scheme = state["scheme"]
                token.allowed_actions = frozenset(scheme["actions"])
                token.action_budget = scheme["action_budget"]
                token.scheme_template = scheme["template"]
                token.deadman_ttl_ms = scheme.get("deadman_ttl_ms")
                token.last_skill = None
                token.control_token = self.hub.claim_robot(sid, allowed_actions=scheme["actions"],
                    max_runtime_s=scheme["max_runtime_s"], action_budget=scheme["action_budget"])
                claim_gen = getattr(self.hub, "claim_generation", None)
                token.runtime_generation = claim_gen(sid) if callable(claim_gen) else 1
            except Exception as error:
                self._save(sid, status="failed", outcome="not_started", message=str(error))
                return
            self._tokens[sid] = token
        if state["scheme"]["template"].startswith("external_"):
            try:
                return self._launch_external(sid, state, token)
            except Exception as error:
                token.set()
                stopped = self._stop_execution(sid, token)
                self._save(sid, status="failed", outcome="unknown", message=str(error), stop_result=stopped)
                return
        return self._launch_fixed(sid, state, token)

    def _launch_external(self, sid, state, token):
        """Reuse task grants and the existing gated dispatcher, with no model loop."""
        from . import interrupt
        interrupt.clear(sid)
        store = TaskStore(self.hub.store, sid, state["task_id"], "operator", state["goal"])
        turn = ExternalExecution(self.hub, store.get(sid), None,
                        lambda event: self.event(sid, state["task_id"], state["version"], event),
                        token, role="system2", store=store)
        turn.deadline = time.monotonic() + state["scheme"]["max_runtime_s"]
        turn.tools()
        with self._lock:
            if token.is_set() or self._tokens.get(sid) is not token:
                return
            self._external_turns[sid] = turn
            self._save(sid, status="running", message="Awaiting externally supervised actions")

        def expire():
            if not token.wait(max(0, turn.deadline - time.monotonic())):
                self.cancel(sid, reason="External task time limit reached", expected_token=token)
        thread = threading.Thread(target=expire, name=state["task_id"], daemon=True)
        self._threads[sid] = thread
        thread.start()

    def external_action(self, sid, task_id, version, action, arguments, observation, current=lambda: False):
        """Only the authenticated gateway calls this after checking its receipt."""
        from dataclasses import asdict
        from ..nerve.brain import CallTool
        with self._session_operation(sid):
            state = self._jobs.get(sid, {})
            turn = self._external_turns.get(sid)
            if (state.get("task_id") != task_id or state.get("version") != version
                    or state.get("status") != "running" or turn is None
                    or not state.get("scheme", {}).get("template", "").startswith("external_")):
                raise ValueError("External task identity changed or is no longer running")
            wire = next((name for name, route in turn._routes.items()
                         if route[0] == "body" and route[2].name == action
                         and action in turn.token.allowed_actions), None)
            if wire is None:
                raise ValueError("Action is outside the selected control scheme")
            execution = turn.robot.post("/executions/status")
            if execution.get("running") is not False or execution.get("ok") is False:
                with self._lock:
                    self._unknown_executions[sid] = {
                        'token': turn.token, 'worker': getattr(turn, '_action_worker', None)}
                self._stop_execution(sid, turn.token)
                raise ValueError("Current execution status does not confirm that the previous execution ended")
            turn.external_current = current
            turn._observation = dict(observation)
            with self._lock:
                self._motion_phases[sid] = "moving"
            result = asdict(turn.call_tool(CallTool(uuid.uuid4().hex, wire, arguments)))
            with self._lock:
                if self._motion_phases.get(sid) == "moving":
                    self._motion_phases[sid] = "settled" if result.get("ok") else "idle"
            if not turn.is_current():
                stopped = self._stop_execution(sid, turn.token)
                worker = getattr(turn, '_action_worker', None)
                if worker:
                    from .. import config
                    worker.join(timeout=config.BRIDGE_GRACE_S)
                transport_stopped = worker is None or not worker.is_alive()
                ended = turn.robot.post("/executions/status")
                execution_stopped = ended.get("running") is False and ended.get("ok") is not False
                if not transport_stopped or not execution_stopped or not stopped.get("ok"):
                    with self._lock:
                        self._stopping.add(sid)
                        self._unknown_executions[sid] = {'token': turn.token, 'worker': worker}
                result.update(ok=False, message="Execution context invalidated; inspect the stopping result")
                deadline_expired = time.monotonic() >= turn.deadline
                result["data"] = {**result.get("data", {}),
                    "execution_status": "timeout" if deadline_expired else "interrupted",
                    "timed_out": deadline_expired,
                    "reason": "task_deadline_expired" if deadline_expired else "context_invalidated",
                    "execution_stopped": execution_stopped, "transport_stopped": transport_stopped,
                    "stop_confirmed": stopped.get("stop_confirmed") is True,
                    "stop_state": stopped.get("stop_state", "stop_unconfirmed"), "stop_result": stopped}
                self.hub.store.memory(sid).append('robot_activity', {
                    'source':'host', 'type':'execution_interrupted', 'task_id':task_id,
                    'version':version, 'ok':False, 'data':result['data'],
                    **{key:state.get(key) for key in ('brain_instance_id','run_id','robot_instance_id',
                        'world_instance_id','binding_generation','world_generation','world_epoch',
                        'robot_epoch','control_generation')}})
            return result

    def _stop_execution(self, sid, token):
        try:
            result = self.hub.stop_robot(sid, expected_control=token.control_token)
        except Exception as error:
            result = {"ok": False, "message": str(error)}
        with self._lock:
            if not result.get("ok") and self._tokens.get(sid) is token:
                # A terminal journal entry is not confirmation that hardware stopped.
                # Only a confirmed operator stop or a new instance clears this block.
                self._stopping.add(sid)
        return result

    def _launch_fixed(self, sid, state, token):
        from ..brain_core.execution import ExecutionTurn as Turn
        from ..nerve.brain import CallTool
        session = self.hub.store.get(sid)
        robot = self.hub.body_client(session.body)
        # No provider, role model or synthetic model identity is created.
        store = TaskStore(self.hub.store, sid, state["task_id"], "operator", state["goal"])
        turn = Turn(store, store.get(sid), None, robot, None, [], self.hub.gate,
                    lambda event: self.event(sid, state["task_id"], state["version"], event),
                    time_budget_s=state["scheme"]["max_runtime_s"],
                    current=lambda: not token.is_set(), control_token=token.control_token)

        def work():
            try:
                with self._lock:
                    if token.is_set() or self._tokens.get(sid) is not token:
                        return
                    self._save(sid, status="running", message="Fixed policy is running; operator supervision required")
                from . import interrupt
                interrupt.clear(sid)
                turn.tools()
                native = state["scheme"]["actions"][0]
                wire = next(name for name, route in turn._routes.items() if route[0] == "body" and route[2].name == native)
                turn.observe()
                fields = turn._routes[wire][2].parameters.get("properties", {})
                arguments = {key: state["goal"] for key, field in fields.items()
                             if field.get("x-nerv-task-goal") is True}
                result = turn.call_tool(CallTool(uuid.uuid4().hex, wire, arguments))
                if not result.ok:
                    raise RuntimeError(result.message)
                execution = robot.post("/executions/status")
                self._save(sid, execution_id=execution.get("execution_id"))
                from .. import config
                while execution.get("running") and turn.is_current():
                    token.wait(config.BRIDGE_WATCHDOG_POLL_S)
                    execution = robot.post("/executions/status")
                if not token.is_set():
                    stopped = self._stop_execution(sid, token)
                    with self._lock:
                        if not token.is_set() and self._tokens.get(sid) is token:
                            self._save(sid, status="finished" if stopped.get("ok") and execution.get("state") != "failed" else "failed",
                                       outcome="unknown", execution=execution, stop_result=stopped,
                                       end_reason="time_limit" if time.monotonic() >= turn.deadline else execution.get("state", "execution_ended"),
                                       message="Policy execution ended; task success has not been verified")
            except Exception as error:
                if not token.is_set():
                    stopped = self._stop_execution(sid, token)
                    with self._lock:
                        if not token.is_set() and self._tokens.get(sid) is token:
                            self._save(sid, status="failed", outcome="unknown", message=str(error), stop_result=stopped)
        thread = threading.Thread(target=work, name=state["task_id"], daemon=True)
        self._threads[sid] = thread
        thread.start()

    def select_scheme(self, sid, scheme_id, revision=None):
        with self._session_operation(sid):
            if self._jobs.get(sid, {}).get("status") in ACTIVE or self.stopping(sid):
                raise ValueError("Stop the task and confirm termination before switching schemes")
            session = self.hub.store.get(sid)
            if session.status != "active":
                raise ValueError("Select an active session")
            scheme = self.hub.schemes.get(scheme_id, revision)
            if scheme.robot != (getattr(session, "robot_profile", "") or session.body) or scheme.mode != session.mode:
                raise ValueError("Scheme belongs to a different robot or environment")
            session.control_scheme, session.control_scheme_revision = scheme.id, scheme.revision
            self.hub.store.save(session)
            return session.summary()

    def cancel(self, sid, reason="Task cancelled", strict=False, *, expected_token=None, expected_task_id=None,
               direct_stop=False, expected_runtime_control=None, only_if_active=False):
        # Stop does not acquire the operation lock: it must preempt slow starts/model loads.
        with self._lock:
            if expected_task_id is not None and (self._jobs.get(sid, {}).get('task_id') != expected_task_id
                    or self._jobs.get(sid, {}).get('status') not in {'running', 'starting', 'updating'}):
                return {"ok": False, "superseded": True, "message": "Task cancellation was superseded"}
            # Admission and invalidation must be atomic: an old deadline may
            # resume after its task has been cancelled and replaced.
            if expected_token is not None and (expected_token.is_set() or self._tokens.get(sid) is not expected_token):
                return {"ok": False, "superseded": True, "message": "Task deadline was superseded"}
            state = dict(self._jobs.get(sid, {}))
            unknown = self._unknown_executions.get(sid)
            token = self._tokens.get(sid)
            active = state.get("status") in ACTIVE
            was_stopping = sid in self._stopping
            if only_if_active and not active and token is None and unknown is None and not was_stopping:
                pass_idle = True
            else:
                pass_idle = False
                self._generation[sid] = self._generation.get(sid, 0) + 1
                generation = self._generation[sid]
                self._stopping.add(sid)
                self._motion_phases[sid] = "idle"
                for k in [k for k in self._setpoint_seqs if k[0] == sid]:
                    self._setpoint_seqs.pop(k, None)
                self._external_turns.pop(sid, None)
                if token:
                    token.set()
                if active:
                    self._save(sid, status="stopping", message=reason)
        if pass_idle:
            # Verify no unmanaged runtime execution is physically active before skipping /stop.
            # Skipping /stop when already idle avoids latching a hold on balance-supervised runtimes.
            try:
                session = self.hub.store.get(sid)
                robot = self.hub.body_client(session.body) if session.body else None
                if robot is None:
                    return {"ok": True, "already_idle": True, "task": self._jobs.get(sid)}
                status = robot.post("/executions/status")
                if status.get("running") is False and status.get("ok") is not False:
                    return {"ok": True, "already_idle": True, "task": self._jobs.get(sid)}
            except Exception:
                pass
            return self.cancel(sid, reason=reason, strict=strict, direct_stop=direct_stop,
                               expected_runtime_control=expected_runtime_control, only_if_active=False)
        try:
            control = expected_runtime_control or (token.control_token if token else None)
            result = (self.hub.stop_robot(sid, expected_control=control)
                      if direct_stop and control else self.hub.stop_robot(sid))
        except Exception as error:
            result = {"ok": False, "message": str(error)}
        recovered = False
        if result.get('ok') and unknown:
            # A physical stop cannot erase newer evidence that its old command
            # transport/execution has not terminated. Recheck that exact barrier.
            try:
                worker = unknown['worker']
                if worker:
                    from .. import config
                    worker.join(timeout=config.BRIDGE_GRACE_S)
                robot = self.hub.body_client(self.hub.store.get(sid).body)
                execution = robot.post('/executions/status')
                recovered = (not (worker and worker.is_alive()) and execution.get('running') is False
                             and execution.get('ok') is not False)
            except Exception:
                recovered = False
        with self._lock:
            if recovered and self._unknown_executions.get(sid) is unknown:
                self._unknown_executions.pop(sid)
            if sid in self._unknown_executions:
                result = {**result, 'ok':False, 'execution_stopped':False,
                          'message':'Command termination remains unconfirmed; stopping barrier retained'}
            if generation == self._generation[sid]:
                if result.get("ok"):
                    self._stopping.discard(sid)
                if active and self._jobs.get(sid, {}).get("task_id") == state.get("task_id"):
                    self._save(sid, status="cancelled" if result.get("ok") else "failed",
                               outcome="cancelled" if result.get("ok") else "unknown",
                               message=reason if result.get("ok") else result.get("message", "Stop not confirmed"),
                               stop_result=result)
        if strict and not result.get("ok"):
            raise ValueError("Robot stop could not be confirmed")
        return {**result, "task": self._jobs.get(sid)}

    def motion_phase(self, sid: str) -> str:
        with self._lock:
            if self.stopping(sid):
                return "decelerating"
            return self._motion_phases.get(sid, "idle")

    def preempt(self, sid: str, task_id: str, version: int, mode: str = "early_stop") -> dict:
        """Softly preempt an active external action without acquiring _session_operation or revoking control."""
        if mode not in ("early_stop", "retarget"):
            raise ValueError("Unsupported preempt mode; expected 'early_stop' or 'retarget'")
        with self._lock:
            state = self._jobs.get(sid, {})
            token = self._tokens.get(sid)
            if (
                state.get("task_id") != task_id
                or state.get("version") != version
                or state.get("status") != "running"
                or token is None
            ):
                raise ValueError("External task identity changed or is no longer running")
            if self.stopping(sid):
                return {"ok": False, "superseded": True, "mode": mode, "message": "Task is already stopping"}
            self._motion_phases[sid] = "decelerating"
            ctrl_token = getattr(token, "control_token", None)
            rt_gen = getattr(token, "runtime_generation", 1)

        session = self.hub.store.get(sid)
        robot = self.hub.body_client(session.body) if session.body else None
        if robot is None:
            raise ValueError("Robot is unavailable")
        res = robot.post(
            "/executions/preempt",
            {
                "token": ctrl_token,
                "generation": rt_gen,
                "task_id": task_id,
                "version": version,
                "mode": mode,
            },
        )
        if not isinstance(res, dict):
            res = {"ok": False, "message": "Invalid preempt response"}
        with self._lock:
            current = self._jobs.get(sid, {})
            same_task_running = (
                current.get("task_id") == task_id
                and current.get("version") == version
                and current.get("status") == "running"
                and not self.stopping(sid)
            )
            if res.get("escalated_to_hold") or res.get("held") is True:
                if same_task_running or current.get("task_id") == task_id or current.get("status") != "running":
                    self._motion_phases[sid] = "idle"
            elif res.get("ok"):
                if same_task_running:
                    self._motion_phases[sid] = "settled"
                elif current.get("task_id") == task_id or current.get("status") != "running" or self.stopping(sid):
                    self._motion_phases[sid] = "idle"
            elif not same_task_running and (current.get("task_id") == task_id or current.get("status") != "running" or self.stopping(sid)):
                self._motion_phases[sid] = "idle"
        data = {
            **res,
            "held": bool(res.get("held", False)),
            "stop_confirmed": bool(res.get("stop_confirmed", res.get("ok", False))),
        }
        return {
            "ok": bool(res.get("ok", False)),
            "mode": mode,
            "message": str(res.get("message") or f"Preempted ({mode})"),
            "data": data,
        }

    def apply_setpoint(
        self,
        sid: str,
        *,
        execution_id: str,
        seq: int,
        ttl_ms: float,
        target: dict,
        latest_frame_seq: int | None = None,
        action: str | None = None,
    ) -> dict:
        with self._lock:
            state = self._jobs.get(sid, {})
            turn = self._external_turns.get(sid)
            token = self._tokens.get(sid)
            if (
                state.get("status") != "running"
                or turn is None
                or token is None
                or token.is_set()
                or self.stopping(sid)
                or not state.get("scheme", {}).get("template", "").startswith("external_")
            ):
                return {"ok": False, "error": "Start an external task before streaming setpoints"}
            if time.monotonic() >= turn.deadline:
                return {"ok": False, "error": "task_deadline_expired"}
            key = (sid, execution_id)
            last_seq = self._setpoint_seqs.get(key, -1)
            if seq <= last_seq:
                return {"ok": False, "error": "stale_seq", "seq": last_seq}
            if action is not None and action not in turn.token.allowed_actions:
                return {"ok": False, "error": "action_outside_scheme"}
            if not turn.token.allowed_actions:
                return {"ok": False, "error": "no_allowed_actions"}
            ctrl_token = getattr(token, "control_token", None)
            rt_gen = getattr(token, "runtime_generation", 1)
            robot = turn.robot

        session = self.hub.store.get(sid)
        if not session.armed:
            return {"ok": False, "error": "session_disarmed"}
        ok, reason = self.hub.gate.check(
            action or "setpoint",
            target,
            kind="primitive",
            origin="body",
            armed=session.armed,
        )
        if not ok:
            return {"ok": False, "error": reason}

        payload = {
            "token": ctrl_token,
            "generation": rt_gen,
            "execution_id": execution_id,
            "seq": seq,
            "ttl_ms": ttl_ms,
            "latest_frame_seq": latest_frame_seq,
            "target": target,
        }
        if action is not None:
            payload["action"] = action
        res = robot.post("/executions/setpoint", payload)
        if not isinstance(res, dict):
            return {"ok": False, "error": "invalid_runtime_response"}
        if res.get("ok") is False:
            return {**res, "ok": False}
        with self._lock:
            self._setpoint_seqs[key] = max(self._setpoint_seqs.get(key, -1), seq)
            self._motion_phases[sid] = "moving"
        return {**res, "ok": True, "execution_id": execution_id, "seq": seq}

    def update(self, sid, expected_version, goal=None, constraints=None, current=lambda: True):
        raise ValueError("Task goals are immutable; stop the task before starting a new one")

    def shutdown(self, timeout: float = 2.0) -> None:
        """Signal all task tokens and join bounded worker/deadline threads on Host exit."""
        with self._lock:
            tokens = list(self._tokens.values())
            threads = list(self._threads.values())
            self._external_turns.clear()
        for token in tokens:
            token.set()
        deadline = time.monotonic() + max(0.1, float(timeout))
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            if thread.is_alive() and remaining > 0:
                thread.join(timeout=remaining)
        with self._lock:
            for sid, thread in list(self._threads.items()):
                if not thread.is_alive():
                    self._threads.pop(sid, None)
            for sid in list(self._pending_progress.keys()):
                pending = self._pending_progress.pop(sid, None)
                if pending is not None:
                    try:
                        mem = self.hub.store.memory(sid)
                        mem.append("robot_activity", pending[2], durable=False)
                        if hasattr(self.hub.store, "mark_dirty"):
                            self.hub.store.mark_dirty(sid)
                        else:
                            mem.flush()
                    except Exception:
                        pass
