"""The humanoid family: a legged body driven by a released velocity-tracking gait policy.

The family is the robot's cerebellum. It runs the policy loop (System 1) at the contract's rate
over the motor bus — read joints/IMU, assemble the observation exactly as the training side did,
run the ONNX network, write joint targets — and offers three skills to the brain:
  move_forward(meters)   walk straight ahead, closed loop on the odometry, brake before obstacles
  turn_left(degrees)     turn on the spot, closed loop on the yaw
  turn_right(degrees)
A skill ends when the measured quantity reaches the target, when measured progress stalls, when
physical obstacles or missing support enter the braking/turn envelope, when the body falls, on timeout or
on stop. What comes back is MEASURED (displacement, turn), never the command echoed.

Everything about the policy comes from its release directory (body.yaml `skills.*.policy`):
  policy.onnx      the network (CPU inference)
  contract.json    joint order, default pose, observation terms/scales/history, action scale,
                   timing, per-actuator-group kp/kd/effort limits — exported from the training env
  release.yaml     pd_mode, command ranges, the linear-command deadband, turn_vx
⛔ None of that is ever guessed in code: a hand-written joint order fails silently and the robot
   is on the floor in a second (the G1 sim2sim lesson).
Everything measured on the bus is in SIM time (or the robot's clock on hardware), never the wall.

The brain-facing observation carries sensor-grade facts only: clearances, the front cone, whether
the body fell, a heading relative to where it started, the last action's outcome, the head camera.
⛔ No coordinates, no room names — that is the world's /status, for humans.
"""
from __future__ import annotations

import io
import hashlib
import json
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import numpy as np

from ...nerve.body import KIND_SKILL
from ...nerve.world import (PD_EXPLICIT, PD_IMPLICIT, PD_POSITION_ACTUATOR, ActuatorSpec, BusCommand,
                            BusState, MotorBus)
from ..skills import SkillRunner

# ---- knobs: body.yaml `locomotion:` overrides any of these ---------------------------------------------
DEFAULT_LOCOMOTION: dict = {
    "walk_speed": 0.6,             # vx (m/s) for move_forward
    "turn_rate": 0.8,              # wz (rad/s) for turns
    "max_move_m": 3.0,
    "max_turn_deg": 180.0,
    "default_move_m": 1.0,
    "default_turn_deg": 45.0,
    "settle_s": 0.6,               # stand still this long (sim s) after a skill, so the next frame is sharp
    "lidar_range_m": 8.0,          # a ray that hits nothing reports this
    "brake_margin_m": 0.20,        # remaining travel outside the live physical envelope; body.yaml tunes it
    "brake_cone_deg": 40.0,        # width of the cone watched while walking forward
    "brake_rays": 5,               # rays across that cone; the nearest one counts
    "stall_timeout_s": 1.5,        # no progress for this long (sim s) = stuck against something
    "stall_eps_m": 0.02,           # progress smaller than this does not count (m or rad)
    "fall_tilt_rad": 0.8,          # torso tilt beyond this = fallen (matches the training termination)
    "fall_height_m": 0.18,         # base lower than this = lying on the floor
    "time_factor": 2.5,            # skill time budget = ideal duration × this …
    "time_extra_s": 1.5,           # … + this (start-up / wind-down)
    "poll_s": 0.02,                # closed-loop polling period (WALL: it is just a cadence)
    "sim_dead_wall_s": 5.0,        # sim clock frozen for this long (wall) = the world is gone
    "brake_zero_move_m": 0.05,     # braked having moved less than this = "could not start at all"
    "turn_report_move_m": 0.15,    # a turn that drifted more than this says so
    "stuck_min_ratio": 0.35,       # reached less than this fraction of the target = blocked
    "progress_start": 0.1,         # first progress tick, so the operator sees it start
    "hold_settle_s": 1.5,          # emergency revocation wait; active balance continues afterwards
                                   # (measured 2026-09-06: the gait needs ~1.2 s to brake)
    "hold_linear_m_s": 0.05,      # design stop bound; qualification is recorded separately
    "hold_angular_rad_s": 0.1,  # includes whole-body rotation
    "hold_still_rad_s": 0.3,       # every joint must stay below this during the quiet interval
    "hold_still_s": 0.2,          # require a sustained quiet interval, not one gait turning point
                                   # (a standing G1 measures 0.02 rad/s; mid-stride 3–8 rad/s)
    "stream_slew_vx_m_s2": 1.5,    # continuous setpoint slew-rate cap along +X/-X (m/s^2)
    "stream_slew_vy_m_s2": 1.0,    # continuous setpoint slew-rate cap along +Y/-Y (m/s^2)
    "stream_slew_wz_rad_s2": 3.0,  # continuous setpoint angular slew-rate cap (rad/s^2)
    "stream_deadman_ms": 400.0,    # default continuous setpoint deadman timeout (ms)
    "max_stream_duration_s": 10.0, # maximum bounded duration for invoked stream_velocity
}

# the eight bearings the brain gets clearances for (name, degrees CCW from straight ahead)
CLEARANCE_BEARINGS = (("front", 0), ("front_left", 45), ("left", 90), ("back_left", 135),
                      ("back", 180), ("back_right", 225), ("right", 270), ("front_right", 315))
# observation terms the deployer knows how to assemble, in the training-side default order
TERM_ORDER = ("base_ang_vel", "projected_gravity", "velocity_commands",
              "joint_pos_rel", "joint_vel_rel", "last_action")
PD_MODE_FROM_RELEASE = "release"

REASON_REACHED, REASON_BRAKED, REASON_STALLED = "reached", "braked", "stalled"
REASON_FALLEN, REASON_BUDGET, REASON_STOPPED, REASON_SIM_DEAD = "fallen", "budget", "stopped", "sim_dead"
REASON_HELD, REASON_EARLY_STOP = "held", "early_stop"
REASON_CLEARANCE = "clearance_unavailable"
# why the body is holding its pose: the operator pressed the emergency stop, or it fell
HOLD_OPERATOR, HOLD_FALLEN = "operator", "fallen"


def build(spec: dict, bus: MotorBus, runner: SkillRunner):
    return HumanoidBody(spec, bus, runner)


@dataclass
class HumanoidActuatorSpec(ActuatorSpec):
    """ActuatorSpec plus what the world should know about this body (spawn height, chase camera,
    fall thresholds). The ZMQ client forwards only the base fields today; the world also reads
    these from the registry, so nothing is lost on the way."""
    extra: dict = field(default_factory=dict)


def _wrap(a: float) -> float:
    return math.atan2(math.sin(a), math.cos(a))


def _rot(quat_wxyz) -> np.ndarray:
    w, x, y, z = (float(v) for v in quat_wxyz)
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def _load_yaml(path: str) -> dict:
    import yaml
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


# ---- the policy release -----------------------------------------------------------------------------------
class PolicyRelease:
    """policy.onnx + contract.json + release.yaml, read once, nothing invented."""

    def __init__(self, path: str) -> None:
        self.dir = path
        for fn in ("policy.onnx", "contract.json", "release.yaml"):
            if not os.path.isfile(os.path.join(path, fn)):
                raise FileNotFoundError(f"policy release {path} lacks {fn}")
        with open(os.path.join(path, "contract.json"), encoding="utf-8") as f:
            c = json.load(f)
        rel = _load_yaml(os.path.join(path, "release.yaml"))
        self.name = str(rel.get("policy_id") or os.path.basename(path))
        self.joint_names: list[str] = list(c["joint_names"])
        self.default_pos = np.asarray(c["default_joint_pos"], np.float64)
        self.scales: dict = dict(c.get("term_scales") or {
            term['name']: 1.0 if term.get('scale') is None else term['scale']
            for term in c.get('obs_terms', []) if isinstance(term, dict) and 'name' in term})
        self.action_scale = float(c["action"]["scale"])
        self.policy_dt = float(c["timing"]["policy_dt_s"])
        self.history = int(c.get("history_length", 1) or 1)
        declared_terms = c.get("obs_terms") or c.get("term_order") or []
        terms = [t.get("term", t.get("name")) if isinstance(t, dict) else str(t) for t in declared_terms]
        self.term_order: tuple[str, ...] = tuple(terms) or TERM_ORDER
        if any(isinstance(t, dict) and t.get('history_length', self.history) != self.history for t in declared_terms):
            raise ValueError('Mixed observation history lengths are not supported')
        if set(self.scales) != set(self.term_order):
            raise ValueError('Every observation term needs an explicit contract scale')
        unknown = [t for t in self.term_order if t not in TERM_ORDER]
        if unknown:
            raise ValueError(f"contract observation terms {unknown} are not ones this family assembles")
        self.obs_dim = int(c.get("obs_dim", 0) or 0)
        gains = self._gains(c)
        missing = [n for n in self.joint_names if n not in gains]
        if missing:
            raise ValueError(f"contract has no gains for {missing}")
        self.kp = [float(gains[n]["kp"]) for n in self.joint_names]
        self.kd = [float(gains[n]["kd"]) for n in self.joint_names]
        self.torque_limit = [float(gains[n]["effort_limit"]) for n in self.joint_names]
        self.pd_mode = str(rel.get("pd_mode") or "")
        if self.pd_mode not in (PD_IMPLICIT, PD_EXPLICIT, PD_POSITION_ACTUATOR):
            raise ValueError(f"release.yaml pd_mode must be {PD_IMPLICIT}/{PD_EXPLICIT}/"
                             f"{PD_POSITION_ACTUATOR}, got {self.pd_mode!r}")
        rng = rel.get("command_ranges") or {}
        self.cmd_ranges = {k: (float(v[0]), float(v[1])) for k, v in rng.items()}
        self.lin_deadband = float(rel.get("lin_cmd_deadband", 0.0) or 0.0)
        self.turn_vx = float(rel.get("turn_vx", 0.0) or 0.0)
        import onnxruntime as ort
        ort.disable_telemetry_events()
        self._sess = ort.InferenceSession(Path(path, "policy.onnx").read_bytes(), providers=["CPUExecutionProvider"])
        self._in = self._sess.get_inputs()[0].name

    @staticmethod
    def _gains(c: dict) -> dict:
        if "gains" in c:
            return c["gains"]
        out: dict = {}
        for grp in (c.get("actuators") or {}).values():
            names = grp["joint_names"]
            for i, n in enumerate(names):
                def pick(arr, i=i):
                    if not arr:
                        return 0.0
                    return float(arr[i]) if i < len(arr) else float(arr[0])
                out[n] = {"kp": pick(grp.get("stiffness", [])), "kd": pick(grp.get("damping", [])),
                          "effort_limit": pick(grp.get("effort_limit", [])) or math.inf}
        return out

    def act(self, obs: np.ndarray) -> np.ndarray:
        return self._sess.run(None, {self._in: obs[None, :].astype(np.float32)})[0][0].astype(np.float64)

    def clamp_command(self, vx: float, vy: float, wz: float) -> tuple[float, float, float]:
        """Command ranges from release.yaml; the linear deadband snaps (0, deadband) to 0 or
        deadband — the policy never saw commands in that gap."""
        def snap(v: float) -> float:
            db = self.lin_deadband
            if db <= 0 or v == 0.0:
                return v
            return 0.0 if abs(v) < db / 2 else math.copysign(max(abs(v), db), v)

        def clip(k: str, v: float) -> float:
            lo, hi = self.cmd_ranges.get(k, (-math.inf, math.inf))
            return min(max(v, lo), hi)
        return clip("vx", snap(vx)), clip("vy", snap(vy)), clip("wz", wz)


# ---- the body -----------------------------------------------------------------------------------------------------
class VelocityPolicyBody:
    """Shared contract-driven locomotion for legged robot families."""

    family = "humanoid"

    def __init__(self, spec: dict, bus: MotorBus, runner: SkillRunner) -> None:
        self.name = spec["name"]
        self.version = str(spec.get("version", "0"))
        self.spec = spec
        self.bus = bus
        self.runner = runner
        self.loco = dict(DEFAULT_LOCOMOTION)
        self.loco.update(self._locomotion_knobs(spec))
        self.sensors = [s["name"] if isinstance(s, dict) else str(s) for s in spec.get("sensors", [])]
        self._sensor_source = 'simulation_physics_derived' if spec.get('_simulation_assets_root') else 'robot_bus'
        self._cam_map = {(s["name"] if isinstance(s, dict) else str(s)):
                         (s.get("camera", "") if isinstance(s, dict) else "") for s in spec.get("sensors", [])}

        skills = spec.get("skills") or {}
        records = [v['policy_record'] for v in skills.values() if v.get('policy_record')]
        if records:
            from ...motion_policies import inventory
            for record in records:
                if inventory(record['path'])[1] != record['files']:
                    raise ValueError('Policy files changed after task preparation')
        dirs = {str((v or {}).get("policy", "")) for v in skills.values()}
        dirs.discard("")
        if len(dirs) != 1:
            raise ValueError(f"the locomotion skills must share one policy release; body.yaml names {sorted(dirs)}")
        self.policy = PolicyRelease(dirs.pop())
        for record in records:
            if inventory(record['path'])[1] != record['files']:
                raise ValueError('Policy files changed during loading')
        act = spec.get("actuators") or {}
        self._clearance_query = dict(self.loco.get("clearance") or {})
        self._clearance_period = float(self._clearance_query.pop("scan_period_s", 0))
        self._clearance_query["support_body_names"] = list(act.get("foot_bodies") or [])
        if not math.isfinite(self._clearance_period) or self._clearance_period <= 0:
            raise ValueError("locomotion.clearance.scan_period_s must be finite and positive")
        if act.get("source", "contract") != "contract":
            raise ValueError(f"actuators.source {act.get('source')!r}: only 'contract' is supported")
        mode = str(act.get("pd_mode") or PD_MODE_FROM_RELEASE)
        pd_mode = self.policy.pd_mode if mode == PD_MODE_FROM_RELEASE else mode
        extra = {k: act[k] for k in ("start_height", "chase_body", "chase_back_m", "chase_up_m") if k in act}
        extra.update({"fall_tilt_rad": float(self.loco["fall_tilt_rad"]),
                      "fall_height_m": float(self.loco["fall_height_m"])})
        info = bus.spawn(HumanoidActuatorSpec(joint_names=self.policy.joint_names, pd_mode=pd_mode,
                                              kp=self.policy.kp, kd=self.policy.kd,
                                              torque_limit=self.policy.torque_limit,
                                              default_pos=self.policy.default_pos.tolist(), extra=extra))
        if list(info.get("joint_names") or []) != self.policy.joint_names:
            raise RuntimeError("the bus did not confirm the policy's joint order")
        self.pd_mode = pd_mode
        self.front_extent_m = float(info.get("front_extent_m", 0.0) or 0.0)
        self.brake_stop_m = self.front_extent_m + float(self.loco["brake_margin_m"])
        self.has_free_base = bool(info.get("has_free_base", True))

        self._cmd_lock = threading.Lock()
        self._cmd = np.zeros(3)                # vx vy wz, as sent to the policy
        self._command_revision = 0
        self._balance = None
        self._standing_generation = None
        balance_settings = act.get('standing_balance')
        if balance_settings and spec.get('_simulation_assets_root'):
            from ..balance import StandingBalance
            self._balance = StandingBalance(spec['_simulation_assets_root'], self.policy, balance_settings,
                                            physics_dt=info['dt'])
        self._state: BusState | None = None     # last bus read, for observe/status
        # Publish identity, origin and sample time together across policy/observe threads.
        self._heading_reference = (uuid4().hex, None, None)
        self._last = "nothing yet"
        self._sim_dead = False
        self._policy_error = ""
        # Hold revokes locomotion, but a standing biped still needs active feedback.
        # Only a fallen body freezes targets instead of continuing gait inference.
        # This simulation convention is not a hardware damping-mode guarantee.
        self._hold_lock = threading.Lock()
        self._stop_evidence = self._new_stop_evidence()
        self._hold_revision = 0
        self._held = False
        self._hold_reason = ""
        self._hold_targets: list[float] = []
        self._hold_pending: tuple[str, float] | None = None      # (reason, sim deadline) while coming to a stand
        self._hold_still_since: float | None = None
        self._last_targets: list[float] = []                     # what the PD is tracking right now
        self._stream_lock = threading.Lock()
        self._stream_active = False
        self._stream_settling = False
        self._stream_settling_started_t: float | None = None
        self._stream_exec_id = ""
        self._stream_target = (0.0, 0.0, 0.0)
        self._stream_smooth_cmd = [0.0, 0.0, 0.0]
        self._stream_deadline_mono: float | None = None
        self._stream_next_scan: float = 0.0
        self._stream_stop_reason: str = ""
        self._stream_clearance: dict = {}
        self._stream_braked: bool = False
        self._preempt_requested: bool = False
        self._motion_phase: str = "idle"
        self._running = True
        self._thread = threading.Thread(target=self._policy_loop, name=f"nerv-{self.family}-policy", daemon=True)
        self._thread.start()

    @staticmethod
    def _locomotion_knobs(spec: dict) -> dict:
        """`locomotion:` from the spec dict, or from body.yaml on disk when the registry schema
        dropped it (BodySpec has no such field yet)."""
        loco = spec.get("locomotion")
        if loco is None and spec.get("dir"):
            try:
                loco = _load_yaml(os.path.join(spec["dir"], "body.yaml")).get("locomotion")
            except Exception:
                loco = None
        return dict(loco or {})

    # ---- System 1: the policy loop -------------------------------------------------------------------------
    def _set_command(self, vx: float, vy: float, wz: float) -> None:
        with self._cmd_lock:
            command = np.array(self.policy.clamp_command(vx, vy, wz), np.float64)
            if not np.array_equal(command, self._cmd):
                self._command_revision = getattr(self, '_command_revision', 0) + 1
                if getattr(self, '_balance', None) is not None:
                    self._balance.reset()
            self._cmd = command

    def _observation(self, st: BusState, hist: dict | None, prev_action: np.ndarray):
        p = self.policy
        R = _rot(st.imu_quat) if len(st.imu_quat) == 4 else np.eye(3)
        gyro = np.asarray(st.imu_gyro if len(st.imu_gyro) == 3 else [0.0, 0.0, 0.0], np.float64)
        grav_b = R.T @ np.array([0.0, 0.0, -1.0])
        with self._cmd_lock:
            cmd = self._cmd.copy()
        s = p.scales
        frame = {
            "base_ang_vel": gyro * s["base_ang_vel"],
            "projected_gravity": grav_b * s["projected_gravity"],
            "velocity_commands": cmd * s["velocity_commands"],
            "joint_pos_rel": (np.asarray(st.joint_pos, np.float64) - p.default_pos) * s["joint_pos_rel"],
            "joint_vel_rel": np.asarray(st.joint_vel, np.float64) * s["joint_vel_rel"],
            "last_action": prev_action * s["last_action"],
        }
        frame = {k: np.asarray(v, np.float64).ravel() for k, v in frame.items()}
        if p.history <= 1:
            return np.concatenate([frame[k] for k in p.term_order]), None
        # per-term history blocks (oldest → newest), then the blocks back to back — the training
        # layout; a per-frame layout has the same size and silently wrong values
        if hist is None:
            hist = {k: deque([frame[k]] * p.history, maxlen=p.history) for k in p.term_order}
        else:
            for k in p.term_order:
                hist[k].append(frame[k])
        return np.concatenate([np.concatenate(list(hist[k])) for k in p.term_order]), hist

    def _clip_stream_target(self, vx: float, vy: float, wz: float) -> tuple[float, float, float]:
        def clip(key: str, val: float) -> float:
            lo, hi = self.policy.cmd_ranges.get(key, (-math.inf, math.inf))
            return min(max(val, lo), hi)

        return clip("vx", vx), clip("vy", vy), clip("wz", wz)

    def _stream_clearance_check(self, vx: float, vy: float, wz: float) -> tuple[str | None, dict]:
        if vx == 0.0 and vy == 0.0 and wz == 0.0:
            return None, {
                "valid": True,
                "reason": "clear",
                "travel_clearance_m": float(self.loco["lidar_range_m"]),
                "turn_clear": True,
            }
        clearance: dict = {
            "valid": True,
            "reason": "clear",
            "travel_clearance_m": float(self.loco["lidar_range_m"]),
            "turn_clear": True,
        }
        if vx > 0.0:
            reason, clearance = self._motion_clearance("dist")
            if reason is not None:
                return reason, clearance
        if wz != 0.0:
            reason, turn_clr = self._motion_clearance("yaw")
            if reason is not None:
                return reason, turn_clr
            if vx <= 0.0:
                clearance = turn_clr
        if vx < 0.0 or vy != 0.0:
            if vx <= 0.0 and wz == 0.0:
                reason, clearance = self._motion_clearance("yaw")
                if reason is not None:
                    return reason, clearance
            try:
                rays = self._clearances()
            except Exception as error:
                return REASON_CLEARANCE, {"valid": False, "reason": "unavailable", "message": str(error)}
            bearings: list[str] = []
            if vx < 0.0:
                bearings.extend(["back", "back_left", "back_right"])
            if vy > 0.0:
                bearings.extend(["left", "front_left", "back_left"])
            if vy < 0.0:
                bearings.extend(["right", "front_right", "back_right"])
            vals = [rays[b] for b in bearings if b in rays]
            if vals:
                min_dir = min(vals)
                if min_dir <= float(self.brake_stop_m):
                    return REASON_BRAKED, {
                        "valid": True,
                        "reason": "obstacle",
                        "travel_clearance_m": min_dir,
                        "turn_clear": True,
                        "direction_clearances": rays,
                    }
        return None, clearance

    def _stop_stream_immediately(
        self,
        *,
        reason: str = "",
        clearance: dict | None = None,
        settling: bool = True,
    ) -> None:
        stream_lock = getattr(self, "_stream_lock", None)
        if stream_lock is not None:
            with stream_lock:
                was_active = self._stream_active
                self._stream_active = False
                self._stream_target = (0.0, 0.0, 0.0)
                self._stream_smooth_cmd = [0.0, 0.0, 0.0]
                self._stream_deadline_mono = None
                if reason and (was_active or not self._stream_stop_reason):
                    self._stream_stop_reason = reason
                if clearance is not None:
                    self._stream_clearance = clearance
                if was_active or not self._stream_stop_reason or reason == REASON_BRAKED:
                    self._stream_braked = self._stream_stop_reason == REASON_BRAKED
                with self._cmd_lock:
                    cmd_nonzero = bool(np.any(self._cmd))
                if settling and (was_active or cmd_nonzero):
                    self._stream_settling = True
                    self._stream_settling_started_t = self._state.t if self._state is not None else None
                    self._motion_phase = "decelerating"
                elif not settling:
                    self._stream_settling = False
                    self._stream_settling_started_t = None
                    if not was_active:
                        self._motion_phase = "idle"
        self._set_command(0.0, 0.0, 0.0)

    def _policy_loop(self) -> None:
        p = self.policy
        hist = None
        prev_action = np.zeros(len(p.joint_names))
        last_t: float | None = None
        last_advance_wall = time.perf_counter()
        dead_wall = float(self.loco["sim_dead_wall_s"])
        while self._running:
            try:
                st = self.bus.read()
            except Exception as e:
                self._policy_error = f"{type(e).__name__}: {e}"
                if hasattr(self, "_stop_evidence"):
                    self._stop_evidence.invalidate()
                time.sleep(p.policy_dt)
                continue
            topology = getattr(st, 'extra', {}).get('topology_revision')
            if topology != getattr(self, '_topology_revision', None):
                hist, prev_action = None, np.zeros(len(p.joint_names))
                self._topology_revision = topology
                if getattr(self, '_balance', None) is not None:
                    self._balance.reset()
                if hasattr(self, '_stop_evidence'):
                    self._stop_evidence.invalidate()
                self.runner.stop.request()
                self._stop_stream_immediately(reason="topology_changed", settling=False)
            if hasattr(self, '_stop_evidence'):
                self._stop_evidence.update(st, fallen=self._fallen(st))
            if last_t is not None and st.t < last_t:          # the world was reset: start over
                hist, prev_action, last_t = None, np.zeros(len(p.joint_names)), None
                self._heading_reference = (uuid4().hex, None, None)
                if getattr(self, '_balance', None) is not None:
                    self._balance.reset()
                self._stop_stream_immediately(reason="reset", settling=False)
                self._release(after_reset=True)                # back at the spawn pose: nothing to hold
            if last_t is not None:
                deadline = last_t + p.policy_dt
                if st.t < deadline - 0.25 * p.policy_dt:
                    if time.perf_counter() - last_advance_wall > dead_wall:
                        self._sim_dead = True
                    time.sleep(min(p.policy_dt, max(0.0005, 0.8 * (deadline - st.t))))
                    continue
            last_t = st.t
            last_advance_wall = time.perf_counter()
            self._sim_dead = False
            self._state = st
            reference = self._heading_reference
            if reference[1] is None and math.isfinite(st.odom_yaw) and math.isfinite(st.t):
                self._heading_reference = (reference[0], float(st.odom_yaw), float(st.t))
            if not self._held and self._fallen(st):
                self._stop_stream_immediately(reason=REASON_FALLEN, settling=False)
                self._hold(HOLD_FALLEN, st)
            pend = self._hold_pending
            if pend is not None and not self._held:                # emergency stop: latch once still
                reason, deadline = pend
                if self._quiet_hold_ready(st) or st.t >= deadline:
                    self._hold(reason, st)
            stream_lock = getattr(self, "_stream_lock", None)
            if stream_lock is not None:
                with stream_lock:
                    stream_active = self._stream_active
                    stream_settling = self._stream_settling
                    settling_started_t = self._stream_settling_started_t
                    stream_target = self._stream_target
                    stream_smooth = list(self._stream_smooth_cmd)
                    stream_deadline = self._stream_deadline_mono
                    next_scan = self._stream_next_scan
                if stream_active:
                    if self._held or self._fallen(st) or getattr(self, "_preempt_requested", False):
                        self._stop_stream_immediately(
                            reason=REASON_FALLEN if self._fallen(st) else (
                                REASON_EARLY_STOP if getattr(self, "_preempt_requested", False) else REASON_HELD
                            ),
                            settling=not (self._held or self._fallen(st)),
                        )
                    elif stream_deadline is not None and time.monotonic() >= stream_deadline:
                        self._stop_stream_immediately(reason="deadman_ttl_expired", settling=True)
                    else:
                        if st.t >= next_scan:
                            chk = tuple(
                                tgt if abs(tgt) >= abs(sm) else sm
                                for tgt, sm in zip(stream_target, stream_smooth)
                            )
                            reason, clearance = self._stream_clearance_check(*chk)
                            with stream_lock:
                                self._stream_next_scan = st.t + self._clearance_period
                            if reason is not None:
                                self._stop_stream_immediately(reason=reason, clearance=clearance, settling=True)
                                stream_active = False
                        if stream_active:
                            dt = p.policy_dt
                            max_steps = (
                                float(self.loco.get("stream_slew_vx_m_s2", 1.5)) * dt,
                                float(self.loco.get("stream_slew_vy_m_s2", 1.0)) * dt,
                                float(self.loco.get("stream_slew_wz_rad_s2", 3.0)) * dt,
                            )
                            next_smooth = [
                                tgt if abs(tgt - cur) <= step else cur + math.copysign(step, tgt - cur)
                                for cur, tgt, step in zip(stream_smooth, stream_target, max_steps)
                            ]
                            settled_now = bool(
                                self._stop_evidence.snapshot().get("stop_confirmed") and self._standing_ready()
                            )
                            with stream_lock:
                                if self._stream_active:
                                    self._stream_smooth_cmd = next_smooth
                                    target_zero = not any(abs(v) > 1e-6 for v in self._stream_target)
                                    smooth_zero = not any(abs(v) > 1e-6 for v in next_smooth)
                                    if not target_zero:
                                        self._motion_phase = "moving"
                                    elif not smooth_zero:
                                        self._motion_phase = "decelerating"
                                    elif self._motion_phase == "decelerating" and settled_now:
                                        self._motion_phase = "settled"
                                    still_active = True
                                else:
                                    still_active = False
                            if still_active:
                                self._set_command(next_smooth[0], next_smooth[1], next_smooth[2])
                elif stream_settling:
                    if self._fallen(st) or self._held:
                        with stream_lock:
                            self._stream_settling = False
                            self._stream_settling_started_t = None
                            self._motion_phase = "idle"
                    elif self._stop_evidence.snapshot().get("stop_confirmed") and self._standing_ready():
                        with stream_lock:
                            self._stream_settling = False
                            self._stream_settling_started_t = None
                            self._motion_phase = "settled"
                    elif settling_started_t is not None and st.t - settling_started_t >= float(
                        self.loco.get("motion_settle_s", self.loco["hold_settle_s"])
                    ):
                        with stream_lock:
                            self._stream_settling = False
                            self._stream_settling_started_t = None
                            self._motion_phase = "idle"
            with self._hold_lock:
                # A standing biped needs active balance. Freeze targets only
                # after a fall; ordinary hold uses standing feedback after gait braking.
                hold = list(self._hold_targets) if self._held and self._fallen(st) else None
                hold_revision = getattr(self, '_hold_revision', 0)
            if hold is not None:                                # holding: keep the pose, do not think
                try:
                    self.bus.write(BusCommand(targets=hold, topology_revision=topology))
                except Exception as e:
                    self._policy_error = f"{type(e).__name__}: {e}"
                hist, prev_action = None, np.zeros(len(p.joint_names))   # a fresh start on release
                continue
            try:
                balance = getattr(self, '_balance', None)
                if balance is not None:
                    with self._cmd_lock:
                        resting = not np.any(self._cmd)
                        command_revision = self._command_revision
                    if resting and not self._fallen(st):
                        target = balance.update(st, quiet=self._stop_evidence.snapshot()['stop_confirmed'])
                        if target is not None:
                            with self._hold_lock, self._cmd_lock:
                                if (self._hold_revision == hold_revision
                                        and self._command_revision == command_revision):
                                    self.bus.write(BusCommand(targets=target.tolist(), topology_revision=topology))
                                    generation = balance.status()['generation']
                                    if self._standing_generation != generation:
                                        self._standing_generation = generation
                                        self._stop_evidence.invalidate()
                                    self._last_targets = target.tolist()
                            hist, prev_action = None, np.zeros(len(p.joint_names))
                            self._policy_error = ''
                            continue
                obs, hist = self._observation(st, hist, prev_action)
                if p.obs_dim and obs.shape[0] != p.obs_dim:
                    raise ValueError(f"assembled {obs.shape[0]} observation values, contract says {p.obs_dim}")
                action = p.act(obs)
                prev_action = action
                if action.shape != (len(p.joint_names),) or not np.isfinite(action).all():
                    raise ValueError("Policy returned invalid action dimensions or values")
                targets = p.default_pos + action * p.action_scale
                # A hold may latch while inference is outside this lock. The
                # final actuator write must recheck the same hold state.
                with self._hold_lock:
                    if getattr(self, '_hold_revision', 0) != hold_revision:
                        continue
                    self.bus.write(BusCommand(targets=targets.tolist(), topology_revision=topology))
                    self._last_targets = targets.tolist()
                self._policy_error = ""
            except Exception as e:
                self._policy_error = f"{type(e).__name__}: {e}"
                time.sleep(p.policy_dt)

    # ---- measurements from the bus ------------------------------------------------------------------------
    def _tilt(self, st: BusState) -> float:
        if len(st.imu_quat) != 4:
            return 0.0
        return math.acos(max(-1.0, min(1.0, float(_rot(st.imu_quat)[2, 2]))))

    def _fallen(self, st: BusState) -> bool:
        if not self.has_free_base:
            return False
        return self._tilt(st) > float(self.loco["fall_tilt_rad"]) or st.base_height < float(self.loco["fall_height_m"])

    # ---- hold (revoke locomotion while supervising balance) --------------------------------------------------------
    def _new_stop_evidence(self):
        from ..stopping import QuietWindow
        return QuietWindow(joint_limit=float(self.loco['hold_still_rad_s']),
            linear_limit=float(self.loco.get('hold_linear_m_s', DEFAULT_LOCOMOTION['hold_linear_m_s'])),
            angular_limit=float(self.loco.get('hold_angular_rad_s', DEFAULT_LOCOMOTION['hold_angular_rad_s'])),
            duration=float(self.loco['hold_still_s']), max_age=float(self.loco['sim_dead_wall_s']))

    def _stop_snapshot(self):
        value = self._stop_evidence.snapshot()
        if self._hold_pending is not None:
            value['stop_state'] = 'stopping'
        return value

    def _hold_receipt(self):
        evidence = self._stop_evidence.snapshot() if hasattr(self, '_stop_evidence') else {
            'stop_confirmed':False, 'stop_state':'stop_unconfirmed'}
        return {'ok': bool(evidence['stop_confirmed']), 'accepted': True, 'held': self._held,
                'reason': self._hold_reason, 'message': self._last, **evidence}

    def _quiet_hold_ready(self, st: BusState) -> bool:
        speeds = [abs(float(v)) for v in st.joint_vel]
        if (not speeds or not all(math.isfinite(v) for v in speeds)
                or max(speeds) >= float(self.loco["hold_still_rad_s"])):
            self._hold_still_since = None
            return False
        if self._hold_still_since is None:
            self._hold_still_since = st.t
        return st.t - self._hold_still_since >= float(self.loco["hold_still_s"])

    def _hold(self, reason: str, st: BusState | None = None) -> dict:
        """Revoke locomotion; keep supervised standing feedback unless fallen."""
        self.runner.stop.request()                              # any running skill ends on its next tick
        self._set_command(0.0, 0.0, 0.0)
        with self._hold_lock:
            self._hold_pending = None
            self._hold_still_since = None
            if self._held:
                return self._hold_receipt()
            if st is None:
                st = self._state or self.bus.read()
            # Preserve the policy's gravity compensation offset. A measured pose
            # alone discards it. The quiet interval reduces settling drift but
            # does not prove static stability, especially on timeout or a fall.
            self._hold_revision = getattr(self, '_hold_revision', 0) + 1
            self._hold_targets = [float(v) for v in (self._last_targets or st.joint_pos)]
            self._held, self._hold_reason = True, reason
            targets = list(self._hold_targets)
        try:
            self.bus.write(BusCommand(targets=targets, topology_revision=getattr(st, 'extra', {}).get('topology_revision')))           # do not wait for the loop's next tick
        except Exception as e:
            self._policy_error = f"{type(e).__name__}: {e}"
        self._last = "holding after a fall" if reason == HOLD_FALLEN else "motion revoked; supervising standing balance"
        return self._hold_receipt()

    def _release(self, after_reset: bool = False) -> dict:
        with self._hold_lock:
            self._hold_pending = None
            self._hold_still_since = None
            if not self._held:
                return {"ok": True, "message": "not holding", "held": False, "reason": ""}
            was = self._hold_reason
            self._hold_revision = getattr(self, '_hold_revision', 0) + 1
            self._held, self._hold_reason, self._hold_targets = False, "", []
        self._last = "back at the spawn pose" if after_reset else f"released the hold ({was}); standing"
        return {"ok": True, "message": self._last, "held": False, "reason": ""}

    def hold(self, reason: str = HOLD_OPERATOR) -> dict:
        """Revoke locomotion and await sensor-based stopping.

        Standing uses qualified feedback after zero-command braking. A fallen body
        retains joint targets. Acceptance and physical stop confirmation differ.
        """
        reason = reason or HOLD_OPERATOR
        st = self._state
        if self._held or st is None or self._fallen(st) or self._sim_dead:
            return self._hold(reason, st)
        settle = float(self.loco["hold_settle_s"])
        self.runner.stop.request()
        self._set_command(0.0, 0.0, 0.0)
        with self._hold_lock:
            self._hold_still_since = None
            self._hold_pending = (reason, st.t + settle)
        wall_limit = time.perf_counter() + settle + float(self.loco["sim_dead_wall_s"])
        while not self._held and time.perf_counter() < wall_limit:
            time.sleep(float(self.loco["poll_s"]))
        if not self._held:                                      # the loop never got there: latch anyway
            return self._hold(reason, self._state)
        return self._hold_receipt()

    def release(self) -> dict:
        st = self._state or self.bus.read()
        if self._fallen(st):
            return {"ok": False, "held": self._held, "reason": self._hold_reason,
                    "message": ("the body is down; releasing would only make it thrash. "
                                "Reset the world (simulation) or stand it up first (hardware)")}
        return self._release()

    @property
    def held(self) -> bool:
        return self._held

    def _front_cone(self) -> float:
        n = max(1, int(self.loco["brake_rays"]))
        half = float(self.loco["brake_cone_deg"]) / 2.0
        angles = [0.0] if n == 1 else [-half + 2 * half * i / (n - 1) for i in range(n)]
        return min(self.bus.rays(angles, float(self.loco["lidar_range_m"])))

    def _clearances(self) -> dict[str, float]:
        r = self.bus.rays([float(d) for _n, d in CLEARANCE_BEARINGS], float(self.loco["lidar_range_m"]))
        return {name: round(v, 2) for (name, _d), v in zip(CLEARANCE_BEARINGS, r)}

    def _motion_clearance(self, kind: str) -> tuple[str | None, dict]:
        """Fail closed on missing measurements; the world returns no scene identities."""
        try:
            query = dict(self._clearance_query, motion="forward" if kind == "dist" else "turn")
            measurement = self.bus.clearance(query)
            if not measurement.get("valid"):
                reason = ("scene_test_active" if measurement.get("reason") == "scene_test_active"
                          else REASON_CLEARANCE)
                return reason, measurement
            distance = float(measurement["travel_clearance_m"])
            if not math.isfinite(distance) or distance < 0:
                raise ValueError("invalid travel clearance")
            blocked = (distance <= float(self.loco["brake_margin_m"]) if kind == "dist"
                       else not measurement["turn_clear"])
            return REASON_BRAKED if blocked else None, measurement
        except Exception as error:
            return REASON_CLEARANCE, {"valid": False, "reason": "unavailable",
                                      "message": str(error)}

    def _sleep_sim(self, seconds: float, should_abort) -> None:
        if seconds <= 0:
            return
        st = self.bus.read()
        end = st.t + seconds
        last_t, last_wall = st.t, time.perf_counter()
        while True:
            st = self.bus.read()
            if st.t >= end or should_abort():
                return
            if st.t > last_t:
                last_t, last_wall = st.t, time.perf_counter()
            elif time.perf_counter() - last_wall > float(self.loco["sim_dead_wall_s"]):
                return
            time.sleep(float(self.loco["poll_s"]))

    def _standing_ready(self):
        balance = getattr(self, '_balance', None)
        if balance is None:
            return True
        status = balance.status()
        return (status['mode'] == 'standing' and not status['error']
                and status['generation'] == self._standing_generation
                and self._stop_evidence.snapshot()['stop_confirmed'])

    def _settle_motion(self):
        """Confirm quiet after standing feedback has actually taken over."""
        start = self.bus.read()
        last_t, last_wall = start.t, time.perf_counter()
        evidence = self._new_stop_evidence()
        evidence.update(start, fallen=self._fallen(start))
        while True:
            state = self.bus.read()
            if self._fallen(state):
                return False, state
            quiet = evidence.update(state, fallen=self._fallen(state))
            if quiet['stop_confirmed'] and self._standing_ready():
                return True, state
            if state.t-start.t >= float(self.loco.get('motion_settle_s', self.loco['hold_settle_s'])):
                return False, state
            if state.t > last_t:
                last_t, last_wall = state.t, time.perf_counter()
            elif time.perf_counter()-last_wall >= float(self.loco['sim_dead_wall_s']):
                return False, state
            time.sleep(float(self.loco['poll_s']))

    def _drive_until(self, vx: float, vy: float, wz: float, budget_s: float, kind: str, target: float,
                     progress, should_abort) -> dict:
        """Hold a velocity command until the MEASURED quantity reaches the target, or stall /
        brake / fall / budget / stop. Closed loop on the odometry like any real navigation stack:
        the gait still walks by itself; we only decide when to stop commanding."""
        L = self.loco
        st = self.bus.read()
        x0, y0 = (st.odom_xy + [0.0, 0.0])[:2]
        yaw0 = st.odom_yaw
        prev_yaw, acc_yaw = yaw0, 0.0
        best, t_stall = 0.0, st.t
        t_end = st.t + max(0.0, budget_s)
        reason, braked_at = REASON_BUDGET, None
        wd_sim, wd_wall = st.t, time.perf_counter()
        safety_reason, clearance = self._motion_clearance(kind)
        next_scan = st.t + self._clearance_period
        # No nonzero velocity command reaches the gait before the first valid scan.
        self._set_command(0.0, 0.0, 0.0)
        if should_abort():
            safety_reason = REASON_EARLY_STOP if getattr(self, "_preempt_requested", False) else REASON_STOPPED
        if safety_reason is None:
            self._set_command(vx, vy, wz)
        try:
            while True:
                if safety_reason is not None:
                    reason = safety_reason
                    braked_at = clearance.get("travel_clearance_m")
                    break
                st = self.bus.read()
                if st.t >= t_end:
                    break
                if st.t > wd_sim:
                    wd_sim, wd_wall = st.t, time.perf_counter()
                elif time.perf_counter() - wd_wall > float(L["sim_dead_wall_s"]):
                    reason = REASON_SIM_DEAD
                    break
                if should_abort():
                    reason = REASON_EARLY_STOP if getattr(self, "_preempt_requested", False) else REASON_STOPPED
                    break
                if self._fallen(st):
                    reason = REASON_FALLEN
                    break
                if st.t >= next_scan:
                    safety_reason, clearance = self._motion_clearance(kind)
                    next_scan = st.t + self._clearance_period
                    if safety_reason is not None:
                        continue
                x, y = (st.odom_xy + [0.0, 0.0])[:2]
                acc_yaw += _wrap(st.odom_yaw - prev_yaw)
                prev_yaw = st.odom_yaw
                forward = (x-x0)*math.cos(yaw0) + (y-y0)*math.sin(yaw0)
                prog = forward if kind == "dist" else acc_yaw * (1 if wz >= 0 else -1)
                if prog >= target:
                    reason = REASON_REACHED
                    break
                if kind == 'dist' and prog > float(L['stall_eps_m']):
                    # Approach using the measured remainder and the existing stop
                    # settling horizon. Stay strictly above the release deadband;
                    # no untrained tiny command and no distance offset is used.
                    minimum = math.nextafter(self.policy.lin_deadband, math.inf)
                    approach = max(minimum, min(vx, (target-prog) / float(L['hold_settle_s'])))
                    self._set_command(approach, vy, wz)
                if prog > best + float(L["stall_eps_m"]):
                    best, t_stall = prog, st.t
                elif st.t - t_stall > float(L["stall_timeout_s"]):
                    reason = REASON_STALLED
                    break
                if progress and target > 0:
                    progress(min(0.99, max(float(L["progress_start"]), prog / target)),
                             f"{prog:.2f}/{target:.2f} {'m' if kind == 'dist' else 'rad'}")
                time.sleep(float(L["poll_s"]))
        finally:
            self._motion_phase = "decelerating"
            if progress:
                progress(1.0, "motion_phase=decelerating")
            self._set_command(0.0, 0.0, 0.0)
        braking_start = self.bus.read()
        settled, st = self._settle_motion()
        self._motion_phase = "settled" if settled else "idle"
        self._preempt_requested = False
        x1, y1 = (st.odom_xy + [0.0, 0.0])[:2]
        acc_yaw += _wrap(st.odom_yaw - prev_yaw)
        return {"moved_m": round(math.hypot(x1 - x0, y1 - y0), 3), "turned_deg": round(math.degrees(acc_yaw), 1),
                "forward_m": round((x1-x0)*math.cos(yaw0) + (y1-y0)*math.sin(yaw0), 3),
                "lateral_m": round(-(x1-x0)*math.sin(yaw0) + (y1-y0)*math.cos(yaw0), 3),
                "stop_state": "stopped" if settled else "stop_unconfirmed",
                "execution_status": "completed" if reason == REASON_REACHED and settled else "interrupted",
                "motion_phase": self._motion_phase,
                "fallen": self._fallen(st), "reason": reason,
                "stop_confirmed": settled, "timed_out": reason == REASON_BUDGET,
                "braking_m": round(math.hypot(x1-braking_start.odom_xy[0], y1-braking_start.odom_xy[1]), 3),
                "front_m": round(braked_at, 2) if braked_at is not None else None,
                "motion_clearance": clearance,
                "braked": reason == REASON_BRAKED, "stalled": reason == REASON_STALLED,
                "sim_time": round(st.t, 3)}

    # ---- skills -----------------------------------------------------------------------------------------------
    def _move_forward(self, meters: float, progress, should_abort) -> dict:
        L = self.loco
        self._preempt_requested = False
        self._motion_phase = "moving"
        speed = float(L["walk_speed"])
        budget = meters / max(1e-6, speed) * float(L["time_factor"]) + float(L["time_extra_s"])
        progress(float(L["progress_start"]), f"walking forward {meters:g} m")
        r = self._drive_until(speed, 0.0, 0.0, budget, "dist", meters, progress, should_abort)
        moved = r["forward_m"]
        r["target_m"] = meters
        r["target_error_m"] = round(moved-meters, 3)
        r["travel_threshold_crossed"] = r["reason"] == REASON_REACHED
        r["target_reached"] = None  # Requires a qualified tolerance or independent task evaluator.
        if not r["stop_confirmed"]:
            return {"ok": False, "message": "Motion ended; stable stop is unconfirmed", "data": r}
        if r["fallen"]:
            return {"ok": False, "message": f"fell while walking forward (moved {moved:.2f} m)", "data": r}
        if r["reason"] == REASON_EARLY_STOP:
            return {"ok": True, "message": f"preempted (early_stop) after {moved:.2f} m",
                    "data": {**r, "preempted": True}}
        if r["reason"] == REASON_STOPPED:
            return {"ok": False, "message": f"stopped by the operator after {moved:.2f} m", "data": r}
        if r["reason"] == REASON_SIM_DEAD:
            return {"ok": False, "message": f"the world stopped answering after {moved:.2f} m", "data": r}
        if r["reason"] in (REASON_CLEARANCE, "scene_test_active"):
            return {"ok": False, "message": f"walking inhibited: {r['reason']}", "data": r}
        if r["reason"] == REASON_BRAKED:
            if moved < float(L["brake_zero_move_m"]):
                return {"ok": False, "message": (f"did not move: {r['motion_clearance']['reason']} within "
                                                f"the safety distance"), "data": r}
            return {"ok": False, "message": (f"walked {moved:.2f} m then braked: "
                                            f"{r['motion_clearance']['reason']} ahead"), "data": r}
        if r["reason"] != REASON_REACHED:
            return {"ok": False, "message": f"Forward progress {moved:.2f} m; motion ended: {r['reason']}. "
                                           "The cause of lost progress is not established.", "data": r}
        return {"ok": True, "message": f"walked forward {moved:.2f} m", "data": r}

    def _turn(self, degrees: float, sign: int, progress, should_abort) -> dict:
        L = self.loco
        self._preempt_requested = False
        self._motion_phase = "moving"
        rate = float(L["turn_rate"])
        rad = math.radians(degrees)
        budget = rad / max(1e-6, rate) * float(L["time_factor"]) + float(L["time_extra_s"])
        side = "left" if sign > 0 else "right"
        progress(float(L["progress_start"]), f"turning {side} {degrees:g}°")
        r = self._drive_until(self.policy.turn_vx, 0.0, sign * rate, budget, "yaw", rad, progress, should_abort)
        turned = sign * r["turned_deg"]
        r["target_deg"] = degrees
        r["target_error_deg"] = round(turned-degrees, 1)
        r["travel_threshold_crossed"] = r["reason"] == REASON_REACHED
        r["target_reached"] = None  # Requires a qualified tolerance or independent task evaluator.
        if not r["stop_confirmed"]:
            return {"ok": False, "message": "Turn ended; stable stop is unconfirmed", "data": r}
        if r["fallen"]:
            return {"ok": False, "message": f"fell while turning {side} (turned {turned:.0f}°)", "data": r}
        if r["reason"] == REASON_EARLY_STOP:
            return {"ok": True, "message": f"preempted (early_stop) after turning {turned:.0f}°",
                    "data": {**r, "preempted": True}}
        if r["reason"] == REASON_STOPPED:
            return {"ok": False, "message": f"stopped by the operator after turning {turned:.0f}°", "data": r}
        if r["reason"] == REASON_SIM_DEAD:
            return {"ok": False, "message": f"the world stopped answering after {turned:.0f}°", "data": r}
        if r["reason"] in (REASON_CLEARANCE, "scene_test_active", REASON_BRAKED):
            return {"ok": False, "message": (f"turn stopped after {turned:.0f}°: "
                                             f"{r['motion_clearance'].get('reason', r['reason'])}"), "data": r}
        if r["reason"] != REASON_REACHED:
            return {"ok": False, "message": f"Turn ended: {r['reason']} after {turned:.0f}°", "data": r}
        msg = f"turned {side} {turned:.0f}°"
        if r["moved_m"] >= float(L["turn_report_move_m"]):
            msg += f", drifting {r['moved_m']:.2f} m"
        return {"ok": True, "message": msg, "data": r}

    # ---- BodyImpl ------------------------------------------------------------------------------------------------
    def tools(self) -> list[dict]:
        L = self.loco
        return [
            {"name": "move_forward", "kind": KIND_SKILL,
             "description": (f"Walk straight ahead a distance in metres (at most {L['max_move_m']:g} per call). "
                             f"The body walks with its real gait, so the distance covered is measured, not "
                             f"assumed; it checks physical obstacles at multiple heights and ground support, "
                             f"braking before blocked or unsupported space. You are told how far it "
                             f"went and how much room is left ahead. It never steers around obstacles: "
                             f"where to go, and what to do when blocked, is your decision."),
             "parameters": {"type": "object",
                            "properties": {"meters": {"type": "number", "minimum": float(L.get("min_move_m", 0)),
                                                      "maximum": float(L["max_move_m"]),
                                                      "default": float(L["default_move_m"]),
                                                      "description": "distance to walk forward, metres"}},
                            "required": ["meters"]}},
            {"name": "turn_left", "kind": KIND_SKILL,
             "description": (f"Turn left (counter-clockwise) on the spot by an angle in degrees (at most "
                             f"{L['max_turn_deg']:g} per call). Read the measured angle, drift and "
                             f"stop status in the result. A completed request does not guarantee stable stopping."),
             "parameters": {"type": "object",
                            "properties": {"degrees": {"type": "number", "minimum": 0,
                                                       "maximum": float(L["max_turn_deg"]),
                                                       "default": float(L["default_turn_deg"]),
                                                       "description": "angle to turn left, degrees"}},
                            "required": ["degrees"]}},
            {"name": "turn_right", "kind": KIND_SKILL,
             "description": (f"Turn right (clockwise) on the spot by an angle in degrees (at most "
                             f"{L['max_turn_deg']:g} per call). Read the measured angle, drift and "
                             f"stop status in the result. A completed request does not guarantee stable stopping."),
             "parameters": {"type": "object",
                            "properties": {"degrees": {"type": "number", "minimum": 0,
                                                       "maximum": float(L["max_turn_deg"]),
                                                       "default": float(L["default_turn_deg"]),
                                                       "description": "angle to turn right, degrees"}},
                            "required": ["degrees"]}},
        ]

    def observe(self):
        reference = self._heading_reference
        st = self.bus.read()
        heading_valid = (reference[1] is not None and reference[2] is not None
                         and all(math.isfinite(v) for v in (st.t, st.odom_yaw, reference[1], reference[2]))
                         and st.t >= reference[2])
        heading = math.degrees(_wrap(st.odom_yaw - reference[1])) if heading_valid else None
        state = {"clearance_m": self._clearances(), "front_cone_m": round(self._front_cone(), 2),
                 "fallen": self._fallen(st), "heading_deg": round(heading, 1) if heading_valid else None,
                 "held": self._held, "hold_reason": self._hold_reason,
                 "last_action": self._last, "t": round(st.t, 3),
                 "topology_revision": st.extra.get('topology_revision'),
                 "stop_evidence": self._stop_snapshot(),
                 "motion_phase": getattr(self, "_motion_phase", "idle")}
        from ..sensor_state import proprioception
        state['proprioception'] = proprioception(st, self.policy.joint_names, source=self._sensor_source)
        state['heading_reference'] = {'valid':heading_valid, 'frame_id':reference[0],
            'frame':'runtime_initial_base_heading', 'unit':'degree', 'sample_sim_time':float(st.t),
            'reset_semantics':'new Runtime or simulation clock reset changes frame_id'}
        state['range_semantics'] = {'frame':'base_yaw_gravity_aligned', 'forward':'+X', 'left':'+Y',
            'positive_turn':'counterclockwise', 'clearance_m':'single_height_point_rays',
            'front_cone_m':'minimum_single_height_point_ray; not full-body traversability'}
        forward_reason, forward_space = self._motion_clearance('dist')
        turn_reason, turn_space = self._motion_clearance('yaw')
        state['motion_space'] = {'schema_revision':1, 'forward':{**forward_space, 'inhibit_reason':forward_reason},
                                'turn':{**turn_space, 'inhibit_reason':turn_reason},
                                'forward_brake_margin_m':float(self.loco['brake_margin_m']),
                                'meaning':'sensor preflight only; execution rechecks, no destination claim'}
        if self._policy_error:
            state["policy_error"] = self._policy_error
        images = []
        for name in self.sensors:
            try:
                camera = self._cam_map.get(name) or name
                if callable(getattr(self.bus, 'sensor_frame', None)):
                    data, mime, source = self.bus.sensor_frame(camera)
                else:
                    data, mime = self.bus.sensor(camera)
                    source = {}
                norm_mime = str(mime or "").split(";", 1)[0].strip().lower()
                raw = bytes(data)
                if norm_mime in ("image/jpeg", "image/jpg") or raw.startswith(b"\xff\xd8\xff"):
                    data = raw
                elif norm_mime == "image/png" or raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    data = raw
                elif norm_mime.startswith("image/"):
                    from PIL import Image
                    im = Image.open(io.BytesIO(raw)).convert("RGB")
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=int(self.spec.get("jpeg_quality", 85)))
                    data = buf.getvalue()
                else:
                    raise ValueError('camera did not return a supported image')
                images.append((name, data))
                state.setdefault('image_frames', {})[name] = {
                    **source, 'source_metadata_available': bool(source),
                    'image_sha256': hashlib.sha256(data).hexdigest()}
            except Exception as e:      # a missing camera is reported, never faked
                state.setdefault("sensor_errors", {})[name] = f"{type(e).__name__}: {e}"
        if self._heading_reference is not reference:
            state['heading_deg'] = None
            state['heading_reference'].update(valid=False, reason='reference_changed_during_capture')
        elif not heading_valid:
            state['heading_reference']['reason'] = 'missing_or_invalid_heading_sample'
        return state, images

    def invoke(self, name: str, *, _progress=None, **args) -> dict:
        L = self.loco
        if self._held:
            why = "it fell" if self._hold_reason == HOLD_FALLEN else "the operator pressed the emergency stop"
            return {"ok": False, "message": (f"the body is holding its pose because {why}; it will not move "
                                             f"until the operator releases it"
                                             + (" (reset the world first)" if self._hold_reason == HOLD_FALLEN else "")),
                    "data": {"reason": REASON_HELD, "held": True, "hold_reason": self._hold_reason}}
        if getattr(self, '_balance', None) is not None and self._balance.status()['error']:
            return {'ok': False, 'message': 'Standing feedback is unavailable; inspect Runtime status',
                    'data': {'executed': False, 'reason': 'standing_feedback_unavailable'}}
        if name == "move_forward":
            meters = float(args.get("meters", L["default_move_m"]))
            if not math.isfinite(meters) or meters <= 0:
                return {"ok": False, "message": "meters must be finite and positive"}
            if meters < float(L.get('min_move_m', 0)):
                return {'ok':False, 'message':'Requested distance is below the qualified motion scale',
                        'data':{'requested_m':meters, 'minimum_m':float(L['min_move_m']), 'executed':False}}
            capped = min(meters, float(L["max_move_m"]))
            note = "" if capped == meters else f" (you asked for {meters:g} m; at most {L['max_move_m']:g} m per call)"
            res = self.runner.run(name, lambda p, a: self._move_forward(capped, p, a), _progress)
        elif name in ("turn_left", "turn_right"):
            degrees = float(args.get("degrees", L["default_turn_deg"]))
            if not math.isfinite(degrees) or degrees <= 0:
                return {"ok": False, "message": "degrees must be finite and positive"}
            capped = min(degrees, float(L["max_turn_deg"]))
            note = "" if capped == degrees else f" (you asked for {degrees:g}°; at most {L['max_turn_deg']:g}° per call)"
            sign = 1 if name == "turn_left" else -1
            res = self.runner.run(name, lambda p, a: self._turn(capped, sign, p, a), _progress)
        else:
            return {"ok": False, "message": f"no tool named {name!r}"}
        if note and "message" in res:
            res["message"] += note
        self._last = res.get("message", "")
        return res

    def status(self) -> dict:
        """The operator's view (HTTP /status on the body node): bus state, command, policy health."""
        st = self._state
        with self._cmd_lock:
            cmd = self._cmd.tolist()
        stream_lock = getattr(self, "_stream_lock", None)
        stream_active = False
        stream_settling = False
        if stream_lock is not None:
            with stream_lock:
                stream_active = self._stream_active
                stream_settling = self._stream_settling
        return {"policy": self.policy.name, "pd_mode": self.pd_mode, "command": cmd,
                "running_skill": self.runner.running or ("stream_velocity" if (stream_active or stream_settling) else ""),
                "last_action": self._last,
                "motion_phase": getattr(self, "_motion_phase", "idle"),
                "stop_evidence": self._stop_snapshot(),
                "standing_balance": self._balance.status() if getattr(self, '_balance', None) else None,
                "held": self._held, "hold_reason": self._hold_reason,
                "hold_pending": self._hold_pending is not None,
                "sim_dead": self._sim_dead, "policy_error": self._policy_error,
                "front_extent_m": round(self.front_extent_m, 3), "brake_stop_m": round(self.brake_stop_m, 3),
                "state": None if st is None else {"t": round(st.t, 3), "odom_xy": st.odom_xy,
                                                  "odom_yaw_deg": round(math.degrees(st.odom_yaw), 1),
                                                  "base_height": round(st.base_height, 3),
                                                  "tilt_deg": round(math.degrees(self._tilt(st)), 1),
                                                  "fallen": self._fallen(st)}}

    def execution_status(self) -> dict:
        stream_lock = getattr(self, "_stream_lock", None)
        streaming = False
        exec_id = ""
        if stream_lock is not None:
            with stream_lock:
                streaming = bool(self._stream_active or self._stream_settling)
                exec_id = self._stream_exec_id
        running_skill = self.runner.running
        return {
            "running": bool(running_skill or streaming),
            "execution": running_skill or ("stream_velocity" if streaming else ""),
            "execution_id": exec_id if streaming else "",
            "motion_phase": getattr(self, "_motion_phase", "idle"),
        }

    def cancel_current(self, reason: str = "cancelled") -> dict:
        try:
            st = self._state or self.bus.read()
        except Exception:
            st = self._state
        if self._sim_dead or (st is not None and self._fallen(st)):
            self._stop_stream_immediately(reason=reason, settling=False)
            self.runner.stop.request()
            hold_reason = HOLD_FALLEN if (st is not None and self._fallen(st)) else reason
            res = self._hold(hold_reason, st)
            return {**res, "accepted": True, "dispatch_revoked": True, "stop_evidence": self._stop_snapshot()}
        if self._held:
            ev = self._stop_snapshot()
            return {
                "ok": bool(ev.get("stop_confirmed")),
                "accepted": True,
                "dispatch_revoked": True,
                "held": True,
                "stop_confirmed": bool(ev.get("stop_confirmed")),
                "stop_state": ev.get("stop_state", "stopped"),
                "stop_evidence": ev,
            }
        self._preempt_requested = False
        self._stop_stream_immediately(reason=reason, settling=True)
        self.runner.stop.request()
        self._set_command(0.0, 0.0, 0.0)
        wall_limit = time.perf_counter() + float(
            self.loco.get("motion_settle_s", self.loco["hold_settle_s"])
        ) + float(self.loco["sim_dead_wall_s"])
        while self.runner.running and time.perf_counter() < wall_limit:
            time.sleep(float(self.loco["poll_s"]))
        settled, st = self._settle_motion()
        with self._stream_lock:
            self._stream_settling = False
            self._stream_settling_started_t = None
            self._motion_phase = "settled" if settled else "idle"
        if st is not None and self._fallen(st):
            res = self._hold(HOLD_FALLEN, st)
            return {**res, "accepted": True, "dispatch_revoked": True, "stop_evidence": self._stop_snapshot()}
        ev = self._stop_snapshot()
        return {
            "ok": bool(settled),
            "accepted": True,
            "dispatch_revoked": True,
            "held": self._held,
            "stop_confirmed": bool(settled),
            "stop_state": "stopped" if settled else "stop_unconfirmed",
            "stop_evidence": ev,
        }

    def preempt(self, *, mode: str = "early_stop", reason: str = "preempt") -> dict:
        if mode not in ("early_stop", "retarget"):
            return {"ok": False, "message": "Unsupported preempt mode"}
        st = self._state
        if self._held or self._sim_dead or (st is not None and self._fallen(st)):
            fallen = bool(st is not None and self._fallen(st))
            return {
                "ok": False,
                "safety_breach": True,
                "held": self._held,
                "fallen": fallen,
                "reason": REASON_FALLEN if fallen else REASON_HELD,
            }
        self._preempt_requested = True
        with self._stream_lock:
            self._motion_phase = "decelerating"
        if self.runner.running:
            self.runner.stop.request()
            self._set_command(0.0, 0.0, 0.0)
            wall_limit = time.perf_counter() + float(
                self.loco.get("motion_settle_s", self.loco["hold_settle_s"])
            ) + float(self.loco["sim_dead_wall_s"])
            while self.runner.running and time.perf_counter() < wall_limit:
                time.sleep(float(self.loco["poll_s"]))
            st = self._state or self.bus.read()
            settled = (
                not self._fallen(st)
                and bool(self._stop_snapshot().get("stop_confirmed"))
                and self._standing_ready()
            )
            if not settled and not self._fallen(st):
                settled, st = self._settle_motion()
        else:
            self._stop_stream_immediately(reason=REASON_EARLY_STOP, settling=True)
            self._set_command(0.0, 0.0, 0.0)
            settled, st = self._settle_motion()
        with self._stream_lock:
            self._stream_settling = False
            self._stream_settling_started_t = None
            self._motion_phase = "settled" if settled else "idle"
            self._preempt_requested = False
        if st is not None and self._fallen(st):
            return {
                "ok": False,
                "safety_breach": True,
                "fallen": True,
                "reason": REASON_FALLEN,
                "stop_confirmed": False,
                "stop_evidence": self._stop_snapshot(),
            }
        return {
            "ok": bool(settled),
            "mode": mode,
            "held": self._held,
            "fallen": False,
            "stop_confirmed": bool(settled),
            "stop_state": "stopped" if settled else "stop_unconfirmed",
            "stop_evidence": self._stop_snapshot(),
            "motion_phase": self._motion_phase,
            "message": f"Preempted ({mode})",
        }

    def stream_jpeg(self) -> bytes | None:
        if not self.sensors:
            return None
        return self.sensor_jpeg(self.sensors[0])

    def sensor_jpeg(self, name: str) -> bytes | None:
        if name not in self._cam_map:
            return None
        try:
            camera = self._cam_map.get(name) or name
            data, mime = self.bus.sensor(camera)
            raw = bytes(data)
            norm_mime = str(mime or "").split(";", 1)[0].strip().lower()
            if norm_mime in ("image/jpeg", "image/jpg") or raw.startswith(b"\xff\xd8\xff"):
                return raw
            from nerv_runtime_sdk.node import jpeg_from_png
            return jpeg_from_png(raw)
        except Exception:
            return None

    def sensor_names(self) -> list[str]:
        return list(self.sensors)

    def config_options(self) -> list[dict]:
        return []

    def set_option(self, key: str, value: str) -> dict:
        return {"ok": False, "message": f"no option named {key!r}"}

    def close(self) -> None:
        self._running = False
        if getattr(self, '_balance', None) is not None:
            self._balance.close()
        if self._thread.is_alive():
            self._thread.join(timeout=2)
        try:
            self.bus.close()
        except Exception:
            pass


class HumanoidBody(VelocityPolicyBody):
    """Biped specialization; its registry supplies physical limits and clearance."""

    family = "humanoid"

    def tools(self) -> list[dict]:
        L = self.loco
        vx_lo, vx_hi = self.policy.cmd_ranges.get("vx", (-0.5, 1.0))
        vy_lo, vy_hi = self.policy.cmd_ranges.get("vy", (-0.3, 0.3))
        wz_lo, wz_hi = self.policy.cmd_ranges.get("wz", (-0.8, 0.8))
        return super().tools() + [
            {
                "name": "stream_velocity",
                "kind": KIND_SKILL,
                "description": (
                    "Stream bounded continuous base velocity commands (vx, vy, wz) within the ONNX "
                    "gait envelope with slew-rate clamping, clearance braking, and standing-balance switchback."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "vx": {
                            "type": "number",
                            "minimum": float(vx_lo),
                            "maximum": float(vx_hi),
                            "default": 0.0,
                            "description": "forward/backward base velocity, m/s",
                        },
                        "vy": {
                            "type": "number",
                            "minimum": float(vy_lo),
                            "maximum": float(vy_hi),
                            "default": 0.0,
                            "description": "lateral base velocity (+left), m/s",
                        },
                        "wz": {
                            "type": "number",
                            "minimum": float(wz_lo),
                            "maximum": float(wz_hi),
                            "default": 0.0,
                            "description": "yaw rate (+CCW), rad/s",
                        },
                        "duration_s": {
                            "type": "number",
                            "minimum": 0.05,
                            "maximum": float(L.get("max_stream_duration_s", 10.0)),
                            "default": 1.0,
                            "description": "bounded stream duration when invoked as a discrete skill, sim s",
                        },
                    },
                    "required": [],
                },
            }
        ]

    def setpoint(
        self,
        *,
        execution_id: str = "",
        seq: int = 0,
        ttl_ms: float = 0.0,
        target: dict | None = None,
        latest_frame_seq: int | None = None,
    ) -> dict:
        if not isinstance(target, dict):
            return {"ok": False, "message": "target must be an object"}
        try:
            vx = float(target.get("vx", 0.0))
            vy = float(target.get("vy", 0.0))
            wz = float(target.get("wz", 0.0))
        except (TypeError, ValueError):
            return {"ok": False, "message": "velocity target fields must be numbers"}
        if not all(math.isfinite(v) for v in (vx, vy, wz)):
            return {"ok": False, "message": "velocity target must be finite"}
        if self._held:
            return {"ok": False, "held": True, "reason": REASON_HELD, "message": "the body is held"}
        if self._sim_dead:
            return {"ok": False, "reason": REASON_SIM_DEAD, "message": "simulation clock is stalled"}
        if getattr(self, "_balance", None) is not None and self._balance.status()["error"]:
            return {"ok": False, "reason": "standing_feedback_unavailable", "message": "Standing feedback is unavailable"}
        try:
            st = self._state or self.bus.read()
        except Exception as error:
            return {"ok": False, "reason": REASON_CLEARANCE, "message": str(error)}
        if self._fallen(st):
            return {"ok": False, "fallen": True, "reason": REASON_FALLEN, "message": "the body has fallen"}
        if self.runner.running and self.runner.running != "stream_velocity":
            return {"ok": False, "message": f"another skill ({self.runner.running}) is still running"}

        vx_c, vy_c, wz_c = self._clip_stream_target(vx, vy, wz)
        any_nonzero = vx_c != 0.0 or vy_c != 0.0 or wz_c != 0.0
        if any_nonzero:
            reason, clearance = self._stream_clearance_check(vx_c, vy_c, wz_c)
            if reason is not None:
                with self._stream_lock:
                    was_active = self._stream_active
                if was_active:
                    self._stop_stream_immediately(reason=reason, clearance=clearance, settling=True)
                return {
                    "ok": False,
                    "reason": reason,
                    "braked": reason == REASON_BRAKED,
                    "motion_clearance": clearance,
                    "message": f"stream_velocity inhibited: {reason}",
                }

        eff_ttl_ms = float(ttl_ms) if ttl_ms and ttl_ms > 0 else float(self.loco.get("stream_deadman_ms", 400.0))
        deadline_mono = time.monotonic() + eff_ttl_ms / 1000.0
        with self._stream_lock:
            if not self._stream_active:
                with self._cmd_lock:
                    self._stream_smooth_cmd = [float(self._cmd[0]), float(self._cmd[1]), float(self._cmd[2])]
                self._stream_next_scan = st.t + self._clearance_period
                self._preempt_requested = False
            self._stream_active = True
            self._stream_settling = False
            self._stream_settling_started_t = None
            self._stream_exec_id = str(execution_id or "stream_velocity")
            self._stream_target = (vx_c, vy_c, wz_c)
            self._stream_deadline_mono = deadline_mono
            self._stream_stop_reason = ""
            self._stream_braked = False
            with self._cmd_lock:
                cmd_nonzero = any(abs(float(v)) > 1e-6 for v in self._cmd)
            smooth_nonzero = any(abs(float(v)) > 1e-6 for v in self._stream_smooth_cmd)
            if any_nonzero:
                self._motion_phase = "moving"
            elif smooth_nonzero or cmd_nonzero:
                self._motion_phase = "decelerating"
            else:
                self._motion_phase = "idle"

        return {
            "ok": True,
            "execution_id": self._stream_exec_id,
            "seq": seq,
            "ttl_ms": eff_ttl_ms,
            "latest_frame_seq": latest_frame_seq,
            "clamped_target": {"vx": vx_c, "vy": vy_c, "wz": wz_c},
        }

    def _run_stream_skill(
        self,
        vx: float,
        vy: float,
        wz: float,
        duration_s: float,
        progress,
        should_abort,
    ) -> dict:
        L = self.loco
        self._preempt_requested = False
        self._motion_phase = "moving"
        st = self.bus.read()
        x0, y0 = (st.odom_xy + [0.0, 0.0])[:2]
        yaw0 = st.odom_yaw
        prev_yaw, acc_yaw = yaw0, 0.0
        t_start = st.t
        t_end = t_start + duration_s
        reason = REASON_BUDGET
        clearance: dict = {}
        wd_sim, wd_wall = st.t, time.perf_counter()

        safety_reason, clearance = self._stream_clearance_check(vx, vy, wz)
        if safety_reason is None and not should_abort():
            with self._stream_lock:
                with self._cmd_lock:
                    self._stream_smooth_cmd = [float(self._cmd[0]), float(self._cmd[1]), float(self._cmd[2])]
                self._stream_active = True
                self._stream_settling = False
                self._stream_settling_started_t = None
                self._stream_exec_id = "invoke:stream_velocity"
                self._stream_target = (vx, vy, wz)
                self._stream_deadline_mono = None
                self._stream_next_scan = st.t + self._clearance_period
                self._stream_stop_reason = ""
                self._stream_clearance = clearance
                self._stream_braked = False
        else:
            reason = (
                REASON_EARLY_STOP
                if getattr(self, "_preempt_requested", False)
                else (REASON_STOPPED if should_abort() else (safety_reason or REASON_STOPPED))
            )

        try:
            if safety_reason is None and not should_abort():
                progress(float(L["progress_start"]), f"streaming velocity ({vx:.2f}, {vy:.2f}, {wz:.2f})")
                while True:
                    st = self.bus.read()
                    if st.t >= t_end:
                        reason = REASON_REACHED
                        break
                    if st.t > wd_sim:
                        wd_sim, wd_wall = st.t, time.perf_counter()
                    elif time.perf_counter() - wd_wall > float(L["sim_dead_wall_s"]):
                        reason = REASON_SIM_DEAD
                        break
                    if should_abort():
                        reason = REASON_EARLY_STOP if getattr(self, "_preempt_requested", False) else REASON_STOPPED
                        break
                    if self._fallen(st):
                        reason = REASON_FALLEN
                        break
                    with self._stream_lock:
                        still_active = self._stream_active
                        stop_reason = self._stream_stop_reason
                        stream_clr = dict(self._stream_clearance)
                    if not still_active:
                        reason = stop_reason or REASON_BRAKED
                        if stream_clr:
                            clearance = stream_clr
                        break
                    acc_yaw += _wrap(st.odom_yaw - prev_yaw)
                    prev_yaw = st.odom_yaw
                    if progress and duration_s > 0:
                        frac = (st.t - t_start) / duration_s
                        progress(min(0.99, max(float(L["progress_start"]), frac)), f"{st.t - t_start:.2f}/{duration_s:.2f} s")
                    time.sleep(float(L["poll_s"]))
        finally:
            self._motion_phase = "decelerating"
            if progress:
                progress(1.0, "motion_phase=decelerating")
            self._stop_stream_immediately(reason=reason, settling=True)

        braking_start = self.bus.read()
        settled, st = self._settle_motion()
        with self._stream_lock:
            self._stream_settling = False
            self._stream_settling_started_t = None
            self._motion_phase = "settled" if settled else "idle"
            self._preempt_requested = False
        x1, y1 = (st.odom_xy + [0.0, 0.0])[:2]
        acc_yaw += _wrap(st.odom_yaw - prev_yaw)
        data = {
            "moved_m": round(math.hypot(x1 - x0, y1 - y0), 3),
            "turned_deg": round(math.degrees(acc_yaw), 1),
            "forward_m": round((x1 - x0) * math.cos(yaw0) + (y1 - y0) * math.sin(yaw0), 3),
            "lateral_m": round(-(x1 - x0) * math.sin(yaw0) + (y1 - y0) * math.cos(yaw0), 3),
            "stop_state": "stopped" if settled else "stop_unconfirmed",
            "execution_status": "completed" if reason == REASON_REACHED and settled else "interrupted",
            "motion_phase": self._motion_phase,
            "fallen": self._fallen(st),
            "reason": reason,
            "stop_confirmed": settled,
            "braking_m": round(math.hypot(x1 - braking_start.odom_xy[0], y1 - braking_start.odom_xy[1]), 3),
            "motion_clearance": clearance,
            "braked": reason == REASON_BRAKED,
            "sim_time": round(st.t, 3),
            "command": {"vx": vx, "vy": vy, "wz": wz},
        }
        if not settled:
            return {"ok": False, "message": "Stream ended; stable stop is unconfirmed", "data": data}
        if data["fallen"]:
            return {"ok": False, "message": "fell while streaming velocity", "data": data}
        if reason == REASON_EARLY_STOP:
            return {"ok": True, "message": f"preempted (early_stop) after {data['moved_m']:.2f} m",
                    "data": {**data, "preempted": True}}
        if reason == REASON_STOPPED:
            return {"ok": False, "message": f"stopped by the operator after {data['moved_m']:.2f} m", "data": data}
        if reason == REASON_BRAKED:
            return {"ok": False, "message": f"braked for clearance after {data['moved_m']:.2f} m", "data": data}
        if reason in (REASON_CLEARANCE, "scene_test_active", REASON_SIM_DEAD):
            return {"ok": False, "message": f"stream_velocity interrupted: {reason}", "data": data}
        return {"ok": True, "message": f"streamed velocity ({vx:.2f}, {vy:.2f}, {wz:.2f}) for {duration_s:.2f} s",
                "data": data}

    def invoke(self, name: str, *, _progress=None, **args) -> dict:
        if name != "stream_velocity":
            return super().invoke(name, _progress=_progress, **args)
        L = self.loco
        if self._held:
            why = "it fell" if self._hold_reason == HOLD_FALLEN else "the operator pressed the emergency stop"
            return {
                "ok": False,
                "message": (
                    f"the body is holding its pose because {why}; it will not move "
                    f"until the operator releases it"
                    + (" (reset the world first)" if self._hold_reason == HOLD_FALLEN else "")
                ),
                "data": {"reason": REASON_HELD, "held": True, "hold_reason": self._hold_reason},
            }
        if getattr(self, "_balance", None) is not None and self._balance.status()["error"]:
            return {
                "ok": False,
                "message": "Standing feedback is unavailable; inspect Runtime status",
                "data": {"executed": False, "reason": "standing_feedback_unavailable"},
            }
        try:
            vx = float(args.get("vx", 0.0))
            vy = float(args.get("vy", 0.0))
            wz = float(args.get("wz", 0.0))
            duration_s = float(args.get("duration_s", 1.0))
        except (TypeError, ValueError):
            return {"ok": False, "message": "stream_velocity arguments must be numbers"}
        if not all(math.isfinite(v) for v in (vx, vy, wz, duration_s)) or duration_s <= 0:
            return {"ok": False, "message": "velocity must be finite and duration_s must be finite and positive"}
        vx_c, vy_c, wz_c = self._clip_stream_target(vx, vy, wz)
        max_dur = float(L.get("max_stream_duration_s", 10.0))
        capped_dur = min(duration_s, max_dur)
        res = self.runner.run(
            name,
            lambda p, a: self._run_stream_skill(vx_c, vy_c, wz_c, capped_dur, p, a),
            _progress,
        )
        self._last = res.get("message", "")
        return res
