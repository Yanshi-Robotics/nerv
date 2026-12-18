"""The arm family: a position-controlled arm with a gripper.

Primitives (write a target, interpolate, settle, report measured joints):
  move_joints(targets, duration_s)   absolute targets in degrees, any subset of joints
  nudge(joint, delta_deg)            one joint, relative
  set_gripper(percent)               0 = closed … 100 = open
  move_pose(x_m, y_m, z_m, ...)      base-frame Cartesian target via DLS IK (sim)
  move_delta(dx_m, dy_m, dz_m, ...)  base-frame Cartesian delta via DLS IK (sim)
  stream_joints(...)                 continuous 50 Hz joint setpoint servo (sim)
  stream_pose(...)                   continuous 50 Hz base-frame pose/delta servo (sim)
Read tools:
  read_joints()                      current joint angles (deg) and gripper opening (%)
  deproject_pixel(camera, u, v)      live 32FC1 depth pixel -> base-frame 3D point
  fk_reachability_mask(camera, ...)  base-frame workspace envelope + image reachability mask

Units on the bus are radians for every joint, gripper included; degrees and percent are the
brain-facing units. Limits come from the bus at spawn (MJCF ranges / calibration).
"""
from __future__ import annotations

import math
import os
import threading
import time
from typing import Any, Mapping

import httpx
import numpy as np

from ...nerve.body import KIND_PRIMITIVE, KIND_READ
from ...nerve.world import PD_POSITION_ACTUATOR, ActuatorSpec, BusCommand, MotorBus
from ..arm_ik import (
    arm_kinematics_for,
    fk_reachability_mask as sdk_fk_reachability_mask,
    pinhole_deproject_pixel,
    quat_wxyz_to_matrix,
    solve_arm_delta,
    solve_arm_pose,
)
from ..node import jpeg_from_png
from ..skills import SkillRunner
from ..workspace_calibration import _check_no_world_leakage, camera_transform_base_from_camera

DEG = math.pi / 180.0


def build(spec: dict, bus: MotorBus, runner: SkillRunner):
    return ArmBody(spec, bus, runner)


def _is_real_number(val: Any) -> bool:
    if isinstance(val, (bool, np.bool_)):
        return False
    if not isinstance(val, (int, float, np.integer, np.floating)):
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError, OverflowError):
        return False


def _rpy_deg_to_matrix(rpy_deg: Any) -> np.ndarray:
    if isinstance(rpy_deg, (str, bytes)) or not hasattr(rpy_deg, "__len__") or len(rpy_deg) != 3:
        raise ValueError("rpy_deg must be a 3-element sequence [roll, pitch, yaw]")
    if any(not _is_real_number(v) for v in rpy_deg):
        raise ValueError("rpy_deg values must be finite numbers")
    vals = [float(v) for v in rpy_deg]
    r, p, y = (v * DEG for v in vals)
    cr, sr = math.cos(r), math.sin(r)
    cp, sp = math.cos(p), math.sin(p)
    cy, sy = math.cos(y), math.sin(y)
    rx = np.array([[1.0, 0.0, 0.0], [0.0, cr, -sr], [0.0, sr, cr]], dtype=np.float64)
    ry = np.array([[cp, 0.0, sp], [0.0, 1.0, 0.0], [-sp, 0.0, cp]], dtype=np.float64)
    rz = np.array([[cy, -sy, 0.0], [sy, cy, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    return rz @ ry @ rx


def _parse_target_rotation(args: Mapping[str, Any]) -> np.ndarray | None:
    has_q = args.get("quat_wxyz") is not None
    has_rpy = args.get("rpy_deg") is not None
    if has_q and has_rpy:
        raise ValueError("specify either quat_wxyz or rpy_deg, not both")
    if has_q:
        raw_q = args["quat_wxyz"]
        if isinstance(raw_q, (str, bytes)) or not hasattr(raw_q, "__len__") or len(raw_q) != 4:
            raise ValueError("quat_wxyz must be a 4-element sequence [w, x, y, z]")
        if any(not _is_real_number(v) for v in raw_q):
            raise ValueError("quat_wxyz elements must be finite numbers")
        q = np.array([float(v) for v in raw_q], dtype=np.float64)
        if not np.isfinite(q).all() or float(np.linalg.norm(q)) <= 1e-8:
            raise ValueError("quat_wxyz must be a finite non-zero quaternion")
        return quat_wxyz_to_matrix(q)
    if has_rpy:
        return _rpy_deg_to_matrix(args["rpy_deg"])
    return None


class ArmBody:
    family = "arm"

    def __init__(self, spec: dict, bus: MotorBus, runner: SkillRunner) -> None:
        self.name = spec["name"]
        self.version = str(spec.get("version", "0"))
        self.spec = spec
        self.bus = bus
        self.runner = runner
        act = spec.get("actuators") or {}
        self.joints: list[str] = list(act.get("joints") or [])
        self.gripper: str = act.get("gripper", "gripper")
        self.rate_hz = float(act.get("rate_hz", 50))
        self.max_step_deg = float(act.get("max_step_deg", 30))
        self.min_duration_s = float(act.get("min_duration_s", 0.3))
        self.max_duration_s = float(act.get("max_duration_s", 10))
        self.default_duration_s = float(act.get("default_duration_s", 2.0))
        self.settle_tol_deg = float(act.get("settle_tol_deg", 2.0))
        self.sensors = [s["name"] if isinstance(s, dict) else str(s) for s in spec.get("sensors", [])]
        self._cam_map = {
            (s["name"] if isinstance(s, dict) else str(s)): (s.get("camera", "") if isinstance(s, dict) else "")
            for s in spec.get("sensors", [])
        }
        self._lock = threading.Lock()
        self._camera_lock = threading.Lock()
        self._last = "nothing yet"
        self._held = False          # emergency stop: the arm keeps its pose until released
        info = bus.spawn(ActuatorSpec(joint_names=self.joints, pd_mode=act.get("pd_mode", PD_POSITION_ACTUATOR)))
        self.joints = list(info.get("joint_names") or self.joints)
        self.limits: dict[str, tuple[float, float]] = {}
        for jn, lim in zip(self.joints, info.get("joint_limits") or []):
            self.limits[jn] = (float(lim[0]), float(lim[1]))
        if not self.joints:
            raise RuntimeError("the bus reported no joints for this arm")
        self._ensure_state()

    def _ensure_state(self) -> None:
        """Lazily initialize state for tests that construct ArmBody via __new__."""
        if not hasattr(self, "name"):
            self.name = "arm"
        if not hasattr(self, "version"):
            self.version = "0"
        if not hasattr(self, "spec"):
            self.spec = {}
        if not hasattr(self, "joints"):
            self.joints = []
        if not hasattr(self, "gripper"):
            self.gripper = "gripper"
        if not hasattr(self, "rate_hz"):
            self.rate_hz = 50.0
        if not hasattr(self, "max_step_deg"):
            self.max_step_deg = 30.0
        if not hasattr(self, "min_duration_s"):
            self.min_duration_s = 0.3
        if not hasattr(self, "max_duration_s"):
            self.max_duration_s = 10.0
        if not hasattr(self, "default_duration_s"):
            self.default_duration_s = 2.0
        if not hasattr(self, "settle_tol_deg"):
            self.settle_tol_deg = 2.0
        if not hasattr(self, "limits"):
            self.limits = {}
        if not hasattr(self, "sensors"):
            self.sensors = []
        if not hasattr(self, "_cam_map"):
            self._cam_map = {}
        if not hasattr(self, "_last"):
            self._last = "nothing yet"
        if not hasattr(self, "_held"):
            self._held = False
        if not hasattr(self, "_lock"):
            self._lock = threading.Lock()
        if not hasattr(self, "_camera_lock"):
            self._camera_lock = threading.Lock()
        if not hasattr(self, "_setpoint_lock"):
            self._setpoint_lock = threading.RLock()
        if not hasattr(self, "_sp_wake"):
            self._sp_wake = threading.Event()
        if not hasattr(self, "_sp_stop"):
            self._sp_stop = threading.Event()
        if not hasattr(self, "_preempt_requested"):
            self._preempt_requested = threading.Event()
        if not hasattr(self, "_sp_active"):
            self._sp_active = False
        if not hasattr(self, "_sp_exec_id"):
            self._sp_exec_id = ""
        if not hasattr(self, "_sp_exec_name"):
            self._sp_exec_name = ""
        if not hasattr(self, "_sp_goal_rad"):
            self._sp_goal_rad = None
        if not hasattr(self, "_sp_deadline"):
            self._sp_deadline = 0.0
        if not hasattr(self, "_sp_seq_by_exec"):
            self._sp_seq_by_exec = {}
        if not hasattr(self, "_sp_thread"):
            self._sp_thread = None
        if not hasattr(self, "_sp_epoch"):
            self._sp_epoch = 0
        if not hasattr(self, "_stopping_or_preempting"):
            self._stopping_or_preempting = 0
        if not hasattr(self, "_motion_phase"):
            self._motion_phase = "idle"
        if not hasattr(self, "_stop_evidence"):
            self._stop_evidence = {
                "stop_confirmed": False,
                "stop_state": "stop_unconfirmed",
                "basis": "measured_joint_velocity",
            }
        if not hasattr(self, "_active_progress_cb"):
            self._active_progress_cb = None
        act = (self.spec.get("actuators") or {}) if isinstance(self.spec, dict) else {}
        if not hasattr(self, "_stream_max_vel_deg_s"):
            self._stream_max_vel_deg_s = float(act.get("stream_max_vel_deg_s", 120.0))
        if not hasattr(self, "_stop_vel_tol_rad_s"):
            self._stop_vel_tol_rad_s = float(act.get("stop_vel_tol_rad_s", 0.08))
        if not hasattr(self, "_arm_joints"):
            self._arm_joints = [j for j in self.joints if j != self.gripper]
        if not hasattr(self, "_kin"):
            hint = self.name if ("so101" in self.name.lower() or "lekiwi" in self.name.lower()) else self._arm_joints
            self._kin = arm_kinematics_for(hint)
        if not hasattr(self, "_assets_root"):
            self._assets_root = str((self.spec or {}).get("_simulation_assets_root") or "").strip() or None
        if not hasattr(self, "_world_url"):
            self._world_url = str(
                (self.spec or {}).get("world_url")
                or (self.spec or {}).get("_world_url")
                or os.environ.get("NERV_WORLD_HTTP_URL", "")
            ).strip().rstrip("/")
        if not hasattr(self, "_calibration"):
            cal = (self.spec or {}).get("calibration") or (self.spec or {}).get("calibration_path")
            self._calibration = cal or (os.environ.get("NERV_CALIBRATION_PATH", "").strip() or None)
        if not hasattr(self, "_http"):
            self._http = None

    # -- helpers ----------------------------------------------------------------------------
    def _read(self):
        st = self.bus.read()
        if st is None:
            return None, {jn: 0.0 for jn in self.joints}
        return st, {jn: st.joint_pos[i] for i, jn in enumerate(self.joints)}

    def _clamp(self, jn: str, rad: float) -> float:
        lo, hi = self.limits.get(jn, (-math.inf, math.inf))
        return min(max(rad, lo), hi)

    def _gripper_pct(self, rad: float) -> float:
        lo, hi = self.limits.get(self.gripper, (0.0, 1.0))
        return 0.0 if hi == lo else 100.0 * (rad - lo) / (hi - lo)

    def _gripper_rad(self, pct: float) -> float:
        lo, hi = self.limits.get(self.gripper, (0.0, 1.0))
        return lo + (hi - lo) * min(max(pct, 0.0), 100.0) / 100.0

    def _control_dt(self) -> float:
        return 1.0 / max(1.0, float(getattr(self, "rate_hz", 50.0)))

    def _calibration_robot(self) -> str:
        prof = str((self.spec or {}).get("robot_profile") or "").strip()
        if prof:
            return prof
        low = str(self.name or "").lower()
        if "so101" in low:
            return "arm-lerobot-so101"
        if "lekiwi" in low:
            return "mobile-manipulator-lekiwi"
        if getattr(self._kin, "ROBOT_NAME", "") == "lekiwi":
            return "mobile-manipulator-lekiwi"
        return "arm-lerobot-so101"

    def _world_base_url(self) -> str:
        self._ensure_state()
        return str(self._world_url or os.environ.get("NERV_WORLD_HTTP_URL", "")).strip().rstrip("/")

    def _get_http(self) -> httpx.Client:
        self._ensure_state()
        if self._http is None:
            self._http = httpx.Client(timeout=5.0, trust_env=False)
        return self._http

    def _canonical_camera(self, camera: str) -> str:
        raw = str(camera or "").strip()
        if not raw:
            raise ValueError("camera name is required")
        cand = raw if raw.startswith("camera:") else f"camera:{raw}"
        sensors = list(getattr(self, "sensors", []) or [])
        if sensors:
            if raw in sensors:
                return raw
            if cand in sensors:
                return cand
            bare = raw.removeprefix("camera:")
            if bare in sensors:
                return bare
            raise KeyError(f"unknown camera {camera!r}; available: {sensors}")
        return cand

    def _fetch_depth(self, cam_name: str) -> tuple[np.ndarray, dict[str, Any]]:
        base_url = self._world_base_url()
        if not base_url:
            raise RuntimeError("world HTTP URL is not configured (NERV_WORLD_HTTP_URL)")
        resp = self._get_http().get(f"{base_url}/sensors/{cam_name}/depth", params={"format": "raw"})
        if resp.status_code != 200:
            raise RuntimeError(f"depth request failed ({resp.status_code}): {resp.text[:200]}")
        encoding = str(resp.headers.get("X-Depth-Encoding") or "").strip()
        if encoding != "32FC1":
            raise RuntimeError(f"unsupported depth encoding {encoding!r}")
        width = int(resp.headers["X-Image-Width"])
        height = int(resp.headers["X-Image-Height"])
        fovy_deg = float(resp.headers["X-Camera-Fovy-Deg"])
        timestamp_s = float(resp.headers.get("X-Timestamp-S", 0.0))
        expected_bytes = width * height * 4
        if len(resp.content) != expected_bytes:
            raise RuntimeError(f"depth buffer length {len(resp.content)} != expected {expected_bytes}")
        depth = np.frombuffer(resp.content, dtype="<f4").reshape((height, width))
        return depth, {
            "width": width,
            "height": height,
            "fovy_deg": fovy_deg,
            "timestamp_s": timestamp_s,
            "encoding": encoding,
        }

    def _measure_stop_evidence(self, st: Any, reason: str, *, active: bool = False) -> dict[str, Any]:
        if active:
            return {
                "stop_confirmed": False,
                "stop_state": "moving",
                "basis": "measured_joint_velocity",
                "reason": reason,
            }
        if st is None or not getattr(st, "joint_vel", None):
            return {
                "stop_confirmed": False,
                "stop_state": "stop_unconfirmed",
                "basis": "measured_joint_velocity",
                "reason": reason,
            }
        try:
            vels = [abs(float(v)) for v in st.joint_vel]
        except (TypeError, ValueError):
            return {
                "stop_confirmed": False,
                "stop_state": "stop_unconfirmed",
                "basis": "measured_joint_velocity",
                "reason": reason,
            }
        if not vels or not all(math.isfinite(v) for v in vels):
            return {
                "stop_confirmed": False,
                "stop_state": "stop_unconfirmed",
                "basis": "measured_joint_velocity",
                "reason": reason,
            }
        max_vel = max(vels)
        tol = float(getattr(self, "_stop_vel_tol_rad_s", 0.08))
        confirmed = max_vel <= tol
        return {
            "stop_confirmed": bool(confirmed),
            "stop_state": "stopped" if confirmed else "stop_unconfirmed",
            "basis": "measured_joint_velocity",
            "max_abs_joint_vel_rad_s": round(max_vel, 5),
            "observed_sim_time": float(getattr(st, "t", 0.0)),
            "reason": reason,
        }

    def _halt_and_verify_stop(
        self,
        reason: str,
        *,
        wait_settle: bool = True,
        set_stop: bool = True,
        abort_event: threading.Event | None = None,
        owner_check: Any = None,
    ) -> dict[str, Any]:
        self._ensure_state()
        dt = self._control_dt()
        with self._setpoint_lock:
            if owner_check is not None and not owner_check():
                return dict(self._stop_evidence)
            if set_stop:
                self._sp_stop.set()
                self._sp_wake.set()
            self._sp_active = False
            self._sp_goal_rad = None
            sp_thread = self._sp_thread
        if sp_thread is not None and sp_thread.is_alive() and threading.current_thread() is not sp_thread:
            sp_thread.join(timeout=max(0.5, dt + 0.05))

        def _aborted() -> bool:
            if abort_event is not None and abort_event.is_set():
                return True
            if owner_check is not None:
                with self._setpoint_lock:
                    return not owner_check()
            return False

        if _aborted():
            with self._setpoint_lock:
                return dict(self._stop_evidence)

        st, cur = self._read()
        hold_targets = [cur[jn] for jn in self.joints]
        with self._lock:
            if _aborted():
                with self._setpoint_lock:
                    return dict(self._stop_evidence)
            self.bus.write(BusCommand(targets=hold_targets))

        ev = self._measure_stop_evidence(st, reason)
        if wait_settle and st is not None and getattr(st, "joint_vel", None) and not ev["stop_confirmed"]:
            settle_window = min(0.25, max(dt, 5.0 * dt))
            poll_dt = min(0.002, dt * 0.25)
            deadline = time.monotonic() + settle_window
            while time.monotonic() < deadline:
                if _aborted():
                    break
                if abort_event is not None:
                    if abort_event.wait(timeout=poll_dt):
                        break
                else:
                    time.sleep(poll_dt)
                if _aborted():
                    break
                st, _ = self._read()
                ev = self._measure_stop_evidence(st, reason)
                if ev["stop_confirmed"] or st is None:
                    break

        with self._setpoint_lock:
            if owner_check is None or owner_check():
                self._stop_evidence = dict(ev)
            else:
                return dict(self._stop_evidence)
        return ev

    def _stop_standalone_setpoint_thread(self) -> bool:
        self._ensure_state()
        with self._setpoint_lock:
            self._sp_active = False
            self._sp_goal_rad = None
            self._sp_epoch += 1
            self._sp_stop.set()
            self._sp_wake.set()
            sp_thread = self._sp_thread
        if sp_thread is not None and sp_thread.is_alive() and threading.current_thread() is not sp_thread:
            sp_thread.join(timeout=max(0.5, self._control_dt() + 0.05))
        with self._setpoint_lock:
            alive = sp_thread is not None and sp_thread.is_alive() and threading.current_thread() is not sp_thread
            if self._sp_thread is sp_thread and not alive:
                self._sp_thread = None
            if self._motion_phase == "moving" and not getattr(self.runner, "running", ""):
                self._motion_phase = "idle"
            return not (self._sp_thread is not None and self._sp_thread.is_alive())

    def _interpolate(self, goal: dict[str, float], duration_s: float, _progress, should_abort) -> dict:
        """Move from current to goal (radians) over duration; write at rate; measure the end."""
        self._ensure_state()
        aborted = True
        st_end = None
        with self._setpoint_lock:
            self._sp_goal_rad = None
            self._active_progress_cb = _progress
            self._motion_phase = "moving"
            self._stop_evidence = {
                "stop_confirmed": False,
                "stop_state": "moving",
                "basis": "measured_joint_velocity",
                "reason": "move",
            }
        try:
            with self._lock:
                _, cur = self._read()
                start = dict(cur)
                n = max(1, int(duration_s * self.rate_hz))
                dt = self._control_dt()
                for k in range(1, n + 1):
                    if should_abort() or self._preempt_requested.is_set() or self._sp_stop.is_set():
                        break
                    a = k / n
                    targets = [start[jn] + a * (goal.get(jn, start[jn]) - start[jn]) for jn in self.joints]
                    self.bus.write(BusCommand(targets=targets))
                    if _progress and k % max(1, n // 10) == 0:
                        _progress(a, f"{int(a * 100)}%")
                    if self._sp_stop.wait(timeout=dt):
                        break
                aborted = bool(should_abort() or self._preempt_requested.is_set() or self._sp_stop.is_set())
                if not aborted:
                    time.sleep(min(0.5, 10 * dt))          # settle
                st_end, end = self._read()
        finally:
            with self._setpoint_lock:
                self._sp_goal_rad = None
                self._active_progress_cb = None
                if not (self._preempt_requested.is_set() or self._sp_stop.is_set()):
                    self._motion_phase = "idle"
                    self._stop_evidence = self._measure_stop_evidence(
                        st_end,
                        "aborted" if aborted else "complete",
                    )

        errs = {jn: abs(end[jn] - goal[jn]) / DEG for jn in goal}
        worst = max(errs.values()) if errs else 0.0
        measured = {jn: round(end[jn] / DEG, 1) for jn in self.joints if jn != self.gripper}
        ok = worst <= self.settle_tol_deg * 3
        return {
            "ok": ok,
            "measured_deg": measured,
            "gripper_percent": round(self._gripper_pct(end[self.gripper]), 1) if self.gripper in end else None,
            "max_error_deg": round(worst, 1),
            "aborted": aborted,
        }

    def _resolve_setpoint_target(
        self,
        target: Mapping[str, Any],
        q_ref: Mapping[str, float],
        q_cur: Mapping[str, float],
    ) -> tuple[bool, dict[str, float] | None, dict[str, Any]]:
        self._ensure_state()
        if not isinstance(target, Mapping) or not target:
            return False, None, {"ok": False, "reason": "empty_target", "message": "target must be a non-empty object"}

        goal = {jn: float(q_ref.get(jn, q_cur.get(jn, 0.0))) for jn in self.joints}
        arm_set = set(self._arm_joints)

        def _apply_gripper(val: Any) -> tuple[bool, str]:
            if not _is_real_number(val):
                return False, "gripper_percent must be a finite number"
            pct = float(val)
            if pct < 0.0 or pct > 100.0:
                return False, "gripper_percent must be in [0, 100]"
            if self.gripper in self.joints:
                goal[self.gripper] = self._clamp(self.gripper, self._gripper_rad(pct))
            return True, ""

        # 1. Pose or delta Cartesian setpoint
        if "pose" in target and target["pose"] is not None and not isinstance(target["pose"], Mapping):
            return False, None, {"ok": False, "reason": "invalid_pose", "message": "pose must be an object"}
        if "delta" in target and target["delta"] is not None and not isinstance(target["delta"], Mapping):
            return False, None, {"ok": False, "reason": "invalid_delta", "message": "delta must be an object"}

        pose_map: Mapping[str, Any] | None = None
        delta_map: Mapping[str, Any] | None = None
        if isinstance(target.get("pose"), Mapping):
            pose_map = target["pose"]
        elif any(k in target for k in ("x_m", "y_m", "z_m", "x", "y", "z")):
            pose_map = target
        if isinstance(target.get("delta"), Mapping):
            delta_map = target["delta"]
        elif any(k in target for k in ("dx_m", "dy_m", "dz_m", "dx", "dy", "dz")):
            delta_map = target

        if pose_map is not None and delta_map is not None:
            return False, None, {"ok": False, "reason": "ambiguous_target", "message": "specify pose or delta, not both"}

        if pose_map is not None or delta_map is not None:
            src = pose_map if pose_map is not None else delta_map
            assert src is not None
            has_joint_keys = (
                "joints" in target
                or "targets" in target
                or any(k in arm_set for k in target)
                or (src is not target and ("joints" in src or "targets" in src or any(k in arm_set for k in src)))
            )
            if has_joint_keys:
                return False, None, {
                    "ok": False,
                    "reason": "ambiguous_target",
                    "message": "specify Cartesian pose/delta or joint targets, not both",
                }
            frame = str(src.get("frame", target.get("frame", "base")))
            if frame != "base":
                return False, None, {
                    "ok": False,
                    "reason": "unsupported_frame",
                    "frame": frame,
                    "message": f"unsupported frame {frame!r}; only 'base' is supported",
                }
            try:
                rot_args = {
                    k: src.get(k, target.get(k))
                    for k in ("quat_wxyz", "rpy_deg")
                    if src.get(k, target.get(k)) is not None
                }
                target_rot = _parse_target_rotation(rot_args)
            except ValueError as exc:
                return False, None, {"ok": False, "reason": "invalid_orientation", "message": str(exc)}

            if len(self._arm_joints) != len(self._kin.LINKS):
                return False, None, {
                    "ok": False,
                    "reason": "kinematics_joint_mismatch",
                    "message": "arm joint count does not match kinematics model",
                }

            if pose_map is not None:
                xk = "x_m" if "x_m" in src else "x"
                yk = "y_m" if "y_m" in src else "y"
                zk = "z_m" if "z_m" in src else "z"
                if not all(k in src for k in (xk, yk, zk)):
                    return False, None, {"ok": False, "reason": "missing_pose_axes", "message": "pose requires x, y, z"}
                vx, vy, vz = src[xk], src[yk], src[zk]
                if not (_is_real_number(vx) and _is_real_number(vy) and _is_real_number(vz)):
                    return False, None, {"ok": False, "reason": "invalid_coordinates", "message": "pose coordinates must be finite numbers"}
                q_init = [float(q_ref.get(jn, q_cur.get(jn, 0.0))) for jn in self._arm_joints]
                ik = solve_arm_pose(
                    self._kin,
                    float(vx),
                    float(vy),
                    float(vz),
                    q_init_rad=q_init,
                    target_rot=target_rot,
                    frame="base",
                    ik_restarts=1,
                    ik_iterations=60,
                )
            else:
                dxk = "dx_m" if "dx_m" in src else "dx"
                dyk = "dy_m" if "dy_m" in src else "dy"
                dzk = "dz_m" if "dz_m" in src else "dz"
                vx, vy, vz = src.get(dxk, 0.0), src.get(dyk, 0.0), src.get(dzk, 0.0)
                if not (_is_real_number(vx) and _is_real_number(vy) and _is_real_number(vz)):
                    return False, None, {"ok": False, "reason": "invalid_coordinates", "message": "delta coordinates must be finite numbers"}
                q_now = [float(q_cur.get(jn, 0.0)) for jn in self._arm_joints]
                ik = solve_arm_delta(
                    self._kin,
                    float(vx),
                    float(vy),
                    float(vz),
                    q_cur_rad=q_now,
                    target_rot=target_rot,
                    frame="base",
                    ik_restarts=1,
                    ik_iterations=60,
                )

            if not ik.get("ok"):
                return False, None, {
                    "ok": False,
                    "reason": str(ik.get("reason", "ik_failed")),
                    "error_m": float(ik.get("error_m", float("inf"))),
                    "sigma_min": float(ik.get("sigma_min", 0.0)),
                    "frame": "base",
                    "message": f"setpoint rejected by IK: {ik.get('reason')}",
                }
            for jn in self._arm_joints:
                goal[jn] = self._clamp(jn, float(ik["joints_rad"][jn]))

            for gk in ("gripper_percent", "gripper"):
                gv = src.get(gk, target.get(gk))
                if gv is not None:
                    ok_g, msg_g = _apply_gripper(gv)
                    if not ok_g:
                        return False, None, {"ok": False, "reason": "invalid_gripper", "message": msg_g}
            return True, goal, {"ok": True}

        # 2. Joint setpoint
        unit = str(target.get("unit", "deg")).strip().lower()
        if unit not in ("deg", "rad"):
            return False, None, {"ok": False, "reason": "invalid_unit", "message": f"unsupported unit {unit!r}"}
        scale = DEG if unit == "deg" else 1.0

        joint_map: Mapping[str, Any] | None = None
        if "joints" in target:
            if not isinstance(target["joints"], Mapping):
                return False, None, {"ok": False, "reason": "invalid_joints", "message": "joints must be an object"}
            joint_map = target["joints"]
        elif "targets" in target:
            if not isinstance(target["targets"], Mapping):
                return False, None, {"ok": False, "reason": "invalid_targets", "message": "targets must be an object"}
            joint_map = target["targets"]
        else:
            reserved = {"unit", "gripper_percent", "frame"}
            candidate = {k: v for k, v in target.items() if k not in reserved}
            if candidate:
                joint_map = candidate

        has_any = False
        if joint_map is not None:
            for jn, val in joint_map.items():
                if jn == self.gripper and self.gripper in self.joints:
                    if unit == "deg":
                        ok_g, msg_g = _apply_gripper(val)
                        if not ok_g:
                            return False, None, {"ok": False, "reason": "invalid_gripper", "message": msg_g}
                    else:
                        if not _is_real_number(val):
                            return False, None, {"ok": False, "reason": "invalid_joint_value", "message": f"{jn} must be finite"}
                        goal[jn] = self._clamp(jn, float(val))
                    has_any = True
                    continue
                if jn not in arm_set:
                    return False, None, {
                        "ok": False,
                        "reason": "unknown_joint",
                        "message": f"unknown joint {jn!r}; expected {self._arm_joints}",
                    }
                if not _is_real_number(val):
                    return False, None, {
                        "ok": False,
                        "reason": "invalid_joint_value",
                        "message": f"joint {jn!r} value must be a finite number",
                    }
                goal[jn] = self._clamp(jn, float(val) * scale)
                has_any = True

        if target.get("gripper_percent") is not None:
            ok_g, msg_g = _apply_gripper(target["gripper_percent"])
            if not ok_g:
                return False, None, {"ok": False, "reason": "invalid_gripper", "message": msg_g}
            has_any = True

        if not has_any:
            return False, None, {"ok": False, "reason": "empty_target", "message": "no joint or pose targets provided"}
        return True, goal, {"ok": True}

    def _run_setpoint_servo(
        self,
        progress=None,
        should_abort=None,
        max_end: float | None = None,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        self._ensure_state()
        dt = self._control_dt()
        max_step_rad = min(
            float(getattr(self, "max_step_deg", 30.0)),
            float(getattr(self, "_stream_max_vel_deg_s", 120.0)) * dt,
        ) * DEG
        stop_reason = "stopped"
        ticks = 0
        progress_stride = max(1, int(round(0.1 / dt)))

        _, cur = self._read()
        cmd_q = dict(cur)
        next_tick = time.monotonic()
        while True:
            with self._setpoint_lock:
                epoch_lost = expected_epoch is not None and self._sp_epoch != expected_epoch
                preempted = self._preempt_requested.is_set()
                stop_req = self._sp_stop.is_set() or preempted or epoch_lost
                goal = dict(self._sp_goal_rad) if self._sp_goal_rad is not None else None
                deadline = self._sp_deadline
                now = time.monotonic()
                abort_cb = should_abort is not None and should_abort()
                if stop_req or abort_cb:
                    stop_reason = "preempt" if preempted else "cancelled"
                    if not epoch_lost:
                        self._sp_active = False
                        self._sp_goal_rad = None
                        if not self._sp_stop.is_set() and self._stopping_or_preempting == 0:
                            self._motion_phase = "decelerating"
                    break
                if now >= deadline:
                    stop_reason = "deadman_ttl_expired"
                    self._sp_active = False
                    self._sp_goal_rad = None
                    if not self._sp_stop.is_set() and self._stopping_or_preempting == 0:
                        self._motion_phase = "decelerating"
                    break
                if max_end is not None and now >= max_end:
                    stop_reason = "duration_complete"
                    self._sp_active = False
                    self._sp_goal_rad = None
                    if not self._sp_stop.is_set() and self._stopping_or_preempting == 0:
                        self._motion_phase = "decelerating"
                    break

            if goal is not None:
                for jn in self.joints:
                    if jn in goal:
                        diff = goal[jn] - cmd_q[jn]
                        if abs(diff) > max_step_rad:
                            diff = math.copysign(max_step_rad, diff)
                        cmd_q[jn] = self._clamp(jn, cmd_q[jn] + diff)
                targets = [cmd_q[jn] for jn in self.joints]
                with self._lock:
                    with self._setpoint_lock:
                        epoch_lost = expected_epoch is not None and self._sp_epoch != expected_epoch
                        preempted = self._preempt_requested.is_set()
                        abort_write = (
                            epoch_lost
                            or self._sp_stop.is_set()
                            or preempted
                            or self._stopping_or_preempting > 0
                            or (should_abort is not None and should_abort())
                        )
                        if abort_write:
                            stop_reason = "preempt" if preempted else "cancelled"
                            if not epoch_lost:
                                self._sp_active = False
                                self._sp_goal_rad = None
                                if not self._sp_stop.is_set() and self._stopping_or_preempting == 0:
                                    self._motion_phase = "decelerating"
                    if abort_write:
                        break
                    self.bus.write(BusCommand(targets=targets))

            ticks += 1
            if progress is not None and ticks % progress_stride == 0:
                try:
                    progress(0.5, "moving")
                except Exception:
                    pass

            next_tick += dt
            if next_tick < time.monotonic():
                next_tick = time.monotonic()
            while True:
                with self._setpoint_lock:
                    epoch_lost = expected_epoch is not None and self._sp_epoch != expected_epoch
                    stop_req = self._sp_stop.is_set() or self._preempt_requested.is_set() or epoch_lost
                    deadline = self._sp_deadline
                if stop_req or (should_abort is not None and should_abort()):
                    break
                now = time.monotonic()
                rem = min(next_tick - now, deadline - now)
                if max_end is not None:
                    rem = min(rem, max_end - now)
                if rem <= 0.0:
                    break
                if self._sp_wake.wait(timeout=rem):
                    self._sp_wake.clear()

        return {"stop_reason": stop_reason, "ticks": ticks}

    def _standalone_setpoint_loop(self, epoch: int) -> None:
        my_thread = threading.current_thread()

        def _owns_transition() -> bool:
            return (
                self._sp_thread is my_thread
                and self._sp_epoch == epoch
                and not self._sp_active
                and self._stopping_or_preempting == 0
                and not self._preempt_requested.is_set()
                and not self._sp_stop.is_set()
            )

        try:
            outcome = self._run_setpoint_servo(expected_epoch=epoch)
            reason = outcome["stop_reason"]
            if reason in ("deadman_ttl_expired", "duration_complete"):
                cb = None
                with self._setpoint_lock:
                    owns = _owns_transition()
                    if owns:
                        self._motion_phase = "decelerating"
                        cb = self._active_progress_cb
                if owns:
                    if cb is not None:
                        try:
                            cb(1.0, "decelerating")
                        except Exception:
                            pass
                    ev = self._halt_and_verify_stop(
                        reason,
                        wait_settle=True,
                        set_stop=False,
                        abort_event=self._sp_stop,
                        owner_check=_owns_transition,
                    )
                    with self._setpoint_lock:
                        if _owns_transition():
                            self._stop_evidence = dict(ev)
                            self._motion_phase = (
                                "settled" if reason == "duration_complete" and ev.get("stop_confirmed") else "idle"
                            )
                            self._sp_exec_name = ""
                            self._last = f"motion stopped ({reason})"
        finally:
            with self._setpoint_lock:
                if self._sp_thread is my_thread:
                    self._sp_thread = None
                if (
                    self._sp_epoch == epoch
                    and not self._sp_active
                    and self._stopping_or_preempting == 0
                    and not self._preempt_requested.is_set()
                    and not self._sp_stop.is_set()
                    and self._motion_phase == "decelerating"
                    and not getattr(self.runner, "running", "")
                ):
                    self._motion_phase = "idle"

    # -- Continuous setpoint / preempt / status API -----------------------------------------
    def setpoint(
        self,
        *,
        execution_id: str = "default",
        seq: int = 0,
        ttl_ms: float = 250.0,
        target: dict | None = None,
        latest_frame_seq: int | None = None,
    ) -> dict[str, Any]:
        self._ensure_state()
        if self._held:
            return {"ok": False, "held": True, "message": "Runtime is held"}
        if isinstance(seq, (bool, np.bool_)) or not isinstance(seq, (int, np.integer)) or int(seq) < 0:
            return {"ok": False, "message": "seq must be a non-negative integer"}
        seq = int(seq)
        if not _is_real_number(ttl_ms) or float(ttl_ms) <= 0.0:
            return {"ok": False, "message": "ttl_ms must be finite and positive"}
        if not isinstance(target, Mapping) or not target:
            return {"ok": False, "message": "target must be a non-empty object"}

        exec_id = str(execution_id or "default")
        runner_name = str(getattr(self.runner, "running", "") or "")
        if runner_name and runner_name not in ("stream_joints", "stream_pose"):
            return {"ok": False, "message": f"another primitive ({runner_name}) is active"}

        with self._setpoint_lock:
            if self._held:
                return {"ok": False, "held": True, "message": "Runtime is held"}
            if self._stopping_or_preempting > 0:
                return {"ok": False, "message": "runtime is stopping/preempting"}
            if self._sp_active and seq <= self._sp_seq_by_exec.get(exec_id, -1):
                return {"ok": False, "message": "stale setpoint seq"}
            q_ref_snapshot = dict(self._sp_goal_rad) if (self._sp_active and self._sp_goal_rad is not None) else None

        _, cur = self._read()
        q_ref = q_ref_snapshot if q_ref_snapshot is not None else cur
        ok, goal, err_payload = self._resolve_setpoint_target(target, q_ref, cur)
        if not ok or goal is None:
            return err_payload

        old_th: threading.Thread | None = None
        with self._setpoint_lock:
            if self._held:
                return {"ok": False, "held": True, "message": "Runtime is held"}
            if self._stopping_or_preempting > 0:
                return {"ok": False, "message": "runtime is stopping/preempting"}
            runner_name = str(getattr(self.runner, "running", "") or "")
            if runner_name and runner_name not in ("stream_joints", "stream_pose"):
                return {"ok": False, "message": f"another primitive ({runner_name}) is active"}
            if self._sp_active and seq <= self._sp_seq_by_exec.get(exec_id, -1):
                return {"ok": False, "message": "stale setpoint seq"}
            if not runner_name and self._sp_thread is not None and self._sp_thread.is_alive() and not self._sp_active:
                old_th = self._sp_thread
                self._sp_epoch += 1
                self._sp_stop.set()
                self._sp_wake.set()
        if old_th is not None and threading.current_thread() is not old_th:
            old_th.join(timeout=0.5)

        with self._setpoint_lock:
            if self._held:
                return {"ok": False, "held": True, "message": "Runtime is held"}
            if self._stopping_or_preempting > 0:
                return {"ok": False, "message": "runtime is stopping/preempting"}
            runner_name = str(getattr(self.runner, "running", "") or "")
            if runner_name and runner_name not in ("stream_joints", "stream_pose"):
                return {"ok": False, "message": f"another primitive ({runner_name}) is active"}
            if self._sp_active and seq <= self._sp_seq_by_exec.get(exec_id, -1):
                return {"ok": False, "message": "stale setpoint seq"}
            if not runner_name:
                if self._sp_thread is old_th and (old_th is None or not old_th.is_alive()):
                    self._sp_thread = None
                if self._sp_thread is not None and self._sp_thread.is_alive() and not self._sp_active:
                    return {"ok": False, "message": "previous setpoint servo still stopping"}
            self._sp_seq_by_exec[exec_id] = seq
            self._sp_exec_id = exec_id
            if not runner_name:
                self._sp_exec_name = "setpoint"
            self._sp_goal_rad = goal
            self._sp_deadline = time.monotonic() + float(ttl_ms) / 1000.0
            self._sp_active = True
            self._motion_phase = "moving"
            self._stop_evidence = {
                "stop_confirmed": False,
                "stop_state": "moving",
                "basis": "measured_joint_velocity",
                "reason": "setpoint",
            }
            self._preempt_requested.clear()
            self._sp_stop.clear()
            self._sp_wake.set()
            if not runner_name and (self._sp_thread is None or not self._sp_thread.is_alive()):
                self._sp_epoch += 1
                ep = self._sp_epoch
                t = threading.Thread(
                    target=self._standalone_setpoint_loop,
                    args=(ep,),
                    name="arm-setpoint-servo",
                    daemon=True,
                )
                self._sp_thread = t
                t.start()

        self._last = f"streaming setpoint {exec_id} seq={seq}"
        return {
            "ok": True,
            "execution_id": exec_id,
            "seq": seq,
            "ttl_ms": float(ttl_ms),
            "latest_frame_seq": latest_frame_seq,
        }

    def preempt(self, *, mode: str = "early_stop", reason: str = "preempt") -> dict[str, Any]:
        """Softly stop active motion without setting SkillRunner.stop (StopFlag) or holding."""
        self._ensure_state()
        if mode not in ("early_stop", "retarget"):
            return {"ok": False, "message": f"unsupported preempt mode {mode!r}"}
        if self._held:
            ev = self.status().get("stop_evidence") or {"stop_confirmed": False, "stop_state": "stop_unconfirmed"}
            return {
                "ok": False,
                "held": True,
                "mode": mode,
                "stop_confirmed": bool(ev.get("stop_confirmed")),
                "stop_state": str(ev.get("stop_state", "stop_unconfirmed")),
                "stop_evidence": ev,
                "message": "Runtime is held",
            }

        entered = False
        sp_thread: threading.Thread | None = None
        progress_cb = None
        try:
            with self._setpoint_lock:
                if not self._held:
                    self._stopping_or_preempting += 1
                    entered = True
                    self._motion_phase = "decelerating"
                    progress_cb = self._active_progress_cb
                    self._sp_epoch += 1
                    self._preempt_requested.set()
                    self._sp_stop.set()
                    self._sp_wake.set()
                    self._sp_active = False
                    self._sp_goal_rad = None
                    sp_thread = self._sp_thread
                    if mode == "early_stop":
                        self._sp_seq_by_exec.clear()
            if not entered:
                ev = self.status().get("stop_evidence") or {"stop_confirmed": False, "stop_state": "stop_unconfirmed"}
                return {
                    "ok": False,
                    "held": True,
                    "mode": mode,
                    "stop_confirmed": bool(ev.get("stop_confirmed")),
                    "stop_state": str(ev.get("stop_state", "stop_unconfirmed")),
                    "stop_evidence": ev,
                    "message": "Runtime is held",
                }

            if progress_cb is not None:
                try:
                    progress_cb(1.0, "decelerating")
                except Exception:
                    pass

            # Wait briefly for any active SkillRunner primitive to exit _interpolate / _run_setpoint_servo
            dt = self._control_dt()
            wait_deadline = time.monotonic() + dt + 0.1
            while getattr(self.runner, "running", "") and time.monotonic() < wait_deadline:
                time.sleep(min(0.002, dt * 0.25))
            if self._lock.acquire(timeout=dt + 0.05):
                self._lock.release()

            ev = self._halt_and_verify_stop(reason, wait_settle=True)
            with self._setpoint_lock:
                self._motion_phase = "settled" if ev["stop_confirmed"] else "idle"
                self._sp_exec_name = ""
                if self._sp_thread is sp_thread and (sp_thread is None or not sp_thread.is_alive()):
                    self._sp_thread = None
                if self._stopping_or_preempting <= 1 and not getattr(self.runner, "running", ""):
                    self._preempt_requested.clear()
                    self._sp_stop.clear()
        finally:
            if entered:
                with self._setpoint_lock:
                    self._stopping_or_preempting = max(0, self._stopping_or_preempting - 1)

        self._last = f"motion preempted ({mode}: {reason})"
        return {
            "ok": bool(ev["stop_confirmed"]),
            "mode": mode,
            "held": self._held,
            "motion_phase": "decelerating",
            "stop_confirmed": bool(ev["stop_confirmed"]),
            "stop_state": str(ev["stop_state"]),
            "stop_evidence": ev,
            "message": self._last if ev["stop_confirmed"] else f"preempt stop unconfirmed ({ev['stop_state']})",
        }

    def execution_status(self) -> dict[str, Any]:
        self._ensure_state()
        with self._setpoint_lock:
            sp_active = bool(self._sp_active)
            sp_name = self._sp_exec_name
            exec_id = self._sp_exec_id
            motion_phase = self._motion_phase
            ev = dict(self._stop_evidence)
        runner_name = str(getattr(self.runner, "running", "") or "")
        running = bool(sp_active or runner_name)
        execution = runner_name or (sp_name if sp_active else "")
        return {
            "running": running,
            "execution": execution,
            "execution_id": exec_id,
            "motion_phase": motion_phase,
            "stop_evidence": ev,
        }

    # -- 3D Read Tools (M2A-F4) -------------------------------------------------------------
    def deproject_pixel(self, camera: str, u: Any, v: Any) -> dict[str, Any]:
        """Deproject pixel ``(u, v)`` using live 32FC1 depth into ``frame='base'`` (zero GT leak)."""
        self._ensure_state()
        try:
            cam_name = self._canonical_camera(camera)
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

        if isinstance(u, (bool, np.bool_)) or isinstance(v, (bool, np.bool_)):
            return pinhole_deproject_pixel(
                u, v, 0.0, width=640, height=480, fovy_deg=55.0, camera=cam_name
            )
        try:
            u_f = float(u)
            v_f = float(v)
        except (TypeError, ValueError, OverflowError):
            return pinhole_deproject_pixel(
                u, v, 0.0, width=640, height=480, fovy_deg=55.0, camera=cam_name
            )

        depth_arr, meta = self._fetch_depth(cam_name)
        _, cur = self._read()
        q_arm = (
            [float(cur[j]) for j in self._arm_joints]
            if len(self._arm_joints) == len(self._kin.LINKS)
            else None
        )
        t_bc, optics = camera_transform_base_from_camera(
            cam_name,
            q_rad=q_arm,
            calibration=self._calibration,
            assets_root=self._assets_root,
            robot=self._calibration_robot(),
            kinematics=self._kin,
        )
        w = int(meta["width"])
        h = int(meta["height"])
        fovy_deg = optics.get("fovy_deg", meta["fovy_deg"])
        if math.isfinite(u_f) and math.isfinite(v_f) and 0.0 <= u_f < float(w) and 0.0 <= v_f < float(h):
            ui = min(w - 1, max(0, int(round(u_f))))
            vi = min(h - 1, max(0, int(round(v_f))))
            depth_m = float(depth_arr[vi, ui])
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
        _check_no_world_leakage(res, "deproject_pixel")
        return res

    def fk_reachability_mask(
        self,
        camera: str = "camera:top",
        grid_rows: int = 16,
        grid_cols: int = 16,
    ) -> dict[str, Any]:
        """Compute deterministic base-frame FK reachability mask projected into ``camera``."""
        self._ensure_state()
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
        grid_rows = int(grid_rows)
        grid_cols = int(grid_cols)
        try:
            cam_name = self._canonical_camera(camera)
        except (KeyError, ValueError) as exc:
            return {"ok": False, "camera": str(camera), "frame": "base", "reason": str(exc)}

        _, cur = self._read()
        q_arm = (
            [float(cur[j]) for j in self._arm_joints]
            if len(self._arm_joints) == len(self._kin.LINKS)
            else None
        )
        t_bc, optics = camera_transform_base_from_camera(
            cam_name,
            q_rad=q_arm,
            calibration=self._calibration,
            assets_root=self._assets_root,
            robot=self._calibration_robot(),
            kinematics=self._kin,
        )

        w = int(optics.get("width") or 0)
        h = int(optics.get("height") or 0)
        fovy_deg = optics.get("fovy_deg")
        if self._world_base_url():
            _, meta = self._fetch_depth(cam_name)
            w = int(meta["width"])
            h = int(meta["height"])
            if fovy_deg is None:
                fovy_deg = meta["fovy_deg"]
        if w <= 0 or h <= 0:
            for s in (self.spec or {}).get("sensors", []) if isinstance(self.spec, dict) else []:
                if isinstance(s, dict) and s.get("name") in (cam_name, cam_name.removeprefix("camera:")):
                    w = int(s.get("width") or 640)
                    h = int(s.get("height") or 480)
                    break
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
            grid_rows=grid_rows,
            grid_cols=grid_cols,
        )
        _check_no_world_leakage(res, "fk_reachability_mask")
        return res

    # -- BodyImpl ---------------------------------------------------------------------------
    def tools(self) -> list[dict]:
        self._ensure_state()
        arm_joints = [j for j in self.joints if j != self.gripper]
        lim_lines = "; ".join(
            f"{j}: {self.limits[j][0]/DEG:.0f}…{self.limits[j][1]/DEG:.0f}°"
            for j in arm_joints
            if j in self.limits
        )
        return [
            {
                "name": "read_joints",
                "kind": KIND_READ,
                "description": "Read the current joint angles (degrees) and gripper opening (percent). "
                               "The observation already carries them; call this only to re-check after a move.",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "deproject_pixel",
                "kind": KIND_READ,
                "description": "Deproject an image pixel (u, v) using live metric 32FC1 depth into robot base frame "
                               "coordinates (x_base, y_base, z_base).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "camera": {"type": "string", "description": "Camera name (e.g. 'camera:top' or 'camera:wrist')."},
                        "u": {"type": "number", "description": "Horizontal pixel coordinate."},
                        "v": {"type": "number", "description": "Vertical pixel coordinate."},
                    },
                    "required": ["camera", "u", "v"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "fk_reachability_mask",
                "kind": KIND_READ,
                "description": "Compute deterministic base-frame workspace envelope and camera-plane reachability mask.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "camera": {"type": "string", "default": "camera:top"},
                        "grid_rows": {"type": "integer", "minimum": 1, "maximum": 64, "default": 16},
                        "grid_cols": {"type": "integer", "minimum": 1, "maximum": 64, "default": 16},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "move_joints",
                "kind": KIND_PRIMITIVE,
                "description": (
                    f"Move any subset of joints to absolute angles in degrees, interpolated "
                    f"over duration_s, then report the measured angles. Joints: "
                    f"{', '.join(arm_joints)}. Limits: {lim_lines}. Targets outside the "
                    f"limits are clamped and reported. Use nudge for small relative moves."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "targets": {
                            "type": "object",
                            "description": "joint name → degrees",
                            "additionalProperties": {"type": "number"},
                        },
                        "duration_s": {
                            "type": "number",
                            "minimum": self.min_duration_s,
                            "maximum": self.max_duration_s,
                            "default": self.default_duration_s,
                        },
                    },
                    "required": ["targets"],
                },
            },
            {
                "name": "nudge",
                "kind": KIND_PRIMITIVE,
                "description": (
                    f"Move one joint by a relative amount in degrees (±{self.max_step_deg:g} max per "
                    f"call), then report the measured angle. Positive follows the joint's positive "
                    f"direction; the observation shows the current angle."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "joint": {"type": "string", "enum": arm_joints},
                        "delta_deg": {
                            "type": "number",
                            "minimum": -self.max_step_deg,
                            "maximum": self.max_step_deg,
                        },
                    },
                    "required": ["joint", "delta_deg"],
                },
            },
            {
                "name": "set_gripper",
                "kind": KIND_PRIMITIVE,
                "description": "Open or close the gripper: 0 = fully closed, 100 = fully open. "
                               "Reports the measured opening.",
                "parameters": {
                    "type": "object",
                    "properties": {"percent": {"type": "number", "minimum": 0, "maximum": 100}},
                    "required": ["percent"],
                },
            },
            {
                "name": "move_pose",
                "kind": KIND_PRIMITIVE,
                "description": "Move the end-effector to a base-frame Cartesian pose (x_m, y_m, z_m) solved via DLS IK.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "x_m": {"type": "number"},
                        "y_m": {"type": "number"},
                        "z_m": {"type": "number"},
                        "quat_wxyz": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
                        "rpy_deg": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
                        "frame": {"type": "string", "enum": ["base"], "default": "base"},
                        "duration_s": {
                            "type": "number",
                            "minimum": self.min_duration_s,
                            "maximum": self.max_duration_s,
                            "default": self.default_duration_s,
                        },
                    },
                    "required": ["x_m", "y_m", "z_m"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "move_delta",
                "kind": KIND_PRIMITIVE,
                "description": "Move the end-effector by a base-frame relative displacement (dx_m, dy_m, dz_m) solved via DLS IK.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "dx_m": {"type": "number"},
                        "dy_m": {"type": "number"},
                        "dz_m": {"type": "number"},
                        "quat_wxyz": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
                        "rpy_deg": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
                        "frame": {"type": "string", "enum": ["base"], "default": "base"},
                        "duration_s": {
                            "type": "number",
                            "minimum": self.min_duration_s,
                            "maximum": self.max_duration_s,
                            "default": self.default_duration_s,
                        },
                    },
                    "required": ["dx_m", "dy_m", "dz_m"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "stream_joints",
                "kind": KIND_PRIMITIVE,
                "description": "Run a continuous 50 Hz slew-limited joint setpoint servo bounded by deadman ttl_ms.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "targets": {
                            "type": "object",
                            "description": "Optional initial joint targets in degrees.",
                            "additionalProperties": {"type": "number"},
                        },
                        "gripper_percent": {"type": "number", "minimum": 0, "maximum": 100},
                        "ttl_ms": {"type": "number", "minimum": 20, "maximum": 10000, "default": 500},
                        "duration_s": {"type": "number", "minimum": 0.05, "maximum": 60.0},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "stream_pose",
                "kind": KIND_PRIMITIVE,
                "description": "Run a continuous 50 Hz base-frame Cartesian pose/delta setpoint servo solved via DLS IK.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "x_m": {"type": "number"},
                        "y_m": {"type": "number"},
                        "z_m": {"type": "number"},
                        "dx_m": {"type": "number"},
                        "dy_m": {"type": "number"},
                        "dz_m": {"type": "number"},
                        "quat_wxyz": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
                        "rpy_deg": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
                        "gripper_percent": {"type": "number", "minimum": 0, "maximum": 100},
                        "frame": {"type": "string", "enum": ["base"], "default": "base"},
                        "ttl_ms": {"type": "number", "minimum": 20, "maximum": 10000, "default": 500},
                        "duration_s": {"type": "number", "minimum": 0.05, "maximum": 60.0},
                    },
                    "additionalProperties": False,
                },
            },
        ]

    def observe(self):
        self._ensure_state()
        st, cur = self._read()
        state = {
            "joints_deg": {jn: round(cur[jn] / DEG, 1) for jn in self.joints if jn != self.gripper},
            "gripper_percent": round(self._gripper_pct(cur[self.gripper]), 1) if self.gripper in cur else None,
            "limits_deg": {
                jn: [round(lo / DEG), round(hi / DEG)]
                for jn, (lo, hi) in self.limits.items()
                if jn != self.gripper
            },
            "last_action": self._last,
            "t": round(st.t, 3) if st is not None else 0.0,
        }
        images = []
        for name in self.sensors:
            try:
                with self._camera_lock:
                    data, mime = self.bus.sensor(self._cam_map.get(name) or name)
                if not data:
                    continue
                norm_mime = str(mime or "").split(";", 1)[0].strip().lower()
                if norm_mime in ("image/jpeg", "image/jpg") or data.startswith(b"\xff\xd8\xff"):
                    images.append((name, data))
                elif norm_mime == "image/png" or norm_mime.startswith("image/"):
                    from PIL import Image
                    import io
                    im = Image.open(io.BytesIO(data)).convert("RGB")
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=int(self.spec.get("jpeg_quality", 85)))
                    images.append((name, buf.getvalue()))
            except Exception as e:  # a missing camera is reported, never faked
                state.setdefault("sensor_errors", {})[name] = f"{type(e).__name__}: {e}"
        return state, images

    def _run_cartesian_move(self, name: str, is_delta: bool, _progress, args: dict[str, Any]) -> dict[str, Any]:
        frame = str(args.get("frame", "base"))
        if frame != "base":
            return {
                "ok": False,
                "message": f"unsupported frame {frame!r}; only 'base' is supported",
                "data": {"ok": False, "reason": "unsupported_frame", "frame": frame},
            }
        try:
            target_rot = _parse_target_rotation(args)
        except ValueError as exc:
            return {
                "ok": False,
                "message": str(exc),
                "data": {"ok": False, "reason": "invalid_orientation", "frame": "base"},
            }
        if len(self._arm_joints) != len(self._kin.LINKS):
            return {
                "ok": False,
                "message": "arm joint count does not match kinematics model",
                "data": {"ok": False, "reason": "kinematics_joint_mismatch", "frame": "base"},
            }
        keys = ("dx_m", "dy_m", "dz_m") if is_delta else ("x_m", "y_m", "z_m")
        vals = [args.get(k) for k in keys]
        if any(not _is_real_number(v) for v in vals):
            return {
                "ok": False,
                "message": f"{name} coordinates must be finite numbers",
                "data": {"ok": False, "reason": "invalid_coordinates", "frame": "base"},
            }
        dur_raw = args.get("duration_s")
        if dur_raw is None:
            dur = float(self.default_duration_s)
        elif not _is_real_number(dur_raw):
            return {
                "ok": False,
                "message": "duration_s must be a finite number",
                "data": {"ok": False, "reason": "invalid_duration", "frame": "base"},
            }
        else:
            dur = float(dur_raw)
        dur = min(max(dur, self.min_duration_s), self.max_duration_s)
        _, cur = self._read()
        q_cur = [float(cur[j]) for j in self._arm_joints]
        if is_delta:
            ik = solve_arm_delta(
                self._kin,
                float(vals[0]),
                float(vals[1]),
                float(vals[2]),
                q_cur_rad=q_cur,
                target_rot=target_rot,
                frame="base",
            )
        else:
            ik = solve_arm_pose(
                self._kin,
                float(vals[0]),
                float(vals[1]),
                float(vals[2]),
                q_init_rad=q_cur,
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

        goal = {jn: self._clamp(jn, float(ik["joints_rad"][jn])) for jn in self._arm_joints}
        self._stop_standalone_setpoint_thread()
        with self._setpoint_lock:
            self._preempt_requested.clear()
            self._sp_stop.clear()
        res = self.runner.run(name, lambda p, a: self._interpolate(goal, dur, p, a), _progress)
        if "measured_deg" in res:
            _, end_cur = self._read()
            ee_pos = self._kin.fk([float(end_cur[j]) for j in self._arm_joints], frame="base")[:3, 3]
            res["ee_pos_m"] = [round(float(c), 5) for c in ee_pos]
            res["ik_error_m"] = round(float(ik["error_m"]), 6)
            res["sigma_min"] = round(float(ik["sigma_min"]), 6)
            res["frame"] = "base"
        return self._report(name, res)

    def _run_stream_action(self, name: str, _progress, args: dict[str, Any]) -> dict[str, Any]:
        ttl_raw = args.get("ttl_ms", 500.0)
        if not _is_real_number(ttl_raw) or float(ttl_raw) <= 0.0:
            return {"ok": False, "message": "ttl_ms must be finite and positive"}
        ttl_ms = float(ttl_raw)
        dur_raw = args.get("duration_s")
        max_end: float | None = None
        if dur_raw is not None:
            if not _is_real_number(dur_raw) or float(dur_raw) <= 0.0:
                return {"ok": False, "message": "duration_s must be finite and positive"}
            max_end = time.monotonic() + float(dur_raw)

        target_keys = (
            ("targets", "joints", "gripper_percent")
            if name == "stream_joints"
            else ("x_m", "y_m", "z_m", "dx_m", "dy_m", "dz_m", "quat_wxyz", "rpy_deg", "gripper_percent", "frame")
        )
        initial_target = {k: args[k] for k in target_keys if k in args and args[k] is not None}
        _, cur = self._read()
        if initial_target and any(
            k in initial_target for k in ("targets", "joints", "gripper_percent", "x_m", "y_m", "z_m", "dx_m", "dy_m", "dz_m")
        ):
            ok_t, initial_goal, err_payload = self._resolve_setpoint_target(initial_target, cur, cur)
            if not ok_t or initial_goal is None:
                return err_payload
        else:
            initial_goal = dict(cur)

        self._stop_standalone_setpoint_thread()

        def _skill_fn(progress, should_abort) -> dict[str, Any]:
            with self._setpoint_lock:
                self._sp_epoch += 1
                ep = self._sp_epoch
                self._sp_exec_id = f"{name}-{int(time.monotonic() * 1000)}"
                self._sp_exec_name = name
                self._sp_goal_rad = initial_goal
                self._sp_deadline = time.monotonic() + ttl_ms / 1000.0
                self._sp_active = True
                self._motion_phase = "moving"
                self._stop_evidence = {
                    "stop_confirmed": False,
                    "stop_state": "moving",
                    "basis": "measured_joint_velocity",
                    "reason": name,
                }
                self._active_progress_cb = progress
                self._preempt_requested.clear()
                self._sp_stop.clear()
                self._sp_wake.clear()
            try:
                outcome = self._run_setpoint_servo(
                    progress=progress,
                    should_abort=should_abort,
                    max_end=max_end,
                    expected_epoch=ep,
                )
            finally:
                with self._setpoint_lock:
                    self._active_progress_cb = None
            reason = outcome["stop_reason"]
            if reason in ("deadman_ttl_expired", "duration_complete", "cancelled"):
                def _owns_stream() -> bool:
                    return (
                        self._sp_epoch == ep
                        and not self._sp_active
                        and self._stopping_or_preempting == 0
                        and not self._preempt_requested.is_set()
                        and not self._sp_stop.is_set()
                    )

                ev = self._halt_and_verify_stop(
                    reason,
                    wait_settle=True,
                    set_stop=(reason == "cancelled"),
                    abort_event=self._sp_stop if reason != "cancelled" else None,
                    owner_check=_owns_stream if reason != "cancelled" else None,
                )
                with self._setpoint_lock:
                    if not self._sp_active and self._sp_epoch == ep and self._stopping_or_preempting == 0:
                        self._motion_phase = "settled" if reason == "duration_complete" and ev.get("stop_confirmed") else "idle"
                        self._sp_exec_name = ""
            else:
                with self._setpoint_lock:
                    if reason != "preempt":
                        if self._sp_epoch == ep and self._stopping_or_preempting == 0:
                            self._sp_active = False
                            self._sp_goal_rad = None
                            self._motion_phase = "idle"
                            self._sp_exec_name = ""
                    else:
                        if not self._sp_active and self._motion_phase in ("settled", "idle"):
                            if self._sp_exec_name == name:
                                self._sp_exec_name = ""
                            if self._stopping_or_preempting == 0:
                                self._preempt_requested.clear()
                                self._sp_stop.clear()
                    ev = dict(self._stop_evidence)
            _, end = self._read()
            measured = {jn: round(end[jn] / DEG, 1) for jn in self.joints if jn != self.gripper}
            ok = reason == "duration_complete" or bool(ev.get("stop_confirmed"))
            msg = f"{name} ended ({reason}); stop_confirmed={bool(ev.get('stop_confirmed'))}"
            self._last = msg
            return {
                "ok": ok,
                "message": msg,
                "data": {
                    "stop_reason": reason,
                    "ticks": outcome["ticks"],
                    "measured_deg": measured,
                    "stop_confirmed": bool(ev.get("stop_confirmed")),
                    "stop_evidence": ev,
                },
            }

        return self.runner.run(name, _skill_fn, _progress)

    def invoke(self, name: str, *, _progress=None, **args) -> dict:
        self._ensure_state()
        if name == "read_joints":
            state, _ = self.observe()
            return {
                "ok": True,
                "message": f"joints {state['joints_deg']}, gripper {state['gripper_percent']}%",
                "data": state,
            }
        if name == "deproject_pixel":
            try:
                res = self.deproject_pixel(
                    camera=args.get("camera", "camera:top"),
                    u=args.get("u"),
                    v=args.get("v"),
                )
            except Exception as exc:
                return {"ok": False, "message": f"deproject_pixel failed: {exc}", "data": {"ok": False, "valid": False, "frame": "base", "reason": str(exc)}}
            return {
                "ok": bool(res.get("ok", False)),
                "message": f"deproject {res.get('camera')} ({res.get('u')}, {res.get('v')}) valid={res.get('valid')}",
                "data": res,
            }
        if name == "fk_reachability_mask":
            try:
                res = self.fk_reachability_mask(
                    camera=args.get("camera", "camera:top"),
                    grid_rows=args.get("grid_rows", 16),
                    grid_cols=args.get("grid_cols", 16),
                )
            except Exception as exc:
                return {"ok": False, "message": f"fk_reachability_mask failed: {exc}", "data": {"ok": False, "frame": "base", "reason": str(exc)}}
            return {
                "ok": bool(res.get("ok", False)),
                "message": f"reachability mask {res.get('camera')} cells={len(res.get('reachable_cells') or [])}",
                "data": res,
            }
        if name == "move_joints":
            targets = args.get("targets")
            if not isinstance(targets, Mapping) or not targets:
                return {"ok": False, "message": "targets must be a non-empty object"}
            unknown = [j for j in targets if j not in self.joints or j == self.gripper]
            if unknown:
                return {
                    "ok": False,
                    "message": f"unknown joints: {unknown}; use {[j for j in self.joints if j != self.gripper]}",
                }
            for j, v in targets.items():
                if not _is_real_number(v):
                    return {"ok": False, "message": f"joint {j!r} target must be a finite number"}
            dur_raw = args.get("duration_s")
            if dur_raw is None:
                dur = float(self.default_duration_s)
            elif not _is_real_number(dur_raw):
                return {"ok": False, "message": "duration_s must be a finite number"}
            else:
                dur = float(dur_raw)
            dur = min(max(dur, self.min_duration_s), self.max_duration_s)
            goal = {j: self._clamp(j, float(v) * DEG) for j, v in targets.items()}
            clamped = [j for j, v in targets.items() if abs(goal[j] - float(v) * DEG) > 1e-6]
            self._stop_standalone_setpoint_thread()
            with self._setpoint_lock:
                self._preempt_requested.clear()
                self._sp_stop.clear()
            res = self.runner.run(name, lambda p, a: self._interpolate(goal, dur, p, a), _progress)
            return self._report(name, res, extra=f" (clamped to limits: {clamped})" if clamped else "")
        if name == "nudge":
            j = args.get("joint")
            if j not in self.joints or j == self.gripper:
                return {"ok": False, "message": f"unknown joint {j!r}"}
            delta_raw = args.get("delta_deg")
            if not _is_real_number(delta_raw):
                return {"ok": False, "message": "delta_deg must be a finite number"}
            d = float(delta_raw)
            d = min(max(d, -self.max_step_deg), self.max_step_deg)
            _, cur = self._read()
            goal = {j: self._clamp(j, cur[j] + d * DEG)}
            dur = min(max(abs(d) / 30.0, self.min_duration_s), self.max_duration_s)
            self._stop_standalone_setpoint_thread()
            with self._setpoint_lock:
                self._preempt_requested.clear()
                self._sp_stop.clear()
            res = self.runner.run(name, lambda p, a: self._interpolate(goal, dur, p, a), _progress)
            return self._report(name, res)
        if name == "set_gripper":
            pct_raw = args.get("percent")
            if not _is_real_number(pct_raw):
                return {"ok": False, "message": "percent must be a finite number"}
            pct = float(pct_raw)
            goal = {self.gripper: self._gripper_rad(pct)}
            self._stop_standalone_setpoint_thread()
            with self._setpoint_lock:
                self._preempt_requested.clear()
                self._sp_stop.clear()
            res = self.runner.run(name, lambda p, a: self._interpolate(goal, 1.0, p, a), _progress)
            return self._report(name, res)
        if name == "move_pose":
            return self._run_cartesian_move(name, False, _progress, args)
        if name == "move_delta":
            return self._run_cartesian_move(name, True, _progress, args)
        if name in ("stream_joints", "stream_pose"):
            return self._run_stream_action(name, _progress, args)
        return {"ok": False, "message": f"no tool named {name!r}"}

    def _report(self, name: str, res: dict, extra: str = "") -> dict:
        if "measured_deg" not in res:
            return res
        msg = (
            f"{name} done: measured joints {res['measured_deg']}, gripper "
            f"{res['gripper_percent']}%, max error {res['max_error_deg']}°{extra}"
        )
        if res.get("aborted"):
            msg = "stopped by the operator mid-move; " + msg
        self._last = msg
        return {"ok": bool(res.get("ok")) and not res.get("aborted"), "message": msg, "data": res}

    def cancel_current(self, reason: str = "cancelled") -> dict:
        """Revoke the current move without clearing or creating an emergency latch."""
        self._ensure_state()
        entered = False
        sp_thread: threading.Thread | None = None
        try:
            self.runner.stop.request()
            with self._setpoint_lock:
                self._stopping_or_preempting += 1
                entered = True
                self._sp_epoch += 1
                self._sp_seq_by_exec.clear()
                self._sp_exec_name = ""
                self._sp_goal_rad = None
                self._sp_active = False
                self._sp_stop.set()
                self._sp_wake.set()
                self._motion_phase = "decelerating"
                sp_thread = self._sp_thread
            ev = self._halt_and_verify_stop(reason, wait_settle=True)
            with self._setpoint_lock:
                self._motion_phase = "idle"
                if self._sp_thread is sp_thread and (sp_thread is None or not sp_thread.is_alive()):
                    self._sp_thread = None
                if self._stopping_or_preempting <= 1 and not getattr(self.runner, "running", ""):
                    self._preempt_requested.clear()
                    self._sp_stop.clear()
        finally:
            if entered:
                with self._setpoint_lock:
                    self._stopping_or_preempting = max(0, self._stopping_or_preempting - 1)
        self._last = f"motion cancelled ({reason})"
        return {
            "ok": True,
            "accepted": True,
            "message": self._last,
            "held": self._held,
            "stop_confirmed": bool(ev["stop_confirmed"]),
            "stop_state": str(ev["stop_state"]),
            "stop_evidence": ev,
        }

    def hold(self, reason: str = "operator") -> dict:
        """Emergency stop that keeps the pose: abort the move, re-command the current joints so the
        servos stay powered where they are. (Cutting power instead would let the arm drop.)"""
        self._ensure_state()
        cancel_res = self.cancel_current(reason)
        self._held = True
        self._last = f"holding the pose ({reason})"
        return {
            "ok": True,
            "message": self._last,
            "held": True,
            "reason": reason,
            "stop_confirmed": bool(cancel_res.get("stop_confirmed", False)),
            "stop_state": str(cancel_res.get("stop_state", "stop_unconfirmed")),
            "stop_evidence": cancel_res.get("stop_evidence", {"stop_confirmed": False}),
        }

    def release(self) -> dict:
        self._ensure_state()
        self._held = False
        self._last = "released the hold"
        return {"ok": True, "message": self._last, "held": False, "reason": ""}

    @property
    def held(self) -> bool:
        return self._held

    def status(self) -> dict:
        self._ensure_state()
        st, cur = self._read()
        with self._setpoint_lock:
            active = bool(self._sp_active or getattr(self.runner, "running", ""))
            motion_phase = self._motion_phase
            exec_id = self._sp_exec_id
            stored_reason = str(self._stop_evidence.get("reason", motion_phase))
        if active:
            ev = self._measure_stop_evidence(st, stored_reason, active=True)
            if motion_phase == "idle":
                motion_phase = "moving"
        else:
            ev = self._measure_stop_evidence(st, stored_reason)
        return {
            "joints_rad": cur,
            "t": float(getattr(st, "t", 0.0)) if st is not None else 0.0,
            "limits_rad": self.limits,
            "last_action": self._last,
            "held": self._held,
            "stop_evidence": ev,
            "motion_phase": motion_phase,
            "setpoint_active": bool(self._sp_active),
            "execution_id": exec_id,
        }

    def stream_jpeg(self) -> bytes | None:
        self._ensure_state()
        if not self.sensors:
            return None
        if not self._camera_lock.acquire(blocking=False):
            return None
        try:
            data, mime = self.bus.sensor(self._cam_map.get(self.sensors[0]) or self.sensors[0])
            if not data:
                return None
            norm_mime = str(mime or "").split(";", 1)[0].strip().lower()
            return (
                data
                if (norm_mime in ("image/jpeg", "image/jpg") or data.startswith(b"\xff\xd8\xff"))
                else jpeg_from_png(data)
            )
        except Exception:
            return None
        finally:
            self._camera_lock.release()

    def sensor_names(self) -> list[str]:
        return list(self.sensors)

    def config_options(self) -> list[dict]:
        return []

    def set_option(self, key: str, value: str) -> dict:
        return {"ok": False, "message": f"no option named {key!r}"}

    def close(self) -> None:
        self._ensure_state()
        try:
            with self._setpoint_lock:
                self._sp_epoch += 1
                self._sp_stop.set()
                self._sp_wake.set()
                self._sp_active = False
                sp_thread = self._sp_thread
            if sp_thread is not None and sp_thread.is_alive() and threading.current_thread() is not sp_thread:
                sp_thread.join(timeout=1.0)
        except Exception:
            pass
        try:
            if self._http is not None:
                self._http.close()
                self._http = None
        except Exception:
            pass
        try:
            self.bus.close()
        except Exception:
            pass
