"""One LeRobot owner with shared camera sources and revocable native action dispatch."""
from __future__ import annotations

from contextlib import nullcontext

import io
import hashlib
import json
import threading
import time
from collections import deque
import math
import uuid
import re
import os

from nerv_runtime_sdk.policies import backend
from .device import DeviceSession
from .standard import CHANNELS, validate_manifest, validate_action
from pathlib import Path

from nerv_runtime_sdk.contracts import PolicyArtifact
from nerv_runtime_sdk.control import DispatchAuthority, ManagedExecutions


class LeRobotRuntime:
    guarded_dispatch = True
    safe_sensor_jpeg = True
    def __init__(self, profile, binding):
        self.profile, self.binding = profile, binding
        self.name, self.family, self.version = profile.id, profile.family, "1.2.0"
        self.settings = binding.configuration
        required = ("control_rate_hz", "max_runtime_s", "supervision_timeout_s", "cancel_timeout_s",
                    "watchdog_poll_s", "max_frame_age_s", "max_action_age_s", "policy_device", "jpeg_quality", "use_degrees")
        for key in required:
            if key not in self.settings:
                raise ValueError(f"runtime configuration requires {key}")
        for key in ("supervision_timeout_s", "cancel_timeout_s", "watchdog_poll_s", "max_frame_age_s", "max_action_age_s"):
            value = self.settings[key]
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"runtime configuration requires a finite positive {key}")
        jpeg_q = self.settings["jpeg_quality"]
        if type(jpeg_q) is not int or not 1 <= jpeg_q <= 100:
            raise ValueError("runtime configuration requires jpeg_quality between 1 and 100")
        self.dispatch = DispatchAuthority()
        self.execution = ManagedExecutions(
            self.dispatch, supervision_timeout_s=float(self.settings["supervision_timeout_s"]),
            cancel_timeout_s=float(self.settings["cancel_timeout_s"]),
            poll_s=float(self.settings["watchdog_poll_s"]))
        self._io = threading.RLock()
        self._lifecycle = threading.RLock()
        self._frames = threading.Lock()
        self._device = DeviceSession(self.settings)
        self._io = self._device.io
        self._runner = None
        self._policy_id = ""
        self._voice_confirmations = set()
        self._hold_writes = 0
        self._observations = deque(maxlen=64)  # Bounded receipts, not an image cache.
        self._sequence = 0
        self._last_acknowledged_sequence = 0
        self._observation_generation = 0
        self._instance = uuid.uuid4().hex
        self._decision_positions = {}
        self._last_action = None
        self._action_log = Path(os.environ.get("NERV_HOME", str(Path.home() / ".nerv"))) / "runtime-events" / f"{self._instance}.jsonl"
        self._artifacts = {}
        self.execution.on_stop = self._hold_measured
        for name, spec in profile.configuration.get("skills", {}).items():
            if spec.get("manifest"):
                artifact = PolicyArtifact(**json.loads(Path(spec["manifest"]).read_text(encoding="utf-8")))
                validate_manifest(artifact.model_dump())
                backend(artifact.format)
                self._artifacts[name] = artifact.model_dump()

    @property
    def held(self):
        return self.dispatch.held

    @property
    def _robot(self):
        return self._device.robot

    @_robot.setter
    def _robot(self, robot):
        self._device.robot = robot

    def prepare(self):
        with self._lifecycle:
            if self.held:
                raise RuntimeError("release the emergency stop before connecting")
            from . import LeRobotProvider
            source = LeRobotProvider().describe().source
            expected = self.settings.get("sdk_source_sha256")
            if expected and expected != source["sdk_source_sha256"]:
                raise RuntimeError("native SDK source differs from the frozen binding")
            self._preparation = {**self._device.prepare(), "source": source}
        return {"ok": True, "prepared": True, "preparation": self._preparation}

    def _connect_calibrated(self, robot):
        return self._device.connect_calibrated(robot)

    def _positions(self):
        return self._device.positions()

    def _capture(self):
        return self._device.capture()

    def _camera_frame(self, camera):
        return self._device.camera_frame(camera)

    def observe(self):
        if self._robot is None:
            return {"prepared": False}, []
        from PIL import Image
        with self._frames:
            generation = self._observation_generation
        raw, stamps = self._capture()
        captured_monotonic = time.monotonic() - max(time.perf_counter() - stamp for stamp in stamps.values())
        quality = int(self.settings["jpeg_quality"])
        images = []
        for name in self._robot.cameras:
            target = io.BytesIO()
            Image.fromarray(raw[name]).save(target, format="JPEG", quality=quality)
            images.append((f"camera:{name}", target.getvalue()))
        with self._frames:
            if generation != self._observation_generation:
                raise RuntimeError("Observation was superseded by a stop; acquire a new frame")
            self._sequence += 1
            sequence = self._sequence
            self._observations.append((sequence, captured_monotonic))
            self._decision_positions[sequence] = {k: v for k, v in raw.items() if k.endswith(".pos")}
            valid = {seq for seq, _ in self._observations}
            self._decision_positions = {seq: v for seq, v in self._decision_positions.items() if seq in valid}
        state = {"prepared": True, "joint_positions": {k: v for k, v in raw.items() if k.endswith(".pos")},
                 "frame_seq": sequence, "instance_id": self._instance, "observed_at": time.time(),
                 "camera_capture_clock": "perf_counter", "camera_captured_at_s": stamps,
                 "camera_age_s": {k: time.perf_counter() - v for k, v in stamps.items()},
                 "execution": self.execution.status(), "loaded_policy": self._policy_id}
        return state, images

    def sensor_names(self):
        return [f"camera:{name}" for name in self._robot.cameras] if self._robot else []

    def sensor_jpeg(self, sensor_id):
        if self._robot is None or sensor_id not in self.sensor_names():
            return None
        from PIL import Image
        key = sensor_id.split(":", 1)[1]
        frame, _stamp = self._camera_frame(self._robot.cameras[key])
        target = io.BytesIO()
        Image.fromarray(frame).save(target, format="JPEG", quality=int(self.settings["jpeg_quality"]))
        return target.getvalue()

    def supervision_sensors(self):
        return self.sensor_names()

    def stream_jpeg(self):
        sensors = self.sensor_names()
        return self.sensor_jpeg(sensors[0]) if sensors else None

    def policies(self):
        return [{"id": key, "format": value["format"], "conditions": value["conditions"],
                 "loaded": key == self._policy_id,
                 "artifact_signature": hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()}
                for key, value in self._artifacts.items()]

    def load_policy(self, policy_id):
        with self._lifecycle:
            if self.execution.status()["running"]:
                raise RuntimeError("cannot change policy during execution")
            if policy_id not in self._artifacts:
                raise ValueError("policy id is not registered for this robot")
            if self._runner is not None and hasattr(self._runner, "close"):
                self._runner.close()
            self._runner = None
            self._policy_id = ""
            artifact = self._artifacts[policy_id]
            self._runner = backend(artifact["format"])(artifact, self.settings["policy_device"])
            self._policy_id = policy_id
        return {"ok": True, "policy": policy_id}

    def set_armed(self, enabled):
        if enabled and self._robot is None:
            raise RuntimeError("prepare the device before enabling control")
        self.dispatch.enable(enabled)

    def actions(self):
        empty = {"type": "object", "properties": {}, "additionalProperties": False}
        result = self._primitive_actions()
        for name, spec in self.profile.configuration.get("skills", {}).items():
            instructions = self._artifacts.get(name, {}).get("task_instructions")
            parameters = empty
            if instructions:
                parameters = {"type": "object", "properties": {"task": {
                    "type": "string", "enum": instructions, "x-nerv-task-goal": True,
                    "x-speech-aliases": self._artifacts[name].get("task_aliases", {})}},
                    "required": ["task"], "additionalProperties": False}
                parameters["properties"].update({
                    "spoken_text": {"type": "string", "maxLength": 512, "x-operator-transcript": True},
                    "confirmation_id": {"type": "string", "format": "uuid", "x-operator-transcript": True},
                })
            result.append({"name": name, "description": spec["description"], "parameters": parameters, "kind": "skill"})
        for name, description, properties, required, kind in [
            ("execution_status", "Read the current execution state; stopping is not proof of task success.", {}, [], "read"),
            ("wait_execution", "Wait briefly, then observe again to supervise the running skill.",
             {"execution_id": {"type": "string"}, "seconds": {"type": "number", "minimum": 0,
              "maximum": float(self.settings["supervision_timeout_s"]) / 2}}, ["execution_id", "seconds"], "read"),
            ("cancel_execution", "End this execution. Does not return to an initial pose or claim task success.",
             {"execution_id": {"type": "string"}}, ["execution_id"], "control")]:
            result.append({"name": name, "description": description, "kind": kind,
                           "parameters": {"type": "object", "properties": properties, "required": required,
                                          "additionalProperties": False}})
        return result

    def invoke(self, name, *, _progress=None, _control_guard=nullcontext, **args):
        if name in ("read_state", "move_joints", "nudge_joints", "set_gripper"):
            return self._primitive(name, args, _control_guard)
        if name == "execution_status":
            return {"ok": True, "message": "Execution state", "data": self.execution.status()}
        if name == "wait_execution":
            value = self.execution.wait(args["execution_id"], float(args["seconds"]))
            return {"ok": True, "message": "Execution observation due", "data": value}
        if name == "cancel_execution":
            with _control_guard():
                if args["execution_id"] != self.execution.status().get("execution_id"):
                    raise ValueError("unknown execution")
                return self.cancel_current("agent_cancelled")
        if name not in self._artifacts:
            raise ValueError("unknown skill")
        from .policy import artifact_files
        artifact = self._artifacts[name]
        artifact_files(artifact)
        instructions = artifact.get("task_instructions")
        if instructions:
            if artifact["execution"]["policy_device"] != self.settings["policy_device"]:
                raise ValueError("selected inference device differs from the evaluated policy")
            if self._device.preparation.get("camera_colors") != {"top": "rgb", "wrist": "rgb"}:
                raise ValueError("evaluated policy expects two RGB cameras")
            if artifact["camera_convention"] != self._device.preparation.get("camera_convention"):
                raise ValueError("prepared camera views differ from the evaluated policy")
            if set(args) not in ({"task"}, {"task", "spoken_text", "confirmation_id"}) or args.get("task") not in instructions:
                raise ValueError("select exactly one registered task instruction")
            if "spoken_text" in args:
                transcript = args["spoken_text"]
                if not isinstance(transcript, str) or len(transcript) > 512:
                    raise ValueError("invalid operator transcript")
                key = transcript.strip().rstrip("。.!！?？").strip()
                if artifact.get("task_aliases", {}).get(key) != args["task"]:
                    raise ValueError("transcript does not match the confirmed instruction")
                confirmation_id = args["confirmation_id"]
                if not isinstance(confirmation_id, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", confirmation_id):
                    raise ValueError("invalid operator confirmation")
        elif args:
            raise ValueError("this skill takes no arguments")
        with self._lifecycle:
            confirmation = args.get("confirmation_id")
            if confirmation and confirmation in self._voice_confirmations:
                raise ValueError("this voice confirmation was already used")
            expected_token = self.dispatch.token()
            if self.execution.status()["running"]:
                raise RuntimeError("another execution is still running")
            if self._runner is None or self._policy_id != name:
                self.load_policy(name)
            runner = self._runner
            runner.reset()

            execution_config = artifact.get("execution", {})
            rate = float(execution_config.get("control_rate_hz", self.settings["control_rate_hz"]))
            duration = min(float(execution_config.get("duration_s", self.settings["max_runtime_s"])),
                           float(self.settings["max_runtime_s"]))

            def operation(token, stop):
                started = time.monotonic()
                try:
                    while not stop.is_set():
                        tick = time.monotonic()
                        if tick - started >= duration:
                            return {"reason": "time_limit", "task_success": None}
                        raw, _stamps = self._capture()
                        action = runner.action(raw, task=args["task"]) if instructions else runner.action(raw)
                        if instructions:
                            validate_action(action)
                        def check_before_send():
                            if stop.is_set() or time.monotonic() - started >= duration:
                                raise TimeoutError("execution ended before the target could be sent")
                            now = time.perf_counter()
                            if any(now - stamp > float(self.settings["max_action_age_s"]) for stamp in _stamps.values()):
                                raise TimeoutError("inference outlived its camera frame freshness limit")
                        with self._io:
                            if time.monotonic() - started >= duration:
                                return {"reason": "time_limit", "task_success": None}
                            self._write(token, action, check_before_send)
                        stop.wait(max(0, 1 / rate - (time.monotonic() - tick)))
                    return {"reason": "stopped", "task_success": None}
                finally:
                    runner.reset()

            with _control_guard():
                state = self.execution.start(name, operation, expected_token=expected_token)
                if confirmation:
                    self._voice_confirmations.add(confirmation)
            if instructions:
                state = {**state, "task": args["task"], "policy_id": name,
                         "checkpoint_sha256": artifact["sha256"]["model.safetensors"],
                         "control_source": "confirmed_voice" if confirmation else "text",
                         "spoken_text": args.get("spoken_text"), "confirmation_id": confirmation}
            return {"ok": True, "message": "Skill running; observe and supervise until completion or cancellation.",
                    "data": state}

    def _hold_measured(self):
        if self._robot is not None:
            with self._io:
                positions = self._positions()
                if any(not math.isfinite(v) for v in positions.values()):
                    raise ValueError("invalid measured position; hold cannot be acknowledged")
                self._send_recorded(positions, kind="hold")
                self._hold_writes += 1

    def cancel_current(self, reason):
        # The node revokes its grant before entering this hook. Invalidate every
        # observation from that ownership interval, including captures in flight.
        with self._frames:
            self._observation_generation += 1
            self._observations.clear()
            self._decision_positions.clear()
        state = self.execution.cancel(reason=reason)
        return {"ok": True, "message": "Dispatch stopped; device session retained", "data": state}

    def hold(self, reason="operator"):
        self.dispatch.revoke(hold=True)
        self.cancel_current(reason)
        return {"ok": True, "held": True, "message": "Emergency stop latched; not a power cut"}

    def release(self):
        self.dispatch.release()
        return {"ok": True, "held": False, "message": "Hold released; enable control before a new task"}

    def external_supervision_config(self):
        """Software contract, not a certificate of real-device acceptance.

        Camera capture freshness stays max_frame_age_s; model decision latency
        uses the existing decision_max_age_s limit, capped by the watchdog.
        """
        age = self.settings.get("decision_max_age_s")
        if type(age) not in (int, float) or not math.isfinite(age) or age <= 0:
            raise ValueError("External supervision requires a finite positive decision_max_age_s")
        timeout = self.execution.supervision_timeout_s
        return {"validated": True, "validation_scope": "adapter_software",
                "hardware_acceptance": "unverified", "timeout_s": timeout,
                "max_observation_age_s": min(float(age), timeout),
                "poll_s": self.execution.poll_s, "source": "registered_runtime_binding",
                "acknowledgement": "fresh_monotonic_sensor_receipt",
                "stop_behavior": "revoke_dispatch_and_request_measured_hold"}

    def supervise(self, frame_seq):
        age = self.external_supervision_config()["max_observation_age_s"]
        with self._frames:
            if type(frame_seq) is not int or frame_seq <= self._last_acknowledged_sequence:
                return {"ok": False, "message": "supervision requires a new observation receipt"}
            receipt = next((stamp for seq, stamp in self._observations if seq == frame_seq), None)
            if receipt is None or not 0 <= time.monotonic() - receipt <= age:
                return {"ok": False, "message": "supervision requires a recent observation receipt"}
            self._last_acknowledged_sequence = frame_seq
        # Release _frames before acquiring execution._lock to preserve acyclic runtime lock ordering.
        self.execution.supervise()
        return {"ok": True, "frame_seq": frame_seq, "meaning": "client_confirmed_processing"}

    def execution_status(self):
        return self.execution.status()

    def status(self):
        return {"prepared": self._robot is not None, "held": self.held,
                "hold_writes": self._hold_writes, "loaded_policy": self._policy_id, "policies": self.policies(), "execution": self.execution.status(),
                "last_action": self._last_action, "instance_id": self._instance,
                "preparation": getattr(self, "_preparation", {}), "prepare_fault": getattr(self, "_prepare_fault", None)}

    def config_options(self):
        return []

    def set_option(self, key, value):
        return {"ok": False, "message": "runtime settings belong to the registered binding"}

    def close(self):
        with self._lifecycle:
            self.dispatch.enable(False)
            self.cancel_current("session_closed")
            self._device.close()
            if self._runner is not None and not self.execution.status()["running"]:
                if hasattr(self._runner, "close"):
                    self._runner.close()
                self._runner = None
                self._policy_id = ""

    def torque_off(self):
        with self._lifecycle:
            self.dispatch.enable(False)
            self.cancel_current("operator_torque_off")
            self._device.close(torque_off=True)
        return {"ok": True, "prepared": False, "message": "Device disconnected with torque disabled"}

    def dry_run(self):
        with self._lifecycle:
            if self.execution.status()["running"] or self.dispatch.enabled:
                raise RuntimeError("disarm and stop execution before a no-motion check")
            if self._runner is None:
                raise ValueError("load a policy first")
            raw, stamps = self._capture()
            self._runner.reset()
            try:
                instructions = self._artifacts.get(self._policy_id, {}).get("task_instructions")
                sample = {"task": instructions[0]} if instructions else {}
                action = self._runner.action(raw, **sample)
                validate_action(action)
                return {"ok": True, "action": action, "device_write": False,
                        "camera_age_s": {k: time.perf_counter() - v for k, v in stamps.items()}}
            finally:
                self._runner.reset()

    def _send_recorded(self, action, kind="motion", check_before_send=None):
        receipt = {"requested": dict(action), "sent": None, "measured": None, "kind": kind,
                   "time": time.time(), "instance_id": self._instance}
        # Persist intent before device I/O; a process crash cannot look like no command.
        self._action_log.parent.mkdir(parents=True, exist_ok=True)
        def record(value):
            with self._action_log.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(value, allow_nan=False) + "\n")
        record({**receipt, "phase": "requested"})
        try:
            if check_before_send is not None:
                check_before_send()
            receipt["sent"] = self._robot.send_action(action)
            receipt["adjusted"] = receipt["sent"] != action
            receipt["measured"] = self._positions()
            return receipt
        except Exception as error:
            receipt["error"] = f"{type(error).__name__}: {error}"
            raise
        finally:
            self._last_action = receipt
            record({**receipt, "phase": "result"})

    def _write(self, token, action, check_before_send=None):
        def write():
            self._device.validate_targets(action)
            return self._send_recorded(action, check_before_send=check_before_send)
        return self.dispatch.write(token, write)

    def _primitive_actions(self):
        from .action_catalog import primitive_actions
        return primitive_actions(self.settings)

    def _primitive(self, name, args, guard):
        if name == "read_state":
            state, _ = self.observe()
            return {"ok": True, "message": "Current observation", "data": state}
        import jsonschema
        schema = next(a["parameters"] for a in self._primitive_actions() if a["name"] == name)
        jsonschema.validate(args, schema)
        duration = args["duration_s"]
        if not math.isfinite(duration):
            raise ValueError("duration must be finite")
        with self._lifecycle:
            if self.execution.status()["running"]:
                raise RuntimeError("stop the current execution before changing controllers")
            with self._frames:
                receipt = next((stamp for seq, stamp in self._observations if seq == args["frame_seq"]), None)
                observed = self._decision_positions.get(args["frame_seq"])
            if (args["instance_id"] != self._instance or receipt is None
                    or observed is None
                    or time.monotonic() - receipt > self.settings["decision_max_age_s"]):
                raise ValueError("decision observation expired; observe and decide again")
            token = self.dispatch.token()
            start = self._positions()
            if any(abs(start[k] - observed[k]) > self.settings["decision_max_drift"] for k in CHANNELS):
                raise ValueError("device moved since the decision; observe and decide again")
            goal = dict(start)
            if name == "set_gripper":
                goal["gripper.pos"] = args["percent"]
            else:
                for joint, value in args["targets"].items():
                    key = f"{joint}.pos"
                    goal[key] = start[key] + value if name == "nudge_joints" else value
                    if abs(goal[key] - start[key]) > self.settings["max_step_deg"]:
                        raise ValueError("joint motion exceeds the standard single-command limit")
            self._device.validate_targets(goal)
            def operation(owned, stop):
                begun = time.monotonic()
                while not stop.is_set():
                    self._capture()  # camera loss also stops direct control
                    fraction = min(1.0, (time.monotonic() - begun) / duration)
                    action = {k: start[k] + (goal[k] - start[k]) * fraction for k in CHANNELS}
                    with self._io:
                        result = self._write(owned, action)
                    if fraction >= 1:
                        return {"reason": "trajectory_ended", "task_success": None, **result,
                                "target_reached": all(abs(result["measured"][k] - goal[k]) <= self.settings["settle_tol"] for k in CHANNELS)}
                    stop.wait(1 / self.settings["control_rate_hz"])
                return {"reason": "stopped", "task_success": None}
            with guard():
                state = self.execution.start(name, operation, expected_token=token)
            return {"ok": True, "message": "Motion started; observe its result", "data": state}
