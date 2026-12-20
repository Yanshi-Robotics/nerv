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
import numpy as np

from nerv_runtime_sdk.policies import backend
from .device import DeviceSession
from .geometry import (
    SO101Kinematics,
    canonical_camera,
    check_no_world_leakage,
    discover_calibration,
    fetch_depth_http,
    is_real_number,
    parse_target_rotation,
    pinhole_deproject_pixel,
    sdk_fk_reachability_mask,
    solve_delta_ik,
    solve_ik,
)
from .standard import CAMERAS, CHANNELS, JOINTS, validate_manifest, validate_action
from pathlib import Path

from nerv_runtime_sdk.contracts import PolicyArtifact
from nerv_runtime_sdk.control import DispatchAuthority, ManagedExecutions


class _StaleChunkError(Exception):
    """Internal signal that an action chunk expired past max_action_age_s before dispatch."""


class LeRobotRuntime:
    guarded_dispatch = True
    safe_sensor_jpeg = True
    def __init__(self, profile, binding):
        self.profile, self.binding = profile, binding
        self.name, self.family, self.version = profile.id, profile.family, "1.2.3"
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
        self._log_lock = threading.Lock()
        self._log_buffer: list[str] = []
        self._log_last_flush = time.monotonic()
        self._log_batch_size = 30
        self._log_flush_interval_s = 0.5
        self._infer_thread: threading.Thread | None = None
        self._active_infer_wake: tuple[threading.Event, threading.Condition] | None = None
        self._kin = SO101Kinematics()
        self._http = None
        self._depth_fetcher = None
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
        captured_monotonic = time.monotonic() - max((time.perf_counter() - stamp for stamp in stamps.values()), default=0.0)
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
        if getattr(self, "_log_buffer", None):
            self._flush_action_log()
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
            self._await_previous_inference()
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
        if name in ("read_state", "move_joints", "nudge_joints", "set_gripper", "move_pose", "move_delta"):
            return self._primitive(name, args, _control_guard)
        if name == "deproject_pixel":
            unknown = set(args) - {"camera", "u", "v", "radius_px"}
            if unknown:
                raise ValueError(f"unexpected deproject_pixel arguments: {sorted(unknown)}")
            if "camera" not in args or "u" not in args or "v" not in args:
                raise ValueError("deproject_pixel requires camera, u, and v")
            res = self.deproject_pixel(
                camera=args["camera"],
                u=args["u"],
                v=args["v"],
                radius_px=args.get("radius_px", 0),
            )
            return {
                "ok": bool(res.get("ok", False)),
                "message": f"deproject {res.get('camera')} ({res.get('u')}, {res.get('v')}) valid={res.get('valid')}",
                "data": res,
            }
        if name == "fk_reachability_mask":
            unknown = set(args) - {"camera", "grid_rows", "grid_cols"}
            if unknown:
                raise ValueError(f"unexpected fk_reachability_mask arguments: {sorted(unknown)}")
            res = self.fk_reachability_mask(
                camera=args.get("camera", "camera:top"),
                grid_rows=args.get("grid_rows", 16),
                grid_cols=args.get("grid_cols", 16),
            )
            return {
                "ok": bool(res.get("ok", False)),
                "message": f"reachability mask {res.get('camera')} cells={len(res.get('reachable_cells') or [])}",
                "data": res,
            }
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
            self._await_previous_inference()
            if self._runner is None or self._policy_id != name:
                self.load_policy(name)
            runner = self._runner
            runner.reset()

            execution_config = artifact.get("execution", {})
            rate = float(execution_config.get("control_rate_hz", self.settings["control_rate_hz"]))
            duration = min(float(execution_config.get("duration_s", self.settings["max_runtime_s"])),
                           float(self.settings["max_runtime_s"]))
            max_age = float(self.settings["max_action_age_s"])
            task = args.get("task")

            def operation(token, stop):
                dt = 1.0 / rate
                infer_stop = threading.Event()
                chunk_cond = threading.Condition()
                chunk_queue: deque[tuple[list[dict], dict[str, float], float, float]] = deque(maxlen=2)
                infer_error: list[Exception | None] = [None]

                def _is_stale(stamps, captured_perf):
                    now = time.perf_counter()
                    if stamps:
                        return any(now - float(stamp) > max_age for stamp in stamps.values())
                    return (now - captured_perf) > max_age

                def infer_loop():
                    try:
                        while not stop.is_set() and not infer_stop.is_set():
                            iter_start = time.monotonic()
                            raw, stamps = self._capture()
                            captured_perf = time.perf_counter()
                            chunk = self._infer_chunk(runner, raw, task=task, instructions=instructions)
                            if stop.is_set() or infer_stop.is_set():
                                break
                            if not _is_stale(stamps, captured_perf):
                                with chunk_cond:
                                    chunk_queue.append((chunk, dict(stamps), captured_perf, time.monotonic()))
                                    chunk_cond.notify_all()
                            remaining = dt - (time.monotonic() - iter_start)
                            if remaining > 0:
                                infer_stop.wait(remaining)
                    except Exception as exc:
                        if not stop.is_set() and not infer_stop.is_set():
                            with chunk_cond:
                                infer_error[0] = exc
                                chunk_cond.notify_all()
                    finally:
                        try:
                            runner.reset()
                        except Exception as exc:
                            if not stop.is_set() and not infer_stop.is_set():
                                with chunk_cond:
                                    if infer_error[0] is None:
                                        infer_error[0] = exc
                                    chunk_cond.notify_all()

                infer_thread = threading.Thread(
                    target=infer_loop,
                    name=f"lerobot-infer-{self._instance[:8]}",
                    daemon=True,
                )
                self._active_infer_wake = (infer_stop, chunk_cond)
                self._infer_thread = infer_thread
                infer_thread.start()

                started = time.monotonic()
                next_tick = started
                active_chunk: tuple[list[dict], dict[str, float], float] | None = None
                chunk_idx = 0
                try:
                    while not stop.is_set():
                        if time.monotonic() - started >= duration:
                            return {"reason": "time_limit", "task_success": None}
                        with chunk_cond:
                            while not stop.is_set():
                                if chunk_queue:
                                    latest = chunk_queue[-1]
                                    chunk_queue.clear()
                                    active_chunk = (latest[0], latest[1], latest[2])
                                    chunk_idx = 0
                                if infer_error[0] is not None:
                                    raise infer_error[0]
                                if active_chunk is not None and chunk_idx < len(active_chunk[0]):
                                    break
                                remaining_dur = duration - (time.monotonic() - started)
                                if remaining_dur <= 0:
                                    return {"reason": "time_limit", "task_success": None}
                                chunk_cond.wait(timeout=min(0.01, remaining_dur))
                                next_tick = time.monotonic()
                        if stop.is_set():
                            return {"reason": "stopped", "task_success": None}
                        if time.monotonic() - started >= duration:
                            return {"reason": "time_limit", "task_success": None}
                        assert active_chunk is not None
                        chunk_list, stamps, captured_perf = active_chunk
                        if _is_stale(stamps, captured_perf):
                            active_chunk = None
                            chunk_idx = 0
                            with chunk_cond:
                                if not chunk_queue and not stop.is_set():
                                    remaining_dur = duration - (time.monotonic() - started)
                                    if remaining_dur > 0:
                                        chunk_cond.wait(timeout=min(dt, remaining_dur))
                            next_tick = time.monotonic()
                            continue
                        action = chunk_list[chunk_idx]
                        chunk_idx += 1
                        if chunk_idx >= len(chunk_list):
                            active_chunk = None
                            chunk_idx = 0

                        def check_before_send():
                            if stop.is_set() or time.monotonic() - started >= duration:
                                raise TimeoutError("execution ended before the target could be sent")
                            if _is_stale(stamps, captured_perf):
                                raise _StaleChunkError("inference outlived its camera frame freshness limit")

                        try:
                            with self._io:
                                if stop.is_set():
                                    return {"reason": "stopped", "task_success": None}
                                if time.monotonic() - started >= duration:
                                    return {"reason": "time_limit", "task_success": None}
                                if _is_stale(stamps, captured_perf):
                                    active_chunk = None
                                    chunk_idx = 0
                                    next_tick = time.monotonic()
                                    continue
                                self._write(token, action, check_before_send)
                        except _StaleChunkError:
                            active_chunk = None
                            chunk_idx = 0
                            next_tick = time.monotonic()
                            continue

                        next_tick += dt
                        sleep_s = next_tick - time.monotonic()
                        if sleep_s > 0:
                            stop.wait(min(sleep_s, max(0.0, duration - (time.monotonic() - started))))
                        elif sleep_s < -dt:
                            next_tick = time.monotonic()
                    return {"reason": "stopped", "task_success": None}
                finally:
                    infer_stop.set()
                    with chunk_cond:
                        chunk_cond.notify_all()
                    if self._active_infer_wake == (infer_stop, chunk_cond):
                        self._active_infer_wake = None
                    if not stop.is_set():
                        infer_thread.join(timeout=min(0.05, float(self.settings["cancel_timeout_s"])))
                        if not infer_thread.is_alive() and self._infer_thread is infer_thread:
                            self._infer_thread = None
                    self._flush_action_log()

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

    def _wake_active_inference(self):
        wake = getattr(self, "_active_infer_wake", None)
        if wake is not None:
            infer_stop, chunk_cond = wake
            infer_stop.set()
            with chunk_cond:
                chunk_cond.notify_all()

    def _await_previous_inference(self):
        infer_thread = getattr(self, "_infer_thread", None)
        if infer_thread is not None and infer_thread.is_alive():
            infer_thread.join(timeout=min(0.5, float(self.settings["cancel_timeout_s"])))
            if infer_thread.is_alive():
                raise RuntimeError("previous inference is still unwinding")
        self._infer_thread = None

    def _infer_chunk(self, runner, raw: dict, *, task: str | None, instructions) -> list[dict]:
        kwargs = {"task": task} if instructions else {}
        if hasattr(runner, "predict_chunk"):
            result = runner.predict_chunk(raw, **kwargs)
        elif hasattr(runner, "action_chunk"):
            result = runner.action_chunk(raw, **kwargs)
        else:
            result = runner.action(raw, **kwargs)
        if isinstance(result, dict):
            chunk = [result]
        elif isinstance(result, (list, tuple)) and result and all(isinstance(item, dict) for item in result):
            chunk = list(result)
        else:
            raise ValueError("policy returned an invalid action chunk")
        if instructions:
            for step in chunk:
                validate_action(step)
        return chunk

    def _hold_measured(self):
        self._wake_active_inference()
        if self._robot is not None:
            with self._io:
                positions = self._positions()
                if any(not math.isfinite(v) for v in positions.values()):
                    raise ValueError("invalid measured position; hold cannot be acknowledged")
                self._send_recorded(positions, kind="hold")
                self._hold_writes += 1

    def cancel_current(self, reason):
        self._wake_active_inference()
        # The node revokes its grant before entering this hook. Invalidate every
        # observation from that ownership interval, including captures in flight.
        with self._frames:
            self._observation_generation += 1
            self._observations.clear()
            self._decision_positions.clear()
        state = self.execution.cancel(reason=reason)
        self._flush_action_log()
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
            try:
                self.dispatch.enable(False)
                self.cancel_current("session_closed")
                infer_thread = getattr(self, "_infer_thread", None)
                if infer_thread is not None and infer_thread.is_alive():
                    infer_thread.join(timeout=float(self.settings["cancel_timeout_s"]))
                if infer_thread is not None and not infer_thread.is_alive():
                    self._infer_thread = None
                self._device.close()
                if (
                    self._runner is not None
                    and not self.execution.status()["running"]
                    and (self._infer_thread is None or not self._infer_thread.is_alive())
                ):
                    if hasattr(self._runner, "close"):
                        self._runner.close()
                    self._runner = None
                    self._policy_id = ""
            finally:
                self._flush_action_log()

    def torque_off(self):
        with self._lifecycle:
            try:
                self.dispatch.enable(False)
                self.cancel_current("operator_torque_off")
                infer_thread = getattr(self, "_infer_thread", None)
                if infer_thread is not None and infer_thread.is_alive():
                    infer_thread.join(timeout=float(self.settings["cancel_timeout_s"]))
                if infer_thread is not None and not infer_thread.is_alive():
                    self._infer_thread = None
                self._device.close(torque_off=True)
            finally:
                self._flush_action_log()
        return {"ok": True, "prepared": False, "message": "Device disconnected with torque disabled"}

    def dry_run(self):
        with self._lifecycle:
            if self.execution.status()["running"] or self.dispatch.enabled:
                raise RuntimeError("disarm and stop execution before a no-motion check")
            self._await_previous_inference()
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

    def _flush_action_log(self):
        log_lock = getattr(self, "_log_lock", None)
        if log_lock is None:
            return
        with log_lock:
            if not self._log_buffer:
                self._log_last_flush = time.monotonic()
                return
            batch = self._log_buffer
            self._log_buffer = []
            self._action_log.parent.mkdir(parents=True, exist_ok=True)
            with self._action_log.open("a", encoding="utf-8") as stream:
                stream.write("".join(batch))
            self._log_last_flush = time.monotonic()

    def _append_action_log(self, value, *, flush: bool = False):
        line = json.dumps(value, allow_nan=False) + "\n"
        log_lock = getattr(self, "_log_lock", None)
        if log_lock is None:
            self._action_log.parent.mkdir(parents=True, exist_ok=True)
            with self._action_log.open("a", encoding="utf-8") as stream:
                stream.write(line)
            return
        with log_lock:
            self._log_buffer.append(line)
            should_flush = flush or (
                len(self._log_buffer) >= self._log_batch_size
                or (time.monotonic() - self._log_last_flush) >= self._log_flush_interval_s
            )
            if should_flush and self._log_buffer:
                batch = self._log_buffer
                self._log_buffer = []
                self._action_log.parent.mkdir(parents=True, exist_ok=True)
                with self._action_log.open("a", encoding="utf-8") as stream:
                    stream.write("".join(batch))
                self._log_last_flush = time.monotonic()

    def _send_recorded(self, action, kind="motion", check_before_send=None):
        receipt = {"requested": dict(action), "sent": None, "measured": None, "kind": kind,
                   "time": time.time(), "instance_id": self._instance}
        # Persist intent in the log buffer; hold, error, batch/interval thresholds, and lifecycle exits flush to disk.
        self._append_action_log({**receipt, "phase": "requested"}, flush=False)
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
            self._append_action_log(
                {**receipt, "phase": "result"},
                flush=(kind == "hold" or "error" in receipt),
            )

    def _write(self, token, action, check_before_send=None):
        def write():
            self._device.validate_targets(action)
            return self._send_recorded(action, check_before_send=check_before_send)
        return self.dispatch.write(token, write)

    def _primitive_actions(self):
        from .action_catalog import primitive_actions
        return primitive_actions(self.settings)

    def _available_cameras(self) -> tuple[str, ...]:
        robot = self._robot
        cams = getattr(robot, "cameras", None) if robot is not None else None
        if isinstance(cams, dict) and cams:
            return tuple(cams.keys())
        return CAMERAS

    def _read_arm_joints_rad(self) -> np.ndarray:
        pos = self._positions()
        missing = [f"{jn}.pos" for jn in JOINTS if f"{jn}.pos" not in pos or not is_real_number(pos[f"{jn}.pos"])]
        if missing:
            raise RuntimeError(f"arm joint positions unavailable: {missing}")
        return self._kin.q_dict_to_array({jn: float(pos[f"{jn}.pos"]) for jn in JOINTS}, unit="deg")

    def _world_base_url(self) -> str:
        return str(
            self.settings.get("world_url")
            or (self.profile.configuration.get("world_url") if isinstance(self.profile.configuration, dict) else "")
            or os.environ.get("NERV_WORLD_HTTP_URL", "")
        ).strip().rstrip("/")

    def _fetch_depth(self, cam_name: str) -> tuple[np.ndarray, dict]:
        bare = cam_name.removeprefix("camera:")
        robot = self._robot
        cams = getattr(robot, "cameras", None) if robot is not None else None
        cam_obj = cams.get(bare) if isinstance(cams, dict) else None
        if cam_obj is not None and getattr(cam_obj, "latest_depth", None) is not None:
            lock = getattr(cam_obj, "frame_lock", None) or nullcontext()
            with lock:
                depth = cam_obj.latest_depth
                stamp = getattr(cam_obj, "latest_depth_timestamp", None)
            if depth is None:
                raise TimeoutError("camera depth frame unavailable")
            if stamp is not None and time.perf_counter() - float(stamp) > float(self.settings["max_frame_age_s"]):
                raise TimeoutError("camera depth frame unavailable or stale")
            depth_arr = np.asarray(depth, dtype=np.float32)
            if depth_arr.ndim != 2 or depth_arr.shape[0] <= 0 or depth_arr.shape[1] <= 0:
                raise ValueError("camera depth frame must be a non-empty 2D array")
            meta = {
                "width": int(depth_arr.shape[1]),
                "height": int(depth_arr.shape[0]),
                "fovy_deg": getattr(cam_obj, "fovy_deg", None),
                "encoding": "32FC1",
            }
            return depth_arr, meta
        if getattr(self, "_depth_fetcher", None) is not None:
            return self._depth_fetcher(cam_name)
        base_url = self._world_base_url()
        if not base_url:
            raise RuntimeError(f"no depth source configured for {cam_name!r}")
        return fetch_depth_http(base_url, cam_name, http_client=getattr(self, "_http", None))

    def _camera_transform_and_optics(
        self, cam_name: str, *, require_joints_for_wrist: bool = True
    ) -> tuple[np.ndarray, dict]:
        bare = cam_name.removeprefix("camera:")
        cal = discover_calibration(self.settings)
        if cal is not None:
            cams = cal["cameras"]
            key = cam_name if cam_name in cams else (bare if bare in cams else f"camera:{bare}")
            if key in cams:
                entry = cams[key]
                if entry["mount"] == "fixed":
                    t_bc = np.asarray(entry["transform_base_from_camera"], dtype=np.float64)
                else:
                    q_rad = self._read_arm_joints_rad() if require_joints_for_wrist else self._try_arm_joints_rad()
                    t_ee_cam = np.asarray(entry["transform_ee_from_camera"], dtype=np.float64)
                    t_bc = self._kin.fk(q_rad, frame="base") @ t_ee_cam
                optics = {
                    k: v
                    for k, v in entry.items()
                    if k not in ("transform_base_from_camera", "transform_ee_from_camera")
                }
                return t_bc, optics
            if bare != "wrist":
                raise KeyError(f"camera calibration missing for {cam_name!r}")
        if bare == "wrist":
            q_rad = self._read_arm_joints_rad() if require_joints_for_wrist else self._try_arm_joints_rad()
            t_bc = self._kin.wrist_camera_pose(q_rad, frame="base")
            return t_bc, {
                "convention": "opengl",
                "fovy_deg": float(self._kin.WRIST_CAMERA_FOVY_DEG),
                "width": 640,
                "height": 480,
            }
        raise KeyError(f"camera calibration missing for {cam_name!r}")

    def _try_arm_joints_rad(self) -> np.ndarray:
        try:
            return self._read_arm_joints_rad()
        except Exception:
            return np.zeros(len(JOINTS), dtype=np.float64)

    def deproject_pixel(self, camera: str, u, v, *, radius_px: int = 0) -> dict:
        try:
            cam_name = canonical_camera(camera, self._available_cameras())
        except (KeyError, ValueError) as exc:
            return {
                "ok": False,
                "camera": str(camera),
                "u": 0.0,
                "v": 0.0,
                "x_base": 0.0,
                "y_base": 0.0,
                "z_base": 0.0,
                "depth_m": 0.0,
                "valid": False,
                "frame": "base",
                "reason": str(exc),
            }

        if not is_real_number(u) or not is_real_number(v):
            return {
                "ok": False,
                "camera": cam_name,
                "u": 0.0,
                "v": 0.0,
                "x_base": 0.0,
                "y_base": 0.0,
                "z_base": 0.0,
                "depth_m": 0.0,
                "valid": False,
                "frame": "base",
                "reason": "u and v must be finite real numbers",
            }
        u_f = float(u)
        v_f = float(v)

        if (
            isinstance(radius_px, (bool, np.bool_))
            or not isinstance(radius_px, (int, np.integer))
            or int(radius_px) < 0
            or int(radius_px) > 16
        ):
            return {
                "ok": False,
                "camera": cam_name,
                "u": u_f if math.isfinite(u_f) else 0.0,
                "v": v_f if math.isfinite(v_f) else 0.0,
                "x_base": 0.0,
                "y_base": 0.0,
                "z_base": 0.0,
                "depth_m": 0.0,
                "valid": False,
                "frame": "base",
                "reason": "radius_px must be an integer in [0, 16]",
            }
        r_px = int(radius_px)

        try:
            depth_arr, meta = self._fetch_depth(cam_name)
            t_bc, optics = self._camera_transform_and_optics(cam_name, require_joints_for_wrist=True)
        except Exception as exc:
            return {
                "ok": False,
                "camera": cam_name,
                "u": u_f if math.isfinite(u_f) else 0.0,
                "v": v_f if math.isfinite(v_f) else 0.0,
                "x_base": 0.0,
                "y_base": 0.0,
                "z_base": 0.0,
                "depth_m": 0.0,
                "valid": False,
                "frame": "base",
                "reason": str(exc),
            }

        h, w = int(depth_arr.shape[0]), int(depth_arr.shape[1])
        cal_w = optics.get("width")
        cal_h = optics.get("height")
        if cal_w is not None and cal_h is not None and (int(cal_w), int(cal_h)) != (w, h):
            return {
                "ok": False,
                "camera": cam_name,
                "u": u_f,
                "v": v_f,
                "x_base": 0.0,
                "y_base": 0.0,
                "z_base": 0.0,
                "depth_m": 0.0,
                "valid": False,
                "frame": "base",
                "reason": "depth_resolution_mismatch",
            }
        fovy_deg = optics.get("fovy_deg") if optics.get("fovy_deg") is not None else meta.get("fovy_deg")
        if math.isfinite(u_f) and math.isfinite(v_f) and 0.0 <= u_f < float(w) and 0.0 <= v_f < float(h):
            ui = min(w - 1, max(0, int(round(u_f))))
            vi = min(h - 1, max(0, int(round(v_f))))
            if r_px == 0:
                depth_m = float(depth_arr[vi, ui])
            else:
                patch = depth_arr[max(0, vi - r_px) : min(h, vi + r_px + 1), max(0, ui - r_px) : min(w, ui + r_px + 1)]
                valid_vals = patch[np.isfinite(patch) & (patch > 0.0)]
                depth_m = float(np.median(valid_vals)) if valid_vals.size > 0 else 0.0
        else:
            depth_m = 0.0

        res = pinhole_deproject_pixel(
            u_f,
            v_f,
            depth_m,
            width=w,
            height=h,
            fovy_deg=fovy_deg,
            fx=optics.get("fx"),
            fy=optics.get("fy"),
            cx=optics.get("cx"),
            cy=optics.get("cy"),
            T_base_from_camera=t_bc,
            convention=optics.get("convention", "opengl"),
            camera=cam_name,
        )
        check_no_world_leakage(res, "deproject_pixel")
        return res

    def fk_reachability_mask(self, camera: str = "camera:top", grid_rows: int = 16, grid_cols: int = 16) -> dict:
        for label, raw_val in (("grid_rows", grid_rows), ("grid_cols", grid_cols)):
            if isinstance(raw_val, (bool, np.bool_)) or not isinstance(raw_val, (int, np.integer)):
                return {
                    "ok": False,
                    "camera": str(camera),
                    "frame": "base",
                    "reason": f"{label} must be an integer in [1, 64]",
                }
            iv = int(raw_val)
            if iv < 1 or iv > 64:
                return {
                    "ok": False,
                    "camera": str(camera),
                    "frame": "base",
                    "reason": f"{label} must be in [1, 64], got {iv}",
                }
        try:
            cam_name = canonical_camera(camera, self._available_cameras())
            t_bc, optics = self._camera_transform_and_optics(cam_name, require_joints_for_wrist=False)
        except Exception as exc:
            return {"ok": False, "camera": str(camera), "frame": "base", "reason": str(exc)}

        w = int(optics.get("width") or 0)
        h = int(optics.get("height") or 0)
        fovy_deg = optics.get("fovy_deg")
        if (w <= 0 or h <= 0 or (fovy_deg is None and optics.get("fx") is None)) and (
            getattr(self, "_depth_fetcher", None) is not None or self._world_base_url()
        ):
            try:
                _, meta = self._fetch_depth(cam_name)
                if w <= 0 or h <= 0:
                    w, h = int(meta["width"]), int(meta["height"])
                if fovy_deg is None:
                    fovy_deg = meta.get("fovy_deg")
            except Exception:
                pass
        if w <= 0 or h <= 0:
            w, h = 640, 480

        res = sdk_fk_reachability_mask(
            self._kin,
            t_bc,
            width=w,
            height=h,
            fovy_deg=fovy_deg,
            fx=optics.get("fx"),
            fy=optics.get("fy"),
            cx=optics.get("cx"),
            cy=optics.get("cy"),
            convention=optics.get("convention", "opengl"),
            camera=cam_name,
            grid_rows=int(grid_rows),
            grid_cols=int(grid_cols),
        )
        check_no_world_leakage(res, "fk_reachability_mask")
        return res

    def _primitive(self, name, args, guard):
        if name == "read_state":
            state, _ = self.observe()
            return {"ok": True, "message": "Current observation", "data": state}
        import jsonschema
        schema = next(a["parameters"] for a in self._primitive_actions() if a["name"] == name)
        jsonschema.validate(args, schema)
        duration = args["duration_s"]
        if not is_real_number(duration):
            raise ValueError("duration must be finite")
        duration = float(duration)
        target_rot = None
        if name in ("move_pose", "move_delta"):
            frame = args.get("frame", "base")
            if frame != "base":
                raise ValueError(f"unsupported frame {frame!r}; only 'base' is supported")
            target_rot = parse_target_rotation(args)
            coord_keys = ("dx_m", "dy_m", "dz_m") if name == "move_delta" else ("x_m", "y_m", "z_m")
            if any(not is_real_number(args[k]) for k in coord_keys):
                raise ValueError(f"{name} coordinates must be finite numbers")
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
            ik = None
            if name == "set_gripper":
                goal["gripper.pos"] = args["percent"]
            elif name in ("move_pose", "move_delta"):
                missing = [f"{jn}.pos" for jn in JOINTS if f"{jn}.pos" not in start or not is_real_number(start[f"{jn}.pos"])]
                if missing:
                    raise ValueError(f"arm joint positions unavailable: {missing}")
                q_cur_rad = self._kin.q_dict_to_array({jn: float(start[f"{jn}.pos"]) for jn in JOINTS}, unit="deg")
                if name == "move_delta":
                    ik = solve_delta_ik(
                        self._kin,
                        [float(args["dx_m"]), float(args["dy_m"]), float(args["dz_m"])],
                        q_cur_rad,
                        target_rot=target_rot,
                        frame="base",
                    )
                else:
                    ik = solve_ik(
                        self._kin,
                        [float(args["x_m"]), float(args["y_m"]), float(args["z_m"])],
                        q_init_rad=q_cur_rad,
                        target_rot=target_rot,
                        frame="base",
                    )
                if not ik.get("ok"):
                    return {
                        "ok": False,
                        "message": f"{name} rejected by IK: {ik.get('reason')}",
                        "data": {
                            "ok": False,
                            "reason": str(ik.get("reason", "ik_failed")),
                            "error_m": float(ik.get("error_m", float("inf"))),
                            "sigma_min": float(ik.get("sigma_min", 0.0)),
                            "frame": "base",
                        },
                    }
                for jn in JOINTS:
                    key = f"{jn}.pos"
                    goal[key] = float(ik["joints_deg"][jn])
                    if abs(goal[key] - start[key]) > self.settings["max_step_deg"]:
                        raise ValueError("joint motion exceeds the standard single-command limit")
            else:
                for joint, value in args["targets"].items():
                    key = f"{joint}.pos"
                    goal[key] = start[key] + value if name == "nudge_joints" else value
                    if abs(goal[key] - start[key]) > self.settings["max_step_deg"]:
                        raise ValueError("joint motion exceeds the standard single-command limit")
            self._device.validate_targets(goal)
            def operation(owned, stop):
                begun = time.monotonic()
                try:
                    while not stop.is_set():
                        self._capture()  # camera loss also stops direct control
                        fraction = min(1.0, (time.monotonic() - begun) / duration)
                        action = {k: start[k] + (goal[k] - start[k]) * fraction for k in CHANNELS}
                        with self._io:
                            result = self._write(owned, action)
                        if fraction >= 1:
                            extra = {}
                            if name in ("move_pose", "move_delta") and ik is not None:
                                measured = result.get("measured") if isinstance(result, dict) else None
                                if measured is None:
                                    measured = self._positions()
                                q_end_rad = self._kin.q_dict_to_array(
                                    {jn: float(measured[f"{jn}.pos"]) for jn in JOINTS},
                                    unit="deg",
                                )
                                ee_pos = self._kin.fk(q_end_rad, frame="base")[:3, 3]
                                extra = {
                                    "ee_pos_m": [round(float(c), 5) for c in ee_pos],
                                    "ik_error_m": round(float(ik["error_m"]), 6),
                                    "sigma_min": round(float(ik["sigma_min"]), 6),
                                    "frame": "base",
                                }
                            return {"reason": "trajectory_ended", "task_success": None, **result,
                                    "target_reached": all(abs(result["measured"][k] - goal[k]) <= self.settings["settle_tol"] for k in CHANNELS),
                                    **extra}
                        stop.wait(1 / self.settings["control_rate_hz"])
                    return {"reason": "stopped", "task_success": None}
                finally:
                    self._flush_action_log()
            with guard():
                state = self.execution.start(name, operation, expected_token=token)
            return {"ok": True, "message": "Motion started; observe its result", "data": state}
