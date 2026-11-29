#!/usr/bin/env python3
"""Pure ROS 2 Jazzy Camera + LiDAR closed-loop autonomous driver for LeKiwi in Virtual City Sandbox.

Strict sensor/actuator isolation:
  - Subscribes ONLY to standard ROS 2 topics:
      /front_camera/image_raw    (sensor_msgs/Image)
      /front_camera/camera_info  (sensor_msgs/CameraInfo)
      /scan                      (sensor_msgs/LaserScan)
      /base_controller/odom      (nav_msgs/Odometry)
  - Publishes ONLY to:
      /base_controller/cmd_vel   (geometry_msgs/TwistStamped)
  - ZERO simulator ground-truth reads, ZERO cv2, ZERO cv_bridge (pure NumPy + Pillow).
"""
from __future__ import annotations

import argparse
from collections import Counter, deque
from dataclasses import dataclass, field
import math
import signal
import threading
import time
from typing import Any

import numpy as np

from nerv_runtime_ros2.kinematics import quat_xyzw_to_yaw, wrap_angle
from nerv_runtime_ros2.lidar import directional_clearance
from nerv_runtime_ros2.transport import decode_image_rgb8

# Physical robot & road constants (REP-103 / S2-LeKiwi URDF + standard road markings).
CAM_HEIGHT_M = 0.0631
CAM_PITCH_RAD = 0.139626  # 8 deg downward tilt from lekiwi_base.urdf
CAM_FORWARD_OFFSET_M = 0.111
LANE_HALF_WIDTH_M = 0.249  # centerline to middle of 48 mm boundary tape (0.225 + 0.024)
PARKING_SIGN_HEIGHT_M = 0.150
PARKING_SIGN_CENTER_Z_M = 0.180
PARKING_BAY_BEFORE_SIGN_M = 0.40  # bay center lies 0.40 m ahead of the parking sign post


@dataclass(frozen=True)
class CameraIntrinsics:
    width: int = 640
    height: int = 480
    fx: float = 376.725
    fy: float = 376.725
    cx: float = 320.0
    cy: float = 240.0


@dataclass(frozen=True)
class StopLineDetection:
    detected: bool
    median_v: float
    max_v: float
    span_u: int
    pixel_count: int


@dataclass(frozen=True)
class TrafficLightDetection:
    state: str  # "red" | "yellow" | "green" | "none"
    red_pixels: int
    yellow_pixels: int
    green_pixels: int


@dataclass(frozen=True)
class BlueSignDetection:
    kind: str  # "straight" | "right_turn" | "parking" | "unknown"
    bbox: tuple[int, int, int, int]  # (x0, y0, x1, y1)
    width_px: int
    height_px: int
    u_center: float
    area_px: int
    features: dict[str, float]


@dataclass(frozen=True)
class ConstructionSignDetection:
    detected: bool
    bbox: tuple[int, int, int, int] | None
    amber_pixels: int
    dark_interior_frac: float


@dataclass(frozen=True)
class LaneObservation:
    valid: bool
    err_far: float  # normalized lateral offset in far lookahead (+ means lane center is right)
    err_near: float  # normalized lateral offset in near lookahead
    yellow_bands: int
    white_bands: int


@dataclass(frozen=True)
class ScanSnapshot:
    ranges: np.ndarray
    angle_min: float
    angle_increment: float
    range_min: float
    range_max: float
    stamp_s: float


@dataclass(frozen=True)
class OdomSnapshot:
    x: float
    y: float
    yaw: float
    vx: float
    vy: float
    wz: float
    stamp_s: float


def _rgb_to_hsv_arrays(rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Pure-NumPy vectorized RGB [0..255] -> HSV (H in [0, 360), S, V in [0, 1])."""
    arr = rgb.astype(np.float32) / 255.0
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    cmax = np.maximum(np.maximum(r, g), b)
    cmin = np.minimum(np.minimum(r, g), b)
    delta = cmax - cmin

    h = np.zeros_like(cmax)
    nz = delta > 1e-6
    r_max = nz & (cmax == r)
    g_max = nz & (cmax == g) & (~r_max)
    b_max = nz & (~r_max) & (~g_max)
    h[r_max] = (60.0 * ((g[r_max] - b[r_max]) / delta[r_max])) % 360.0
    h[g_max] = 60.0 * ((b[g_max] - r[g_max]) / delta[g_max]) + 120.0
    h[b_max] = 60.0 * ((r[b_max] - g[b_max]) / delta[b_max]) + 240.0

    s = np.where(cmax > 1e-6, delta / np.maximum(cmax, 1e-6), 0.0)
    return h, s, cmax


def _largest_component_bbox(
    mask: np.ndarray,
    *,
    cell: int = 4,
    min_w: int = 24,
    min_h: int = 24,
    min_area: int = 160,
    min_aspect: float = 0.50,
    max_aspect: float = 1.75,
) -> tuple[int, int, int, int, int] | None:
    """Fast pure-NumPy 4x4 grid connected-component search returning (x0, y0, x1, y1, pixel_count)."""
    h, w = mask.shape
    gh = h // cell
    gw = w // cell
    if gh == 0 or gw == 0:
        return None
    trimmed = mask[: gh * cell, : gw * cell]
    grid = trimmed.reshape(gh, cell, gw, cell).any(axis=(1, 3))
    if not np.any(grid):
        return None

    visited = np.zeros((gh, gw), dtype=bool)
    best: tuple[int, int, int, int, int] | None = None
    best_area = 0

    ys, xs = np.where(grid)
    for start_y, start_x in zip(ys.tolist(), xs.tolist()):
        if visited[start_y, start_x]:
            continue
        q: deque[tuple[int, int]] = deque([(start_y, start_x)])
        visited[start_y, start_x] = True
        min_gy = max_gy = start_y
        min_gx = max_gx = start_x
        while q:
            cy, cx = q.popleft()
            if cy < min_gy:
                min_gy = cy
            if cy > max_gy:
                max_gy = cy
            if cx < min_gx:
                min_gx = cx
            if cx > max_gx:
                max_gx = cx
            for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                if 0 <= ny < gh and 0 <= nx < gw and not visited[ny, nx] and grid[ny, nx]:
                    visited[ny, nx] = True
                    q.append((ny, nx))

        ry0 = max(0, min_gy * cell)
        ry1 = min(h, (max_gy + 1) * cell)
        rx0 = max(0, min_gx * cell)
        rx1 = min(w, (max_gx + 1) * cell)
        sub = mask[ry0:ry1, rx0:rx1]
        sy, sx = np.where(sub)
        area = int(sx.size)
        if area < min_area:
            continue
        x0 = rx0 + int(sx.min())
        x1 = rx0 + int(sx.max())
        y0 = ry0 + int(sy.min())
        y1 = ry0 + int(sy.max())
        bw = x1 - x0 + 1
        bh = y1 - y0 + 1
        if bw < min_w or bh < min_h:
            continue
        aspect = bw / float(bh)
        if not (min_aspect <= aspect <= max_aspect):
            continue
        if area > best_area:
            best_area = area
            best = (x0, y0, x1, y1, area)
    return best


class CityVisionPerception:
    """Pure NumPy visual perception for lane lines, traffic lights, stop lines, and road signs."""

    REF_W = 640.0
    REF_H = 480.0

    @staticmethod
    def _roi_bounds(
        h: int, w: int, y0_ref: int, y1_ref: int, x0_ref: int, x1_ref: int
    ) -> tuple[int, int, int, int]:
        sy = h / CityVisionPerception.REF_H
        sx = w / CityVisionPerception.REF_W
        y0 = max(0, min(h, int(round(y0_ref * sy))))
        y1 = max(y0, min(h, int(round(y1_ref * sy))))
        x0 = max(0, min(w, int(round(x0_ref * sx))))
        x1 = max(x0, min(w, int(round(x1_ref * sx))))
        return y0, y1, x0, x1

    @staticmethod
    def detect_stop_line(rgb: np.ndarray) -> StopLineDetection:
        if rgb.ndim != 3 or rgb.shape[0] < 16 or rgb.shape[1] < 16:
            return StopLineDetection(False, 0.0, 0.0, 0, 0)
        h, w = rgb.shape[:2]
        sx, sy = w / CityVisionPerception.REF_W, h / CityVisionPerception.REF_H
        s_area = sx * sy
        y0, y1, x0, x1 = CityVisionPerception._roi_bounds(h, w, 255, 465, 60, 580)
        if y1 <= y0 or x1 <= x0:
            return StopLineDetection(False, 0.0, 0.0, 0, 0)
        roi = rgb[y0:y1, x0:x1].astype(np.float32)
        r, g, b = roi[:, :, 0], roi[:, :, 1], roi[:, :, 2]
        red_mask = (r > 185.0) & (g < 70.0) & (b < 70.0) & ((r - g) > 130.0)
        ys, xs = np.where(red_mask)
        count = int(xs.size)
        min_count = max(80, int(round(2200 * s_area)))
        if count < min_count:
            return StopLineDetection(False, 0.0, 0.0, 0, count)
        span_u = int(xs.max() - xs.min()) + 1
        min_span = max(32, int(round(260 * sx)))
        # A real horizontal stop line spans most of the road width in the lower image.
        if span_u < min_span:
            return StopLineDetection(False, 0.0, 0.0, span_u, count)
        med_v = float(np.median(ys)) + float(y0)
        max_v = float(np.percentile(ys, 90)) + float(y0)
        return StopLineDetection(True, med_v, max_v, span_u, count)

    @staticmethod
    def detect_traffic_light(rgb: np.ndarray) -> TrafficLightDetection:
        if rgb.ndim != 3 or rgb.shape[0] < 16 or rgb.shape[1] < 16:
            return TrafficLightDetection("none", 0, 0, 0)
        h, w = rgb.shape[:2]
        s_area = (w / CityVisionPerception.REF_W) * (h / CityVisionPerception.REF_H)
        y0, y1, x0, x1 = CityVisionPerception._roi_bounds(h, w, 12, 192, 180, 560)
        if y1 <= y0 or x1 <= x0:
            return TrafficLightDetection("none", 0, 0, 0)
        roi = rgb[y0:y1, x0:x1]
        hv, sv, vv = _rgb_to_hsv_arrays(roi)
        bright_sat = (sv > 0.58) & (vv > 0.72)
        red_px = int(np.sum(bright_sat & ((hv < 18.0) | (hv > 342.0))))
        yellow_px = int(np.sum(bright_sat & (hv >= 34.0) & (hv <= 65.0)))
        green_px = int(np.sum(bright_sat & (hv >= 95.0) & (hv <= 160.0)))

        counts = {"red": red_px, "yellow": yellow_px, "green": green_px}
        best_state = max(counts, key=lambda k: counts[k])
        min_px = max(12, int(round(80 * s_area)))
        if counts[best_state] < min_px:
            return TrafficLightDetection("none", red_px, yellow_px, green_px)
        return TrafficLightDetection(best_state, red_px, yellow_px, green_px)

    @staticmethod
    def detect_blue_sign(rgb: np.ndarray) -> BlueSignDetection | None:
        if rgb.ndim != 3 or rgb.shape[0] < 16 or rgb.shape[1] < 16:
            return None
        h, w = rgb.shape[:2]
        sx, sy = w / CityVisionPerception.REF_W, h / CityVisionPerception.REF_H
        s_lin = min(sx, sy)
        s_area = sx * sy
        y0_roi, y1_roi, _, _ = CityVisionPerception._roi_bounds(h, w, 35, 255, 0, 640)
        if y1_roi <= y0_roi:
            return None
        sub = rgb[y0_roi:y1_roi, :].astype(np.float32)
        r, g, b = sub[:, :, 0], sub[:, :, 1], sub[:, :, 2]
        blue_mask = (b > 110.0) & (r < 48.0) & ((b - g) > 68.0) & ((b - r) > 102.0)
        comp = _largest_component_bbox(
            blue_mask,
            cell=max(1, int(round(4 * s_lin))),
            min_w=max(10, int(round(26 * sx))),
            min_h=max(10, int(round(26 * sy))),
            min_area=max(35, int(round(200 * s_area))),
            min_aspect=0.60,
            max_aspect=1.55,
        )
        if comp is None:
            return None
        x0, y0_rel, x1, y1_rel, area = comp
        y0 = y0_rel + y0_roi
        y1 = y1_rel + y0_roi
        bw = x1 - x0 + 1
        bh = y1 - y0 + 1
        patch = rgb[y0 : y1 + 1, x0 : x1 + 1].astype(np.float32)
        pr, pg, pb = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
        is_white = (pr > 175.0) & (pg > 175.0) & (pb > 175.0) & (np.abs(pr - pb) < 42.0)
        is_blue = (pb > 105.0) & (pr < 60.0) & ((pb - pg) > 55.0)

        us = (np.arange(bw, dtype=np.float32) + 0.5) / float(bw) - 0.5
        vs = 0.5 - (np.arange(bh, dtype=np.float32) + 0.5) / float(bh)
        u_grid, v_grid = np.meshgrid(us, vs)

        def _frac(mask_arr: np.ndarray, region: np.ndarray) -> float:
            return float(np.mean(mask_arr[region])) if np.any(region) else 0.0

        corners = (
            (np.abs(u_grid) > 0.36)
            & (np.abs(v_grid) > 0.36)
            & (np.abs(u_grid) < 0.47)
            & (np.abs(v_grid) < 0.47)
        )
        corner_blue = _frac(is_blue, corners)
        top_c = _frac(is_white, (np.abs(u_grid) <= 0.08) & (v_grid >= 0.22) & (v_grid <= 0.36))
        low_c = _frac(is_white, (np.abs(u_grid) <= 0.08) & (v_grid >= -0.28) & (v_grid <= -0.08))
        low_l = _frac(
            is_white, (u_grid >= -0.25) & (u_grid <= -0.09) & (v_grid >= -0.28) & (v_grid <= -0.08)
        )
        up_l = _frac(
            is_white, (u_grid >= -0.25) & (u_grid <= -0.08) & (v_grid >= 0.08) & (v_grid <= 0.28)
        )
        right_h = _frac(
            is_white, (u_grid >= 0.12) & (u_grid <= 0.28) & (v_grid >= 0.03) & (v_grid <= 0.17)
        )

        kind = "unknown"
        if corner_blue >= 0.22 and low_l >= 0.40 and up_l >= 0.40 and low_c <= 0.25:
            kind = "parking"
        elif corner_blue < 0.22 and low_c >= 0.35 and top_c >= 0.25 and low_l <= 0.25:
            kind = "straight"
        elif (
            corner_blue < 0.22
            and low_l >= 0.35
            and right_h >= 0.40
            and low_c <= 0.25
            and up_l <= 0.35
        ):
            kind = "right_turn"

        return BlueSignDetection(
            kind=kind,
            bbox=(x0, y0, x1, y1),
            width_px=bw,
            height_px=bh,
            u_center=0.5 * (x0 + x1),
            area_px=area,
            features={
                "corner_blue": round(corner_blue, 3),
                "top_c": round(top_c, 3),
                "low_c": round(low_c, 3),
                "low_l": round(low_l, 3),
                "up_l": round(up_l, 3),
                "right_h": round(right_h, 3),
            },
        )

    @staticmethod
    def detect_construction_sign(rgb: np.ndarray) -> ConstructionSignDetection:
        if rgb.ndim != 3 or rgb.shape[0] < 16 or rgb.shape[1] < 16:
            return ConstructionSignDetection(False, None, 0, 0.0)
        h, w = rgb.shape[:2]
        sx, sy = w / CityVisionPerception.REF_W, h / CityVisionPerception.REF_H
        s_lin = min(sx, sy)
        s_area = sx * sy
        # Strictly above road-plane horizon (v <= 184/480) to prevent yellow road tape false positives.
        y0_roi, y1_roi, _, _ = CityVisionPerception._roi_bounds(h, w, 40, 185, 0, 640)
        if y1_roi <= y0_roi:
            return ConstructionSignDetection(False, None, 0, 0.0)
        sub = rgb[y0_roi:y1_roi, :].astype(np.float32)
        r, g, b = sub[:, :, 0], sub[:, :, 1], sub[:, :, 2]
        amber = (r > 175.0) & (g > 115.0) & (b < 68.0) & ((r - g) > 32.0)
        comp = _largest_component_bbox(
            amber,
            cell=max(1, int(round(4 * s_lin))),
            min_w=max(8, int(round(22 * sx))),
            min_h=max(8, int(round(20 * sy))),
            min_area=max(30, int(round(180 * s_area))),
            min_aspect=0.65,
            max_aspect=1.65,
        )
        if comp is None:
            return ConstructionSignDetection(False, None, int(np.sum(amber)), 0.0)
        x0, y0_rel, x1, y1_rel, area = comp
        y0 = y0_rel + y0_roi
        y1 = y1_rel + y0_roi
        patch = rgb[y0 : y1 + 1, x0 : x1 + 1].astype(np.float32)
        dark = (patch[:, :, 0] < 85.0) & (patch[:, :, 1] < 85.0) & (patch[:, :, 2] < 90.0)
        dark_frac = float(np.mean(dark))
        detected = dark_frac >= 0.12
        return ConstructionSignDetection(detected, (x0, y0, x1, y1), area, round(dark_frac, 3))

    @staticmethod
    def detect_orange_cones_ahead(rgb: np.ndarray) -> int:
        """Count high-visibility orange-red construction cone pixels in center ahead ROI."""
        if rgb.ndim != 3 or rgb.shape[0] < 16 or rgb.shape[1] < 16:
            return 0
        h, w = rgb.shape[:2]
        y0, y1, x0, x1 = CityVisionPerception._roi_bounds(h, w, 70, 255, 190, 450)
        if y1 <= y0 or x1 <= x0:
            return 0
        roi = rgb[y0:y1, x0:x1].astype(np.float32)
        r, g, b = roi[:, :, 0], roi[:, :, 1], roi[:, :, 2]
        orange = (r > 125.0) & (g < 85.0) & (b < 50.0) & ((r - g) > 85.0) & ((r - b) > 105.0)
        return int(np.sum(orange))

    @staticmethod
    def _leftmost_stripe_x(
        xs: np.ndarray, ys: np.ndarray, *, gap_px: int = 32, min_px: int = 18
    ) -> tuple[float, float] | None:
        """Select the leftmost contiguous horizontal stripe in a band (ignores distant cross-street markings)."""
        if xs.size < min_px:
            return None
        order = np.argsort(xs)
        sx = xs[order]
        sy = ys[order]
        breaks = np.where(np.diff(sx) > gap_px)[0]
        starts = np.concatenate(([0], breaks + 1))
        ends = np.concatenate((breaks + 1, [sx.size]))
        for s_idx, e_idx in zip(starts.tolist(), ends.tolist()):
            if (e_idx - s_idx) >= min_px:
                return float(np.median(sx[s_idx:e_idx])), float(np.median(sy[s_idx:e_idx]))
        return None

    @staticmethod
    def detect_lane(
        rgb: np.ndarray,
        intrinsics: CameraIntrinsics,
        *,
        use_white: bool = True,
    ) -> LaneObservation:
        """Estimate normalized lateral/lookahead lane error using pinhole ground projection."""
        if rgb.ndim != 3 or rgb.shape[0] < 16 or rgb.shape[1] < 16:
            return LaneObservation(False, 0.0, 0.0, 0, 0)
        h, w = rgb.shape[:2]
        sx, sy = w / CityVisionPerception.REF_W, h / CityVisionPerception.REF_H
        s_area = sx * sy
        v_horizon = intrinsics.cy - intrinsics.fy * math.tan(CAM_PITCH_RAD)
        scale_half_w = LANE_HALF_WIDTH_M / CAM_HEIGHT_M

        ref_bands = ((212, 232), (232, 254), (254, 276), (276, 300))
        gap_px = max(8, int(round(32 * sx)))
        min_px = max(5, int(round(18 * s_area)))
        min_exp_hw = max(12.0, 35.0 * sx)
        fallback_w_start = 280.0 * sx
        far_errs: list[float] = []
        near_errs: list[float] = []
        yellow_bands = 0
        white_bands = 0

        for idx, (rv0, rv1) in enumerate(ref_bands):
            v0, v1, _, _ = CityVisionPerception._roi_bounds(h, w, rv0, rv1, 0, 640)
            if v1 <= v0:
                continue
            strip = rgb[v0:v1, :].astype(np.float32)
            r, g, b = strip[:, :, 0], strip[:, :, 1], strip[:, :, 2]
            yel = (r > 185.0) & (g > 135.0) & (b < 78.0) & ((r - b) > 125.0)
            wht = (
                (r > 210.0)
                & (g > 210.0)
                & (b > 210.0)
                & (np.abs(r - g) < 24.0)
                & (np.abs(r - b) < 24.0)
            )
            yy, yx = np.where(yel)
            u_y: float | None = None
            v_y_mid = 0.5 * (v0 + v1)
            y_stripe = CityVisionPerception._leftmost_stripe_x(yx, yy, gap_px=gap_px, min_px=min_px)
            if y_stripe is not None:
                u_y, y_rel_v = y_stripe
                v_y_mid = y_rel_v + v0
                yellow_bands += 1

            exp_hw = max(min_exp_hw, scale_half_w * max(4.0 * sy, v_y_mid - v_horizon))

            u_w: float | None = None
            if use_white:
                w_start = int(
                    min(w - 1, max(0.0, (u_y + 0.85 * exp_hw) if u_y is not None else fallback_w_start))
                )
                wy, wx = np.where(wht[:, w_start:])
                w_stripe = CityVisionPerception._leftmost_stripe_x(wx, wy, gap_px=gap_px, min_px=min_px)
                if w_stripe is not None:
                    u_w = w_stripe[0] + w_start
                    if u_y is None:
                        v_w_mid = w_stripe[1] + v0
                        exp_hw = max(min_exp_hw, scale_half_w * max(4.0 * sy, v_w_mid - v_horizon))
                    white_bands += 1

            center_u: float | None = None
            if u_y is not None and u_w is not None:
                width_obs = u_w - u_y
                if 1.35 * exp_hw <= width_obs <= 2.55 * exp_hw:
                    center_u = 0.5 * (u_y + u_w)
                else:
                    # Right white line is diverging (e.g., T-junction fillet or parking opening): trust outer yellow.
                    center_u = u_y + exp_hw
            elif u_y is not None:
                center_u = u_y + exp_hw
            elif u_w is not None:
                center_u = u_w - exp_hw

            if center_u is not None:
                norm_err = (center_u - intrinsics.cx) / exp_hw
                if idx < 2:
                    far_errs.append(norm_err)
                else:
                    near_errs.append(norm_err)

        if not far_errs and not near_errs:
            return LaneObservation(False, 0.0, 0.0, yellow_bands, white_bands)
        err_far = float(np.mean(far_errs)) if far_errs else float(np.mean(near_errs))
        err_near = float(np.mean(near_errs)) if near_errs else err_far
        return LaneObservation(True, err_far, err_near, yellow_bands, white_bands)


def _scan_sector_min(
    scan: ScanSnapshot,
    center_deg: float,
    half_cone_deg: float,
    *,
    reject_single_outlier: bool = True,
) -> float:
    """Return sector clearance (m), rejecting a single-ray near-field speckle when >= 5 valid rays exist."""
    arr = np.asarray(scan.ranges, dtype=np.float64)
    if arr.size == 0 or half_cone_deg <= 0.0:
        return math.inf
    if not reject_single_outlier:
        return directional_clearance(
            arr,
            scan.angle_min,
            scan.angle_increment,
            scan.range_min,
            scan.range_max,
            math.radians(center_deg),
            math.radians(half_cone_deg),
        )
    angles = float(scan.angle_min) + np.arange(arr.size, dtype=np.float64) * float(scan.angle_increment)
    diff = ((angles - math.radians(center_deg) + math.pi) % (2.0 * math.pi)) - math.pi
    valid = (
        np.isfinite(arr)
        & (arr >= float(scan.range_min))
        & (arr <= float(scan.range_max))
        & (np.abs(diff) <= math.radians(half_cone_deg))
    )
    vals = arr[valid]
    if vals.size == 0:
        return math.inf
    if vals.size >= 5:
        return float(np.partition(vals, 1)[1])
    return float(np.min(vals))


def _project_relative(anchor: tuple[float, float, float], odom: OdomSnapshot) -> tuple[float, float, float]:
    """Return (forward_m, left_m, yaw_err_rad) of odom relative to anchor pose."""
    ax, ay, ayaw = anchor
    dx = odom.x - ax
    dy = odom.y - ay
    c, s = math.cos(ayaw), math.sin(ayaw)
    fwd = c * dx + s * dy
    left = -s * dx + c * dy
    dyaw = wrap_angle(odom.yaw - ayaw)
    return fwd, left, dyaw


@dataclass
class DriverConfig:
    cruise_speed_m_s: float = 0.22
    turn_speed_m_s: float = 0.19
    strafe_speed_m_s: float = 0.18
    bypass_strafe_m: float = 0.60
    parking_strafe_m: float = 0.60
    junction_turn_radius_m: float = 0.55
    junction_enter_m: float = 0.25
    post_bypass_cruise_m: float = 0.55
    stop_on_complete: bool = True
    max_angular_z_rad_s: float = 1.10


@dataclass
class DriverStatus:
    state: str = "WAIT_SENSORS"
    mission_outcome: str = ""
    traffic_light_saw_red: bool = False
    traffic_light_saw_yellow: bool = False
    traffic_light_cleared_green: bool = False
    junction_decision: str = ""
    construction_sign_seen: bool = False
    construction_bypass_completed: bool = False
    parking_sign_seen: bool = False
    parking_completed: bool = False
    laps_completed: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)


class CityAutonomousController:
    """Pure sensor-driven Camera + LiDAR + Odom finite-state autonomous driving controller."""

    def __init__(self, config: DriverConfig | None = None) -> None:
        self.cfg = config or DriverConfig()
        self.vision = CityVisionPerception()
        self.status = DriverStatus()

        self._last_odom: OdomSnapshot | None = None
        self._last_frame_seq: int | None = None
        self._path_dist_m: float = 0.0
        self._south_stop_dist_m: float = 0.0
        self._west_stop_dist_m: float = 0.0

        self._tl_wait_logged: bool = False
        self._green_streak: int = 0
        self._sign_votes: Counter[str] = Counter()
        self._sign_frames_checked: int = 0
        self._sign_read_started_s: float | None = None

        self._turn_anchor: tuple[float, float, float] | None = None
        self._turn_accum_yaw: float = 0.0
        self._turn_prev_yaw: float = 0.0

        self._bypass_anchor: tuple[float, float, float] | None = None
        self._bypass_left_seen: bool = False
        self._bypass_clear_fwd_m: float | None = None
        self._post_bypass_start_dist_m: float = 0.0

        self._park_sign_streak: int = 0
        self._park_align_anchor: tuple[float, float, float] | None = None
        self._park_target_fwd_m: float = 0.0
        self._park_rem_smooth: float | None = None
        self._park_strafe_anchor: tuple[float, float, float] | None = None
        self._stop_entered_s: float | None = None
        self._last_lane_wz: float = 0.0

    def _record_event(self, event: str, now_s: float, **details: Any) -> None:
        self.status.events.append({"t": round(float(now_s), 3), "event": event, **details})

    def _update_path_distance(self, odom: OdomSnapshot) -> None:
        if self._last_odom is not None:
            step = math.hypot(odom.x - self._last_odom.x, odom.y - self._last_odom.y)
            if step < 0.5:  # guard against sim reset jumps
                self._path_dist_m += step
        self._last_odom = odom

    def _lane_keep_cmd(
        self,
        lane: LaneObservation,
        speed: float,
        *,
        front_m: float,
        min_front_m: float = 0.24,
    ) -> tuple[float, float, float]:
        if front_m < min_front_m:
            return (0.0, 0.0, 0.0)
        if not lane.valid:
            # Brief fallback while crossing wide intersection gap: crawl straight with damped last turn.
            return (0.65 * speed, 0.0, 0.5 * self._last_lane_wz)
        wz = max(
            -self.cfg.max_angular_z_rad_s,
            min(self.cfg.max_angular_z_rad_s, -1.15 * lane.err_far),
        )
        vy = max(-0.12, min(0.12, -0.14 * lane.err_near))
        curve_scale = max(0.55, 1.0 - 0.45 * min(1.0, abs(lane.err_far)))
        vx = speed * curve_scale
        self._last_lane_wz = wz
        return (vx, vy, wz)

    def step(
        self,
        rgb: np.ndarray | None,
        intrinsics: CameraIntrinsics | None,
        scan: ScanSnapshot | None,
        odom: OdomSnapshot | None,
        now_s: float,
        *,
        frame_seq: int | None = None,
    ) -> tuple[float, float, float]:
        if rgb is None or scan is None or odom is None:
            return (0.0, 0.0, 0.0)
        is_new_frame = frame_seq is None or frame_seq != self._last_frame_seq
        if frame_seq is not None:
            self._last_frame_seq = frame_seq

        h_px, w_px = (rgb.shape[0], rgb.shape[1]) if rgb.ndim >= 2 else (480, 640)
        sx = max(float(w_px), 1.0) / CityVisionPerception.REF_W
        sy = max(float(h_px), 1.0) / CityVisionPerception.REF_H
        s_area = sx * sy

        cam = intrinsics or CameraIntrinsics(width=w_px, height=h_px)
        self._update_path_distance(odom)

        st = self.status.state
        if st == "WAIT_SENSORS":
            self.status.state = "APPROACH_SOUTH_STOP"
            self._record_event("sensors_ready", now_s)
            st = self.status.state

        if st == "COMPLETED":
            return (0.0, 0.0, 0.0)

        front_m = _scan_sector_min(scan, 0.0, 18.0)
        left_m = _scan_sector_min(scan, 90.0, 22.0)
        right_m = _scan_sector_min(scan, 270.0, 22.0)

        if st == "APPROACH_SOUTH_STOP":
            stop_line = self.vision.detect_stop_line(rgb)
            if stop_line.detected and (
                stop_line.max_v >= 330.0 * sy or stop_line.median_v >= 312.0 * sy
            ):
                self.status.state = "WAIT_TRAFFIC_LIGHT"
                self._green_streak = 0
                self._tl_wait_logged = False
                self._record_event("south_stop_line_reached", now_s, median_v=round(stop_line.median_v, 1))
                return (0.0, 0.0, 0.0)
            lane = self.vision.detect_lane(rgb, cam, use_white=True)
            return self._lane_keep_cmd(lane, self.cfg.cruise_speed_m_s, front_m=front_m)

        if st == "WAIT_TRAFFIC_LIGHT":
            tl = self.vision.detect_traffic_light(rgb)
            if tl.state == "red":
                if not self.status.traffic_light_saw_red or not self._tl_wait_logged:
                    self.status.traffic_light_saw_red = True
                    self._tl_wait_logged = True
                    self._record_event("traffic_light_wait", now_s, color="red")
                self._green_streak = 0
                return (0.0, 0.0, 0.0)
            if tl.state == "yellow":
                if not self.status.traffic_light_saw_yellow or not self._tl_wait_logged:
                    self.status.traffic_light_saw_yellow = True
                    self._tl_wait_logged = True
                    self._record_event("traffic_light_wait", now_s, color="yellow")
                self._green_streak = 0
                return (0.0, 0.0, 0.0)
            if tl.state == "green":
                if is_new_frame:
                    self._green_streak += 1
                if self._green_streak >= 2:
                    self.status.traffic_light_cleared_green = True
                    self._south_stop_dist_m = self._path_dist_m
                    self.status.state = "CROSS_SOUTH_AND_SW"
                    self._record_event(
                        "traffic_light_green_go",
                        now_s,
                        green_pixels=tl.green_pixels,
                    )
            return (0.0, 0.0, 0.0)

        if st == "CROSS_SOUTH_AND_SW":
            dist_since = self._path_dist_m - self._south_stop_dist_m
            if dist_since >= 1.65:
                stop_line = self.vision.detect_stop_line(rgb)
                if stop_line.detected and (
                    stop_line.max_v >= 332.0 * sy or stop_line.median_v >= 312.0 * sy
                ):
                    self.status.state = "READ_JUNCTION_SIGN"
                    self._sign_votes.clear()
                    self._sign_frames_checked = 0
                    self._sign_read_started_s = now_s
                    self._west_stop_dist_m = self._path_dist_m
                    self._record_event(
                        "west_stop_line_reached",
                        now_s,
                        dist_since_south=round(dist_since, 3),
                    )
                    return (0.0, 0.0, 0.0)
            lane = self.vision.detect_lane(rgb, cam, use_white=True)
            return self._lane_keep_cmd(lane, self.cfg.cruise_speed_m_s, front_m=front_m)

        if st == "READ_JUNCTION_SIGN":
            if is_new_frame:
                self._sign_frames_checked += 1
                sign = self.vision.detect_blue_sign(rgb)
                if sign is not None and sign.kind in ("straight", "right_turn"):
                    self._sign_votes[sign.kind] += 1
            elapsed = (
                0.0
                if self._sign_read_started_s is None
                else max(0.0, float(now_s) - self._sign_read_started_s)
            )
            top = self._sign_votes.most_common(1)
            decided: str | None = None
            if top and top[0][1] >= 3:
                decided = top[0][0]
            elif elapsed >= 1.5 and top:
                decided = top[0][0]
            elif (elapsed >= 2.0 and self._sign_frames_checked >= 2) or elapsed >= 3.5:
                decided = "straight"
            if decided is not None:
                self.status.junction_decision = decided
                self._record_event(
                    "west_junction_sign_classified",
                    now_s,
                    decision=decided,
                    votes=dict(self._sign_votes),
                )
                if decided == "straight":
                    self.status.state = "PASS_WEST_STRAIGHT"
                else:
                    self._turn_anchor = (odom.x, odom.y, odom.yaw)
                    self.status.state = "WEST_RIGHT_TURN_ENTER"
            return (0.0, 0.0, 0.0)

        # ---- Scenario A branch: Straight -> NW corner -> North construction bypass ----
        if st == "PASS_WEST_STRAIGHT":
            dist_since = self._path_dist_m - self._west_stop_dist_m
            if dist_since >= 0.95:
                self.status.state = "APPROACH_NORTH_CONSTRUCTION"
                self._record_event("west_junction_cleared_straight", now_s)
            # Follow outer yellow line exclusively while passing Central Street right-hand opening.
            lane = self.vision.detect_lane(rgb, cam, use_white=False)
            return self._lane_keep_cmd(lane, self.cfg.cruise_speed_m_s, front_m=front_m)

        if st == "APPROACH_NORTH_CONSTRUCTION":
            dist_since_west = self._path_dist_m - self._west_stop_dist_m
            if dist_since_west >= 1.60:
                csign = self.vision.detect_construction_sign(rgb)
                if csign.detected and not self.status.construction_sign_seen:
                    self.status.construction_sign_seen = True
                    self._record_event(
                        "construction_sign_detected",
                        now_s,
                        amber_pixels=csign.amber_pixels,
                        dark_frac=csign.dark_interior_frac,
                    )
                cones_px = self.vision.detect_orange_cones_ahead(rgb)
                cones_thresh = max(80, int(round(400 * s_area)))
                if (
                    front_m <= 0.58
                    and right_m >= 0.72
                    and (self.status.construction_sign_seen or cones_px >= cones_thresh)
                ):
                    self._bypass_anchor = (odom.x, odom.y, odom.yaw)
                    self._bypass_left_seen = False
                    self._bypass_clear_fwd_m = None
                    self.status.state = "BYPASS_STRAFE_IN"
                    self._record_event(
                        "construction_bypass_start",
                        now_s,
                        front_m=round(front_m, 3),
                        right_m=round(right_m, 3),
                        sign_seen=self.status.construction_sign_seen,
                        cones_px=cones_px,
                    )
                    return (0.0, 0.0, 0.0)
            lane = self.vision.detect_lane(rgb, cam, use_white=True)
            return self._lane_keep_cmd(lane, self.cfg.cruise_speed_m_s, front_m=front_m)

        if st == "BYPASS_STRAFE_IN":
            assert self._bypass_anchor is not None
            fwd, left, dyaw = _project_relative(self._bypass_anchor, odom)
            if (-left) >= self.cfg.bypass_strafe_m or right_m < 0.24:
                self.status.state = "BYPASS_DRIVE_PAST"
                self._record_event(
                    "construction_bypass_strafe_in_done",
                    now_s,
                    lateral_m=round(left, 3),
                    right_m=round(right_m, 3),
                )
                return (0.0, 0.0, 0.0)
            vx = max(-0.08, min(0.08, -1.2 * fwd))
            vy = -self.cfg.strafe_speed_m_s
            wz = max(-0.8, min(0.8, -2.2 * dyaw))
            return (vx, vy, wz)

        if st == "BYPASS_DRIVE_PAST":
            assert self._bypass_anchor is not None
            fwd, left, dyaw = _project_relative(self._bypass_anchor, odom)
            left_bypass_m = _scan_sector_min(scan, 85.0, 18.0)
            if left_bypass_m < 0.74:
                self._bypass_left_seen = True
            if self._bypass_left_seen and left_bypass_m >= 0.80:
                if self._bypass_clear_fwd_m is None:
                    self._bypass_clear_fwd_m = fwd
            elif left_bypass_m < 0.76:
                self._bypass_clear_fwd_m = None

            cleared_margin = (
                self._bypass_clear_fwd_m is not None and (fwd - self._bypass_clear_fwd_m) >= 0.08
            )
            if cleared_margin or fwd >= 1.35 or front_m < 0.45:
                self.status.state = "BYPASS_STRAFE_OUT"
                self._record_event(
                    "construction_bypass_past_cones",
                    now_s,
                    fwd_m=round(fwd, 3),
                    left_m=round(left_bypass_m, 3),
                    lidar_cleared=bool(cleared_margin),
                )
                return (0.0, 0.0, 0.0)
            vx = self.cfg.turn_speed_m_s
            vy = max(-0.10, min(0.10, 1.3 * (-self.cfg.bypass_strafe_m - left)))
            wz = max(-0.8, min(0.8, -2.2 * dyaw))
            return (vx, vy, wz)

        if st == "BYPASS_STRAFE_OUT":
            assert self._bypass_anchor is not None
            _fwd, left, dyaw = _project_relative(self._bypass_anchor, odom)
            if left >= -0.02 or left_m < 0.24:
                self.status.construction_bypass_completed = True
                self._post_bypass_start_dist_m = self._path_dist_m
                self.status.state = "POST_BYPASS_CRUISE"
                self._record_event(
                    "construction_bypass_merged_back",
                    now_s,
                    lateral_m=round(left, 3),
                    left_m=round(left_m, 3),
                )
                return (0.0, 0.0, 0.0)
            vy = self.cfg.strafe_speed_m_s
            wz = max(-0.8, min(0.8, -2.2 * dyaw))
            return (0.0, vy, wz)

        if st == "POST_BYPASS_CRUISE":
            post_dist = self._path_dist_m - self._post_bypass_start_dist_m
            if self.cfg.stop_on_complete and post_dist >= self.cfg.post_bypass_cruise_m:
                self.status.laps_completed += 1
                self.status.mission_outcome = "bypass_complete"
                self._stop_entered_s = now_s
                self.status.state = "STOPPING_COMPLETE"
                self._record_event("scenario_a_complete", now_s)
                return (0.0, 0.0, 0.0)
            if (not self.cfg.stop_on_complete) and post_dist >= 2.20:
                # Safely onto East/SE side of loop: cycle back to obey South traffic light & West sign on next lap.
                self.status.laps_completed += 1
                self._green_streak = 0
                self._tl_wait_logged = False
                self._sign_votes.clear()
                self._sign_frames_checked = 0
                self._bypass_anchor = None
                self._bypass_left_seen = False
                self._bypass_clear_fwd_m = None
                self.status.construction_sign_seen = False
                self.status.state = "APPROACH_SOUTH_STOP"
                self._record_event(
                    "continuous_lap_cycle",
                    now_s,
                    laps_completed=self.status.laps_completed,
                    post_dist_m=round(post_dist, 3),
                )
            lane = self.vision.detect_lane(rgb, cam, use_white=True)
            return self._lane_keep_cmd(lane, self.cfg.cruise_speed_m_s, front_m=front_m)

        # ---- Scenario B branch: West Right Turn -> Central Street -> Parking Bay ----
        if st == "WEST_RIGHT_TURN_ENTER":
            assert self._turn_anchor is not None
            fwd, _left, _dyaw = _project_relative(self._turn_anchor, odom)
            if fwd >= self.cfg.junction_enter_m:
                self._turn_accum_yaw = 0.0
                self._turn_prev_yaw = odom.yaw
                self.status.state = "WEST_RIGHT_TURN_ARC"
                self._record_event("west_right_turn_arc_start", now_s, enter_m=round(fwd, 3))
                return (self.cfg.turn_speed_m_s, 0.0, -self.cfg.turn_speed_m_s / self.cfg.junction_turn_radius_m)
            lane = self.vision.detect_lane(rgb, cam, use_white=False)
            return self._lane_keep_cmd(lane, self.cfg.turn_speed_m_s, front_m=front_m)

        if st == "WEST_RIGHT_TURN_ARC":
            self._turn_accum_yaw += wrap_angle(odom.yaw - self._turn_prev_yaw)
            self._turn_prev_yaw = odom.yaw
            if self._turn_accum_yaw <= -math.radians(88.0):
                self._park_sign_streak = 0
                self._park_rem_smooth = None
                self.status.state = "CENTRAL_CRUISE_TO_PARKING"
                self._record_event(
                    "entered_central_street",
                    now_s,
                    turned_deg=round(math.degrees(self._turn_accum_yaw), 1),
                )
                return (self.cfg.turn_speed_m_s, 0.0, 0.0)
            if front_m < 0.24:
                return (0.0, 0.0, 0.0)
            wz = -self.cfg.turn_speed_m_s / self.cfg.junction_turn_radius_m
            return (self.cfg.turn_speed_m_s, 0.0, wz)

        if st == "CENTRAL_CRUISE_TO_PARKING":
            if is_new_frame:
                sign = self.vision.detect_blue_sign(rgb)
                if sign is not None and sign.kind == "parking" and sign.height_px >= max(14, int(round(38 * sy))):
                    self._park_sign_streak += 1
                    if self._park_sign_streak >= 2:
                        self.status.parking_sign_seen = True
                        rem_x = self._estimate_remaining_to_parking_bay(sign, cam)
                        self._park_rem_smooth = rem_x
                        self._park_align_anchor = (odom.x, odom.y, odom.yaw)
                        self._park_target_fwd_m = max(0.02, rem_x)
                        self.status.state = "PARKING_ALIGN"
                        self._record_event(
                            "parking_sign_detected",
                            now_s,
                            height_px=sign.height_px,
                            est_rem_m=round(rem_x, 3),
                        )
                else:
                    self._park_sign_streak = 0
            lane = self.vision.detect_lane(rgb, cam, use_white=False)
            return self._lane_keep_cmd(lane, self.cfg.turn_speed_m_s, front_m=front_m)

        if st == "PARKING_ALIGN":
            assert self._park_align_anchor is not None
            if is_new_frame:
                sign = self.vision.detect_blue_sign(rgb)
                if (
                    sign is not None
                    and sign.kind == "parking"
                    and sign.height_px >= max(16, int(round(42 * sy)))
                    and sign.bbox[2] < cam.width - max(6, int(round(14 * sx)))
                ):
                    rem_vis = self._estimate_remaining_to_parking_bay(sign, cam)
                    if self._park_rem_smooth is None:
                        self._park_rem_smooth = rem_vis
                    else:
                        self._park_rem_smooth = 0.65 * self._park_rem_smooth + 0.35 * rem_vis
                    self._park_align_anchor = (odom.x, odom.y, odom.yaw)
                    self._park_target_fwd_m = max(0.0, self._park_rem_smooth)

            fwd, _left, _dyaw = _project_relative(self._park_align_anchor, odom)
            rem_now = self._park_target_fwd_m - fwd
            if rem_now <= 0.02 and right_m >= 0.68:
                self._park_strafe_anchor = (odom.x, odom.y, odom.yaw)
                self.status.state = "PARKING_STRAFE_IN"
                self._record_event(
                    "parking_bay_aligned",
                    now_s,
                    right_m=round(right_m, 3),
                    rem_m=round(rem_now, 3),
                )
                return (0.0, 0.0, 0.0)
            if rem_now < -0.25:
                self.status.mission_outcome = "parking_aborted"
                self._stop_entered_s = now_s
                self.status.state = "STOPPING_COMPLETE"
                self._record_event(
                    "parking_align_overshoot_stop",
                    now_s,
                    right_m=round(right_m, 3),
                    rem_m=round(rem_now, 3),
                )
                return (0.0, 0.0, 0.0)
            lane = self.vision.detect_lane(rgb, cam, use_white=False)
            spd = max(0.10, min(0.16, 0.55 * max(0.0, rem_now) + 0.08))
            return self._lane_keep_cmd(lane, spd, front_m=front_m)

        if st == "PARKING_STRAFE_IN":
            assert self._park_strafe_anchor is not None
            fwd, left, dyaw = _project_relative(self._park_strafe_anchor, odom)
            if (-left) >= self.cfg.parking_strafe_m or right_m < 0.22:
                self.status.parking_completed = True
                self.status.mission_outcome = "parked"
                self._stop_entered_s = now_s
                self.status.state = "STOPPING_COMPLETE"
                self._record_event(
                    "parking_bay_entered",
                    now_s,
                    lateral_m=round(left, 3),
                    right_m=round(right_m, 3),
                )
                return (0.0, 0.0, 0.0)
            vx = max(-0.08, min(0.08, -1.4 * fwd))
            vy = -self.cfg.strafe_speed_m_s
            wz = max(-0.8, min(0.8, -2.4 * dyaw))
            return (vx, vy, wz)

        if st == "STOPPING_COMPLETE":
            elapsed = (
                0.0
                if self._stop_entered_s is None
                else max(0.0, float(now_s) - self._stop_entered_s)
            )
            still = abs(odom.vx) < 0.025 and abs(odom.vy) < 0.025 and abs(odom.wz) < 0.05
            if (elapsed >= 0.30 and still) or elapsed >= 1.5:
                self.status.state = "COMPLETED"
                self._record_event("mission_stopped_cleanly", now_s, outcome=self.status.mission_outcome)
            return (0.0, 0.0, 0.0)

        return (0.0, 0.0, 0.0)

    @staticmethod
    def _estimate_remaining_to_parking_bay(sign: BlueSignDetection, cam: CameraIntrinsics) -> float:
        """Estimate horizontal distance along Central Street from base_link to bay center (0.40 m before sign)."""
        depth_opt = (cam.fy * PARKING_SIGN_HEIGHT_M) / max(float(sign.height_px), 1.0)
        dz_sign = PARKING_SIGN_CENTER_Z_M - CAM_HEIGHT_M
        dx_cam_to_sign = (depth_opt + dz_sign * math.sin(CAM_PITCH_RAD)) / math.cos(CAM_PITCH_RAD)
        return dx_cam_to_sign + CAM_FORWARD_OFFSET_M - PARKING_BAY_BEFORE_SIGN_M


class CityAutonomousDriverNode:
    """Pure ROS 2 Jazzy node wrapper around CityAutonomousController (isolated rclpy.Context)."""

    def __init__(
        self,
        *,
        config: DriverConfig | None = None,
        use_sim_time: bool = True,
        rate_hz: float = 15.0,
        node_name: str = "lekiwi_city_autonomous_driver",
    ) -> None:
        self.controller = CityAutonomousController(config)
        self.use_sim_time = bool(use_sim_time)
        self.rate_hz = max(2.0, float(rate_hz))
        self.node_name = str(node_name)

        self._lock = threading.RLock()
        self._latest_rgb: np.ndarray | None = None
        self._latest_cam_info: CameraIntrinsics | None = None
        self._latest_scan: ScanSnapshot | None = None
        self._latest_odom: OdomSnapshot | None = None
        self._frame_count: int = 0
        self._captured_frames: dict[str, np.ndarray] = {}
        self._prev_state: str = "WAIT_SENSORS"

        self._ctx: Any = None
        self._node: Any = None
        self._executor: Any = None
        self._cmd_pub: Any = None
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []

    @property
    def status(self) -> DriverStatus:
        with self._lock:
            return self.controller.status

    @property
    def captured_frames(self) -> dict[str, np.ndarray]:
        with self._lock:
            return {k: v.copy() for k, v in self._captured_frames.items()}

    def start(self) -> None:
        import rclpy
        from geometry_msgs.msg import TwistStamped
        from nav_msgs.msg import Odometry
        from rclpy.context import Context
        from rclpy.executors import SingleThreadedExecutor
        from rclpy.parameter import Parameter
        from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
        from sensor_msgs.msg import CameraInfo, Image as RosImage, LaserScan

        self._stop_event.clear()
        ctx = Context()
        rclpy.init(args=None, context=ctx)
        node = None
        executor = None
        try:
            node = rclpy.create_node(
                self.node_name,
                context=ctx,
                parameter_overrides=[Parameter("use_sim_time", value=self.use_sim_time)],
            )
            sensor_qos = QoSProfile(
                history=HistoryPolicy.KEEP_LAST,
                depth=5,
                reliability=ReliabilityPolicy.BEST_EFFORT,
                durability=DurabilityPolicy.VOLATILE,
            )
            cmd_qos = QoSProfile(
                history=HistoryPolicy.KEEP_LAST,
                depth=10,
                reliability=ReliabilityPolicy.RELIABLE,
                durability=DurabilityPolicy.VOLATILE,
            )

            self._cmd_pub = node.create_publisher(TwistStamped, "/base_controller/cmd_vel", cmd_qos)
            node.create_subscription(RosImage, "/front_camera/image_raw", self._on_image, sensor_qos)
            node.create_subscription(CameraInfo, "/front_camera/camera_info", self._on_camera_info, sensor_qos)
            node.create_subscription(LaserScan, "/scan", self._on_scan, sensor_qos)
            node.create_subscription(Odometry, "/base_controller/odom", self._on_odom, sensor_qos)

            executor = SingleThreadedExecutor(context=ctx)
            executor.add_node(node)
            self._ctx = ctx
            self._node = node
            self._executor = executor
        except BaseException:
            if executor is not None:
                try:
                    executor.shutdown()
                except Exception:
                    pass
            if node is not None:
                try:
                    node.destroy_node()
                except Exception:
                    pass
            if ctx.ok():
                try:
                    rclpy.shutdown(context=ctx)
                except Exception:
                    pass
            raise

        def _spin() -> None:
            while not self._stop_event.is_set() and ctx.ok():
                try:
                    executor.spin_once(timeout_sec=0.02)
                except Exception:
                    if self._stop_event.is_set():
                        break
                    time.sleep(0.02)

        def _control_loop() -> None:
            period = 1.0 / self.rate_hz
            while not self._stop_event.is_set() and ctx.ok():
                t0 = time.monotonic()
                with self._lock:
                    rgb = self._latest_rgb
                    cam_info = self._latest_cam_info
                    scan = self._latest_scan
                    odom = self._latest_odom
                    frame_seq = self._frame_count
                now_s = t0
                try:
                    clk_ns = node.get_clock().now().nanoseconds
                    if clk_ns > 0:
                        now_s = float(clk_ns) * 1e-9
                    elif odom is not None and odom.stamp_s > 0.0:
                        now_s = odom.stamp_s
                except Exception:
                    if odom is not None and odom.stamp_s > 0.0:
                        now_s = odom.stamp_s
                vx, vy, wz = self.controller.step(
                    rgb, cam_info, scan, odom, now_s, frame_seq=frame_seq
                )
                with self._lock:
                    cur_state = self.controller.status.state
                    if cur_state != self._prev_state and rgb is not None:
                        self._captured_frames.setdefault(cur_state, rgb.copy())
                        self._prev_state = cur_state
                    if rgb is not None:
                        if cur_state == "WAIT_TRAFFIC_LIGHT" and self.controller.status.traffic_light_saw_red:
                            self._captured_frames.setdefault("TL_RED", rgb.copy())
                        elif cur_state == "CROSS_SOUTH_AND_SW":
                            self._captured_frames.setdefault("TL_GREEN", rgb.copy())
                        elif cur_state == "READ_JUNCTION_SIGN":
                            self._captured_frames.setdefault("WEST_SIGN", rgb.copy())
                        elif cur_state == "BYPASS_STRAFE_IN":
                            self._captured_frames.setdefault("CONSTRUCTION_DETECTED", rgb.copy())
                        elif cur_state == "PARKING_ALIGN":
                            self._captured_frames.setdefault("PARKING_SIGN", rgb.copy())
                self._publish_twist(vx, vy, wz)
                self._stop_event.wait(max(0.0, period - (time.monotonic() - t0)))

        for name, target in (("city-driver-spin", _spin), ("city-driver-ctrl", _control_loop)):
            th = threading.Thread(target=target, name=name, daemon=True)
            th.start()
            self._threads.append(th)

    def _publish_twist(self, vx: float, vy: float, wz: float) -> None:
        if self._cmd_pub is None or self._node is None:
            return
        from geometry_msgs.msg import TwistStamped

        msg = TwistStamped()
        msg.header.stamp = self._node.get_clock().now().to_msg()
        msg.header.frame_id = "base_link"
        msg.twist.linear.x = float(vx)
        msg.twist.linear.y = float(vy)
        msg.twist.angular.z = float(wz)
        try:
            self._cmd_pub.publish(msg)
        except Exception:
            pass

    def _on_image(self, msg: Any) -> None:
        try:
            rgb = decode_image_rgb8(msg)
        except Exception:
            return
        with self._lock:
            self._latest_rgb = rgb
            self._frame_count += 1

    def _on_camera_info(self, msg: Any) -> None:
        k = list(msg.k)
        if len(k) < 9 or k[0] <= 0 or k[4] <= 0:
            return
        info = CameraIntrinsics(
            width=int(msg.width),
            height=int(msg.height),
            fx=float(k[0]),
            fy=float(k[4]),
            cx=float(k[2]),
            cy=float(k[5]),
        )
        with self._lock:
            self._latest_cam_info = info

    def _on_scan(self, msg: Any) -> None:
        snap = ScanSnapshot(
            ranges=np.asarray(msg.ranges, dtype=np.float64),
            angle_min=float(msg.angle_min),
            angle_increment=float(msg.angle_increment),
            range_min=float(msg.range_min),
            range_max=float(msg.range_max),
            stamp_s=float(msg.header.stamp.sec) + float(msg.header.stamp.nanosec) * 1e-9,
        )
        with self._lock:
            self._latest_scan = snap

    def _on_odom(self, msg: Any) -> None:
        p = msg.pose.pose
        tw = msg.twist.twist
        snap = OdomSnapshot(
            x=float(p.position.x),
            y=float(p.position.y),
            yaw=float(quat_xyzw_to_yaw(p.orientation.x, p.orientation.y, p.orientation.z, p.orientation.w)),
            vx=float(tw.linear.x),
            vy=float(tw.linear.y),
            wz=float(tw.angular.z),
            stamp_s=float(msg.header.stamp.sec) + float(msg.header.stamp.nanosec) * 1e-9,
        )
        with self._lock:
            self._latest_odom = snap

    def wait_until_completed(self, timeout_s: float = 90.0) -> bool:
        deadline = time.monotonic() + float(timeout_s)
        while time.monotonic() < deadline and not self._stop_event.is_set():
            if self.status.state == "COMPLETED":
                return True
            time.sleep(0.05)
        return self.status.state == "COMPLETED"

    def stop(self) -> None:
        self._stop_event.set()
        for _ in range(3):
            self._publish_twist(0.0, 0.0, 0.0)
            time.sleep(0.01)
        for th in self._threads:
            th.join(timeout=2.0)
        self._threads.clear()
        if self._executor is not None:
            try:
                self._executor.shutdown()
            except Exception:
                pass
            self._executor = None
        if self._node is not None:
            try:
                self._node.destroy_node()
            except Exception:
                pass
            self._node = None
        if self._ctx is not None:
            try:
                import rclpy

                if self._ctx.ok():
                    rclpy.shutdown(context=self._ctx)
            except Exception:
                pass
            self._ctx = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="city_autonomous_driver",
        description="Pure ROS 2 Camera + LiDAR closed-loop autonomous driver for LeKiwi.",
    )
    parser.add_argument("--use-sim-time", action="store_true", help="Use ROS 2 /clock simulation time.")
    parser.add_argument("--rate-hz", type=float, default=15.0, help="Control loop frequency (Hz).")
    parser.add_argument("--cruise-speed", type=float, default=0.22, help="Nominal lane cruise speed (m/s).")
    parser.add_argument(
        "--continuous",
        action="store_true",
        help="Keep cruising after construction bypass instead of stopping on completion.",
    )
    parser.add_argument("--timeout-s", type=float, default=0.0, help="Optional exit timeout (0 = run until signal).")
    args = parser.parse_args(argv)
    if not math.isfinite(args.rate_hz) or args.rate_hz <= 0.0:
        parser.error("--rate-hz must be finite and positive")
    if not math.isfinite(args.cruise_speed) or args.cruise_speed <= 0.0:
        parser.error("--cruise-speed must be finite and positive")
    if not math.isfinite(args.timeout_s) or args.timeout_s < 0.0:
        parser.error("--timeout-s must be finite and non-negative")

    cfg = DriverConfig(
        cruise_speed_m_s=float(args.cruise_speed),
        stop_on_complete=not bool(args.continuous),
    )
    node = CityAutonomousDriverNode(config=cfg, use_sim_time=bool(args.use_sim_time), rate_hz=float(args.rate_hz))
    stop_sig = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_sig.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    node.start()
    print(
        f"[city_autonomous_driver] started use_sim_time={args.use_sim_time} rate_hz={args.rate_hz}",
        flush=True,
    )
    started = time.monotonic()
    last_printed = ""
    try:
        while not stop_sig.wait(0.1):
            st = node.status
            if st.state != last_printed:
                print(
                    f"[city_autonomous_driver] state={st.state} decision={st.junction_decision or '-'} "
                    f"outcome={st.mission_outcome or '-'}",
                    flush=True,
                )
                last_printed = st.state
            if st.state == "COMPLETED" and cfg.stop_on_complete:
                break
            if args.timeout_s > 0.0 and (time.monotonic() - started) >= float(args.timeout_s):
                break
    finally:
        node.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
