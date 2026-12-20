"""Measured quiet-velocity stop confirmation for ROS 2 mobile bases.

Stop confirmation is never inferred from sending a zero-velocity message: it
requires continuous measured odometry samples below both linear and angular
velocity thresholds across a full quiet window without missing intervals or
non-finite sensor readings.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Mapping, Sequence

from .kinematics import wrap_angle


class QuietBaseWindow:
    """Continuous measured-velocity and pose-drift quiet window for 2D ground bases and 3D aerial bodies."""

    def __init__(
        self,
        *,
        linear_limit_m_s: float = 0.03,
        angular_limit_rad_s: float = 0.08,
        duration_s: float = 0.20,
        max_age_s: float = 1.0,
        vertical_limit_m_s: float | None = None,
        max_sample_gap_s: float | None = None,
    ) -> None:
        v_lim = linear_limit_m_s if vertical_limit_m_s is None else vertical_limit_m_s
        gap_lim = duration_s if max_sample_gap_s is None else max_sample_gap_s
        for name, val in (
            ("linear_limit_m_s", linear_limit_m_s),
            ("vertical_limit_m_s", v_lim),
            ("angular_limit_rad_s", angular_limit_rad_s),
            ("duration_s", duration_s),
            ("max_age_s", max_age_s),
            ("max_sample_gap_s", gap_lim),
        ):
            if type(val) not in (int, float) or not math.isfinite(val) or val <= 0:
                raise ValueError(f"QuietBaseWindow requires a finite positive {name}")
        self.linear_limit_m_s = float(linear_limit_m_s)
        self.vertical_limit_m_s = float(v_lim)
        self.angular_limit_rad_s = float(angular_limit_rad_s)
        self.duration_s = float(duration_s)
        self.max_age_s = float(max_age_s)
        self.max_sample_gap_s = float(gap_lim)

        self._lock = threading.RLock()
        self._previous_stamp: float | None = None
        self._previous_pose: tuple[float, float, float] | None = None
        self._previous_z: float | None = None
        self._since: float | None = None
        self._updated_mono: float = 0.0
        self._confirmed: bool = False
        self._revision: int = 0
        self._last_linear: float | None = None
        self._last_vertical: float | None = None
        self._last_angular: float | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._previous_stamp = None
            self._previous_pose = None
            self._previous_z = None
            self._since = None
            self._updated_mono = 0.0
            self._confirmed = False
            self._revision += 1

    def mark_motion_dispatched(self) -> None:
        """Revoke any prior quiet confirmation once a non-zero motion command is sent."""
        with self._lock:
            if self._confirmed:
                self._revision += 1
            self._previous_stamp = None
            self._previous_pose = None
            self._previous_z = None
            self._since = None
            self._updated_mono = 0.0
            self._confirmed = False

    def update(
        self,
        stamp_s: float,
        vx_m_s: float,
        vy_m_s: float,
        wz_rad_s: float,
        *,
        vz_m_s: float | None = None,
        x_m: float | None = None,
        y_m: float | None = None,
        z_m: float | None = None,
        yaw_rad: float | None = None,
        wall_mono: float | None = None,
    ) -> dict:
        now_mono = time.monotonic() if wall_mono is None else float(wall_mono)
        with self._lock:
            pose: tuple[float, float, float] | None = None
            z_val: float | None = None
            vz_val: float | None = None
            try:
                t = float(stamp_s)
                vx = float(vx_m_s)
                vy = float(vy_m_s)
                wz = float(wz_rad_s)
                vals = [t, vx, vy, wz, now_mono]
                if vz_m_s is not None:
                    vz_val = float(vz_m_s)
                    vals.append(vz_val)
                if z_m is not None:
                    z_val = float(z_m)
                    vals.append(z_val)
                if x_m is not None or y_m is not None or yaw_rad is not None:
                    if x_m is None or y_m is None or yaw_rad is None:
                        raise ValueError("partial pose")
                    pose = (float(x_m), float(y_m), float(yaw_rad))
                    vals.extend(pose)
                valid = all(math.isfinite(v) for v in vals)
            except (TypeError, ValueError):
                valid = False

            if not valid:
                if self._confirmed:
                    self._revision += 1
                self._previous_stamp = None
                self._previous_pose = None
                self._previous_z = None
                self._since = None
                self._confirmed = False
                self._last_linear = None
                self._last_vertical = None
                self._last_angular = None
                return self.snapshot(now_mono=now_mono)

            planar_linear = math.hypot(vx, vy)
            vertical = abs(vz_val) if vz_val is not None else 0.0
            linear = math.hypot(planar_linear, vertical) if vz_val is not None else planar_linear
            angular = abs(wz)
            pose_changed_same_t = False

            if self._previous_stamp is not None:
                dt = t - self._previous_stamp
                if dt == 0.0:
                    if pose is not None and self._previous_pose is not None and pose != self._previous_pose:
                        pose_changed_same_t = True
                    if z_val is not None and self._previous_z is not None and z_val != self._previous_z:
                        pose_changed_same_t = True
                    below_limits = (
                        (not pose_changed_same_t)
                        and (linear <= self.linear_limit_m_s)
                        and (vertical <= self.vertical_limit_m_s)
                        and (angular <= self.angular_limit_rad_s)
                    )
                    self._last_linear = linear
                    self._last_vertical = vertical if (vz_val is not None or z_val is not None) else None
                    self._last_angular = angular
                    if not below_limits:
                        if self._confirmed:
                            self._revision += 1
                        self._confirmed = False
                        self._since = None
                    if pose is not None:
                        self._previous_pose = pose
                    if z_val is not None:
                        self._previous_z = z_val
                    self._updated_mono = now_mono
                    return self.snapshot(now_mono=now_mono)
                if 0.0 < dt <= self.max_sample_gap_s:
                    if pose is not None and self._previous_pose is not None:
                        pose_planar = math.hypot(pose[0] - self._previous_pose[0], pose[1] - self._previous_pose[1]) / dt
                        pose_angular = abs(wrap_angle(pose[2] - self._previous_pose[2])) / dt
                        if z_val is not None and self._previous_z is not None:
                            pose_vert = abs(z_val - self._previous_z) / dt
                            vertical = max(vertical, pose_vert)
                            linear = max(linear, math.hypot(pose_planar, pose_vert))
                        else:
                            linear = max(linear, pose_planar)
                        angular = max(angular, pose_angular)
                    elif z_val is not None and self._previous_z is not None:
                        pose_vert = abs(z_val - self._previous_z) / dt
                        vertical = max(vertical, pose_vert)
                        linear = max(linear, pose_vert)

            self._last_linear = linear
            self._last_vertical = vertical if (vz_val is not None or z_val is not None) else None
            self._last_angular = angular
            below_limits = (
                (linear <= self.linear_limit_m_s)
                and (vertical <= self.vertical_limit_m_s)
                and (angular <= self.angular_limit_rad_s)
            )

            if self._previous_stamp is not None:
                dt = t - self._previous_stamp
                if dt < 0.0 or dt > self.max_sample_gap_s:
                    # Clock regression or unobserved interval resets the window.
                    self._since = t if below_limits else None
                else:
                    if below_limits:
                        if self._since is None:
                            self._since = t
                    else:
                        self._since = None
            else:
                self._since = t if below_limits else None

            self._previous_stamp = t
            self._previous_pose = pose
            self._previous_z = z_val
            self._updated_mono = now_mono
            confirmed = bool(
                below_limits and self._since is not None and (t - self._since) >= self.duration_s
            )
            if confirmed != self._confirmed:
                self._revision += 1
            self._confirmed = confirmed
            return self.snapshot(now_mono=now_mono)

    def snapshot(self, *, now_mono: float | None = None) -> dict:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            fresh = self._updated_mono > 0.0 and (0.0 <= now - self._updated_mono <= self.max_age_s)
            confirmed = bool(self._confirmed and fresh)
            stable = (
                max(0.0, self._previous_stamp - self._since)
                if (self._previous_stamp is not None and self._since is not None and fresh)
                else 0.0
            )
            out = {
                "stop_confirmed": confirmed,
                "stop_state": "stopped" if confirmed else "stop_unconfirmed",
                "stop_evidence_revision": self._revision,
                "basis": "measured_odometry_velocity",
                "observed_stamp_s": self._previous_stamp if fresh else None,
                "stable_seconds": round(stable, 4),
                "measured_linear_speed_m_s": round(self._last_linear, 4) if (fresh and self._last_linear is not None) else None,
                "measured_angular_speed_rad_s": round(self._last_angular, 4) if (fresh and self._last_angular is not None) else None,
            }
            if self._last_vertical is not None:
                out["measured_vertical_speed_m_s"] = round(self._last_vertical, 4) if fresh else None
            return out


class QuietArmWindow:
    """Continuous measured-position quiet window for manipulator arms omitting /joint_states velocities."""

    def __init__(
        self,
        joint_names: Sequence[str],
        *,
        vel_limit_rad_s: float = 0.10,
        duration_s: float = 0.20,
        max_age_s: float = 2.0,
        max_sample_gap_s: float | None = None,
    ) -> None:
        names = tuple(str(j) for j in joint_names)
        if not names:
            raise ValueError("QuietArmWindow requires at least one joint name")
        gap_lim = duration_s if max_sample_gap_s is None else max_sample_gap_s
        for name, val in (
            ("vel_limit_rad_s", vel_limit_rad_s),
            ("duration_s", duration_s),
            ("max_age_s", max_age_s),
            ("max_sample_gap_s", gap_lim),
        ):
            if type(val) not in (int, float) or not math.isfinite(val) or val <= 0:
                raise ValueError(f"QuietArmWindow requires a finite positive {name}")
        self.joint_names = names
        self.vel_limit_rad_s = float(vel_limit_rad_s)
        self.duration_s = float(duration_s)
        self.max_age_s = float(max_age_s)
        self.max_sample_gap_s = float(gap_lim)

        self._lock = threading.RLock()
        self._previous_stamp: float | None = None
        self._previous_pos: dict[str, float] | None = None
        self._since: float | None = None
        self._updated_mono: float = 0.0
        self._confirmed: bool = False
        self._revision: int = 0
        self._last_vel: float | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._previous_stamp = None
            self._previous_pos = None
            self._since = None
            self._updated_mono = 0.0
            self._confirmed = False
            self._last_vel = None
            self._revision += 1

    def mark_motion_dispatched(self) -> None:
        """Revoke any prior quiet confirmation once an arm motion or hold command is sent."""
        with self._lock:
            if self._confirmed:
                self._revision += 1
            self._previous_stamp = None
            self._previous_pos = None
            self._since = None
            self._updated_mono = 0.0
            self._confirmed = False
            self._last_vel = None

    def update(
        self,
        stamp_s: float,
        pos_map: Mapping[str, float],
        *,
        wall_mono: float | None = None,
    ) -> dict:
        now_mono = time.monotonic() if wall_mono is None else float(wall_mono)
        with self._lock:
            cur: dict[str, float] = {}
            valid = True
            try:
                t = float(stamp_s)
                if type(stamp_s) is bool or not math.isfinite(t) or not math.isfinite(now_mono):
                    valid = False
                if valid:
                    for jn in self.joint_names:
                        raw = pos_map.get(jn)
                        if raw is None or type(raw) is bool:
                            valid = False
                            break
                        val = float(raw)
                        if not math.isfinite(val):
                            valid = False
                            break
                        cur[jn] = val
            except (TypeError, ValueError):
                valid = False

            if not valid:
                if self._confirmed:
                    self._revision += 1
                self._previous_stamp = None
                self._previous_pos = None
                self._since = None
                self._confirmed = False
                self._last_vel = None
                return self.snapshot(now_mono=now_mono)

            if self._previous_stamp is not None and self._previous_pos is not None:
                dt = t - self._previous_stamp
                if dt == 0.0:
                    pos_changed = any(cur[jn] != self._previous_pos[jn] for jn in self.joint_names)
                    if pos_changed:
                        if self._confirmed:
                            self._revision += 1
                        self._confirmed = False
                        self._since = None
                        self._last_vel = None
                    self._previous_pos = cur
                    self._updated_mono = now_mono
                    return self.snapshot(now_mono=now_mono)

                if dt < 0.0 or dt > self.max_sample_gap_s:
                    if self._confirmed:
                        self._revision += 1
                    self._confirmed = False
                    self._since = None
                    self._last_vel = None
                    self._previous_stamp = t
                    self._previous_pos = cur
                    self._updated_mono = now_mono
                    return self.snapshot(now_mono=now_mono)

                max_vel = max(abs(cur[jn] - self._previous_pos[jn]) / dt for jn in self.joint_names)
                self._last_vel = max_vel
                below = max_vel <= self.vel_limit_rad_s
                if below:
                    if self._since is None:
                        self._since = self._previous_stamp
                else:
                    self._since = None
                confirmed = bool(
                    below and self._since is not None and (t - self._since) >= self.duration_s
                )
                if confirmed != self._confirmed:
                    self._revision += 1
                self._confirmed = confirmed
                self._previous_stamp = t
                self._previous_pos = cur
                self._updated_mono = now_mono
                return self.snapshot(now_mono=now_mono)

            if self._confirmed:
                self._revision += 1
            self._previous_stamp = t
            self._previous_pos = cur
            self._since = None
            self._confirmed = False
            self._last_vel = None
            self._updated_mono = now_mono
            return self.snapshot(now_mono=now_mono)

    def snapshot(self, *, now_mono: float | None = None) -> dict:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            fresh = self._updated_mono > 0.0 and (0.0 <= now - self._updated_mono <= self.max_age_s)
            confirmed = bool(self._confirmed and fresh)
            stable = (
                max(0.0, self._previous_stamp - self._since)
                if (self._previous_stamp is not None and self._since is not None and fresh)
                else 0.0
            )
            out: dict[str, object] = {
                "stop_confirmed": confirmed,
                "stop_state": "stopped" if confirmed else "stop_unconfirmed",
                "stop_evidence_revision": self._revision,
                "basis": "measured_joint_position_window",
                "observed_stamp_s": self._previous_stamp if fresh else None,
                "stable_seconds": round(stable, 4),
            }
            if fresh and self._last_vel is not None:
                out["max_inferred_joint_vel_rad_s"] = round(self._last_vel, 5)
            return out
