"""Wave 3 & Wave 4 end-to-end live ROS 2 Jazzy + autonomous driving + NERV BrainCore/MCP tests."""
from __future__ import annotations

import ast
import asyncio
import base64
import io
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import pytest
import yaml

try:
    import rclpy  # noqa: F401

    HAS_RCLPY = True
except ImportError:
    HAS_RCLPY = False

REPO_ROOT = Path(__file__).resolve().parents[3]
PKG_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_DIR = PKG_ROOT / "examples"
RVIZ_CONFIG_PATH = EXAMPLES_DIR / "rviz" / "lekiwi_city.rviz"
BRINGUP_SCRIPT = EXAMPLES_DIR / "lekiwi_city_bringup.py"
DRIVER_SCRIPT = EXAMPLES_DIR / "city_autonomous_driver.py"
ARENA_BASE = REPO_ROOT / "nerv-assets" / "build" / "city-sandbox-lekiwi.xml"
RAW_CAM_DIR = REPO_ROOT / "nerv-assets" / "build" / "city_sandbox_verification" / "front_cam_raw"
EVIDENCE_PNG_PATH = (
    REPO_ROOT
    / "nerv-assets"
    / "build"
    / "city_sandbox_verification"
    / "wave3_autonomous_driving_evidence.png"
)
TRUTH_KEYS = {"pos", "position", "xyz", "pose", "room", "yaw_world", "world_xy", "truth"}

if str(EXAMPLES_DIR) not in sys.path:
    sys.path.insert(0, str(EXAMPLES_DIR))

import city_autonomous_driver as cad  # noqa: E402
import lekiwi_city_bringup as bringup  # noqa: E402


def _all_keys_recursive(obj: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            found.add(str(k))
            found |= _all_keys_recursive(v)
    elif isinstance(obj, list):
        for item in obj:
            found |= _all_keys_recursive(item)
    return found


def _isolated_domain_id(offset: int, fallback: int) -> int:
    raw = os.environ.get("ROS_DOMAIN_ID", "").strip()
    if raw.isdigit():
        return (int(raw) * 16 + offset) % 101
    return fallback


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    )
    for fp in candidates:
        if os.path.isfile(fp):
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _world_xy_to_topdown_px(
    model: Any, data: Any, cam_name: str, img_w: int, img_h: int, xy: tuple[float, float]
) -> tuple[float, float]:
    import mujoco

    cid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_CAMERA, cam_name)
    assert cid >= 0, f"Camera {cam_name!r} not found in model"
    cam_pos = data.cam_xpos[cid]
    cam_mat = data.cam_xmat[cid].reshape(3, 3)
    fy = (float(img_h) * 0.5) / math.tan(math.radians(float(model.cam_fovy[cid])) * 0.5)
    fx = fy
    pt_w = np.array([float(xy[0]), float(xy[1]), 0.02], dtype=np.float64)
    rel = cam_mat.T @ (pt_w - cam_pos)
    depth = max(-float(rel[2]), 1e-6)
    u = float(img_w) * 0.5 + fx * (float(rel[0]) / depth)
    v = float(img_h) * 0.5 - fy * (float(rel[1]) / depth)
    return (u, v)


def _render_evidence_sheet(
    sim: Any,
    traj_a: list[tuple[float, float]],
    traj_b: list[tuple[float, float]],
    frames_a: dict[str, np.ndarray],
    frames_b: dict[str, np.ndarray],
    summary_a: dict[str, Any],
    summary_b: dict[str, Any],
    out_path: Path,
) -> None:
    """Render a 1280x960 (4:3) closed-loop trajectory + live onboard-camera evidence sheet."""
    import mujoco
    from nerv_bridge_mujoco_ros2.world_bridge import configure_software_egl

    configure_software_egl()
    map_size = 664
    top_renderer = mujoco.Renderer(sim.model, height=map_size, width=map_size)
    try:
        with sim._lock:
            sim.set_traffic_light_mode("green", _notify=False)
            sim.set_junction_sign("straight", _notify=False)
            sim.reset(preserve_time=True)
            top_renderer.update_scene(sim.data, camera="top_down")
            top_rgb = top_renderer.render().copy()
            proj_fn = lambda xy: _world_xy_to_topdown_px(  # noqa: E731
                sim.model, sim.data, "top_down", map_size, map_size, xy
            )
            pts_a = [proj_fn(pt) for pt in traj_a]
            pts_b = [proj_fn(pt) for pt in traj_b]
            bypass_tl = proj_fn((-0.85, 1.22))
            bypass_br = proj_fn((0.85, 0.58))
            park_tl = proj_fn((-0.30, 0.00))
            park_br = proj_fn((0.30, -0.60))
            spawn_px = proj_fn((0.60, -1.50))
            end_a_px = proj_fn(traj_a[-1])
            end_b_px = proj_fn(traj_b[-1])
            west_px = proj_fn((-1.45, -0.58))
    finally:
        top_renderer.close()

    # Overlay trajectories and zones cleanly onto top-down map.
    map_img = Image.fromarray(top_rgb, mode="RGB").convert("RGBA")
    overlay = Image.new("RGBA", (map_size, map_size), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    bx0, bx1 = sorted((bypass_tl[0], bypass_br[0]))
    by0, by1 = sorted((bypass_tl[1], bypass_br[1]))
    odraw.rectangle([bx0, by0, bx1, by1], fill=(0, 230, 180, 42), outline=(0, 230, 180, 220), width=2)

    px0, px1 = sorted((park_tl[0], park_br[0]))
    py0, py1 = sorted((park_tl[1], park_br[1]))
    odraw.rectangle([px0, py0, px1, py1], fill=(255, 170, 40, 50), outline=(255, 190, 60, 235), width=2)

    if len(pts_a) >= 2:
        odraw.line(pts_a, fill=(0, 229, 255, 235), width=5)
    if len(pts_b) >= 2:
        odraw.line(pts_b, fill=(255, 159, 28, 235), width=5)

    def _dot(pt: tuple[float, float], r: int, fill: tuple[int, int, int, int], label: str) -> None:
        x, y = pt
        odraw.ellipse([x - r, y - r, x + r, y + r], fill=fill, outline=(18, 22, 30, 255), width=2)
        badge_font = _load_font(12, bold=True)
        bbox = odraw.textbbox((0, 0), label, font=badge_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        lx = x + r + 5
        ly = y - th * 0.5 - 2
        odraw.rounded_rectangle(
            [lx - 4, ly - 2, lx + tw + 4, ly + th + 4],
            radius=4,
            fill=(15, 20, 30, 215),
            outline=fill,
            width=1,
        )
        odraw.text((lx, ly), label, fill=(248, 250, 255, 255), font=badge_font)

    _dot(spawn_px, 7, (80, 255, 130, 255), "START")
    _dot(west_px, 6, (165, 180, 252, 255), "WEST")
    _dot(end_a_px, 7, (0, 229, 255, 255), "A END")
    _dot(end_b_px, 7, (255, 159, 28, 255), "B PARKED")

    map_final = Image.alpha_composite(map_img, overlay).convert("RGB")

    # Assemble 1280x960 (4:3) evidence sheet.
    canvas = Image.new("RGB", (1280, 960), (19, 23, 32))
    draw = ImageDraw.Draw(canvas)

    f_title = _load_font(19, bold=True)
    f_sub = _load_font(13, bold=False)
    f_head = _load_font(13, bold=True)
    f_body = _load_font(12, bold=False)
    f_cap = _load_font(11, bold=True)

    # Header bar (0..56)
    draw.rectangle([0, 0, 1280, 56], fill=(27, 33, 46))
    draw.line([(0, 56), (1280, 56)], fill=(56, 68, 92), width=2)
    draw.text(
        (16, 9),
        "Wave 3 Pure-ROS-2 Closed-Loop Autonomous Driving Evidence — LeKiwi in Virtual City Sandbox",
        fill=(242, 246, 252),
        font=f_title,
    )
    draw.text(
        (16, 34),
        "Sensors: /front_camera/image_raw + camera_info + /scan + /base_controller/odom  |  Actuator: /base_controller/cmd_vel  |  Zero Ground Truth · Zero cv2",
        fill=(158, 174, 198),
        font=f_sub,
    )

    # Left column: top-down trajectory map (664x664 at x=16, y=68)
    canvas.paste(map_final, (16, 68))
    draw.rectangle([16, 68, 680, 732], outline=(62, 76, 102), width=2)
    draw.rectangle([16, 68, 396, 92], fill=(16, 20, 28))
    draw.text(
        (24, 73),
        "Top-Down City Map + Live Driven Trajectories (MuJoCo EGL)",
        fill=(228, 236, 248),
        font=f_cap,
    )

    # Bottom-left summary card (x=16..680, y=744..946)
    draw.rounded_rectangle([16, 744, 680, 946], radius=8, fill=(26, 32, 44), outline=(56, 68, 92), width=1)
    draw.text((28, 754), "Closed-Loop Mission Telemetry & Safety Verification", fill=(238, 244, 252), font=f_head)
    draw.line([(28, 774), (668, 774)], fill=(50, 62, 84), width=1)

    # Scenario A column
    draw.rectangle([28, 785, 42, 799], fill=(0, 229, 255))
    draw.text((48, 784), "Scenario A: Straight + Bypass", fill=(0, 229, 255), font=f_head)
    lines_a = [
        f"Traffic Light: RED={summary_a['saw_red']} -> GREEN={summary_a['cleared_green']}",
        f"West Sign: {summary_a['junction_decision']}  |  Roadwork: {summary_a['construction_sign_seen']}",
        f"Bypass: -Y strafe -> LiDAR clear={summary_a['lidar_cleared']} -> merge",
        f"Final: ({summary_a['final_xy'][0]:+.2f}, {summary_a['final_xy'][1]:+.2f}) m  |  Samples: {len(traj_a)}",
        f"Non-Ground Contacts: {len(summary_a['contacts'])}  (PASS)",
    ]
    for idx, line in enumerate(lines_a):
        draw.text((28, 808 + idx * 24), line, fill=(214, 224, 238), font=f_body)

    # Scenario B column
    draw.rectangle([360, 785, 374, 799], fill=(255, 159, 28))
    draw.text((380, 784), "Scenario B: Right-Turn + Parking", fill=(255, 159, 28), font=f_head)
    lines_b = [
        f"Traffic Light: RED={summary_b['saw_red']} -> GREEN={summary_b['cleared_green']}",
        f"West Sign: {summary_b['junction_decision']}  |  'P' Sign: {summary_b['parking_sign_seen']}",
        "Bay Bounds: [-0.30, +0.30] x [-0.60, 0.00] m",
        f"Final: ({summary_b['final_xy'][0]:+.3f}, {summary_b['final_xy'][1]:+.3f}) m  |  Parked={summary_b['parked']}",
        f"Non-Ground Contacts: {len(summary_b['contacts'])}  (PASS)",
    ]
    for idx, line in enumerate(lines_b):
        draw.text((360, 808 + idx * 24), line, fill=(214, 224, 238), font=f_body)

    def _pick_frame(store: dict[str, np.ndarray], *keys: str) -> np.ndarray | None:
        for key in keys:
            val = store.get(key)
            if val is not None:
                return val
        return None

    # Right column: 6 live onboard 4:3 camera snapshots (2 cols x 3 rows, each 276x207 = exact 4:3)
    tiles: list[tuple[str, np.ndarray | None, tuple[int, int, int]]] = [
        ("A1. South Stop Line (RED Wait)", _pick_frame(frames_a, "TL_RED", "WAIT_TRAFFIC_LIGHT"), (255, 96, 96)),
        ("A2. South Gantry (GREEN Go)", _pick_frame(frames_a, "TL_GREEN", "CROSS_SOUTH_AND_SW"), (72, 235, 130)),
        ("A3. West Junction: STRAIGHT Sign", _pick_frame(frames_a, "WEST_SIGN", "READ_JUNCTION_SIGN"), (0, 229, 255)),
        (
            "A4. North Roadwork + Cones (Bypass)",
            _pick_frame(frames_a, "CONSTRUCTION_DETECTED", "BYPASS_STRAFE_IN"),
            (255, 206, 68),
        ),
        ("B1. West Junction: RIGHT-TURN Sign", _pick_frame(frames_b, "WEST_SIGN", "READ_JUNCTION_SIGN"), (255, 159, 28)),
        ("B2. Central 'P' Sign -> -Y Bay Entry", _pick_frame(frames_b, "PARKING_SIGN", "PARKING_ALIGN"), (112, 188, 255)),
    ]

    tile_w, tile_h = 276, 207
    for idx, (caption, arr, accent) in enumerate(tiles):
        col = idx % 2
        row = idx // 2
        x0 = 696 + col * (tile_w + 16)
        y0 = 68 + row * (tile_h + 38)
        if arr is not None:
            im = Image.fromarray(arr, mode="RGB").resize((tile_w, tile_h), Image.Resampling.LANCZOS)
        else:
            im = Image.new("RGB", (tile_w, tile_h), (40, 44, 52))
        canvas.paste(im, (x0, y0))
        draw.rectangle([x0, y0, x0 + tile_w, y0 + tile_h], outline=accent, width=2)
        draw.rectangle([x0, y0 + tile_h, x0 + tile_w, y0 + tile_h + 24], fill=(28, 34, 48))
        draw.text((x0 + 8, y0 + tile_h + 5), caption, fill=(232, 240, 252), font=f_cap)

    # Bottom-right pure-ROS-2 architecture verification badge (x=696..1264, y=808..946)
    draw.rounded_rectangle([696, 808, 1264, 946], radius=8, fill=(26, 32, 44), outline=(56, 68, 92), width=1)
    draw.text((710, 818), "Pure ROS 2 Jazzy Interface Audit (Zero Ground Truth)", fill=(238, 244, 252), font=f_head)
    draw.line([(710, 838), (1250, 838)], fill=(50, 62, 84), width=1)
    f_audit = _load_font(11, bold=False)
    audit_lines = [
        "Subscribed: /front_camera/image_raw, /front_camera/camera_info, /scan, /base_controller/odom",
        "Published : /base_controller/cmd_vel (geometry_msgs/TwistStamped, frame_id=base_link)",
        "Vision    : Pure NumPy HSV lights + pinhole yellow/white lane + blue/amber road signs",
        "Physics   : MuJoCo 3.12 CPU EGL (60-roller omni LeKiwi + 450-ray mj_multiRay LiDAR)",
        "Parity    : Same ROS 2 graph runs unchanged across --mode sim & --mode real",
    ]
    for idx, line in enumerate(audit_lines):
        draw.text((710, 847 + idx * 19), line, fill=(198, 210, 228), font=f_audit)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="PNG")


# ---------------------------------------------------------------------------
# Offline static & contract verification for Wave 3 deliverables
# ---------------------------------------------------------------------------


def test_rviz_config_bringup_cli_and_driver_purity():
    """Verify RViz2 YAML displays, bringup sim/real child specs, and zero cv2/truth imports in driver."""
    # 1. RViz2 config structure.
    raw_rviz = RVIZ_CONFIG_PATH.read_text(encoding="utf-8")
    assert ("/home/" + "jeff") not in raw_rviz
    cfg = yaml.safe_load(raw_rviz)
    vm = cfg["Visualization Manager"]
    assert vm["Global Options"]["Fixed Frame"] == "odom"
    displays = vm["Displays"]
    by_class = {d["Class"]: d for d in displays}
    assert "rviz_default_plugins/Grid" in by_class
    assert "rviz_default_plugins/TF" in by_class
    assert by_class["rviz_default_plugins/RobotModel"]["Description Topic"]["Value"] == "/robot_description"
    assert by_class["rviz_default_plugins/LaserScan"]["Topic"]["Value"] == "/scan"
    assert by_class["rviz_default_plugins/Image"]["Topic"]["Value"] == "/front_camera/image_raw"
    assert by_class["rviz_default_plugins/Odometry"]["Topic"]["Value"] == "/base_controller/odom"

    # 2. Bringup CLI & sim vs real child specs.
    sim_cfg = bringup.parse_args(
        [
            "--mode",
            "sim",
            "--variant",
            "full",
            "--domain-id",
            "77",
            "--rviz",
            "--traffic-light-mode",
            "green",
            "--junction-sign",
            "right_turn",
            "--no-http",
            "--with-driver",
        ]
    )
    assert sim_cfg.mode == "sim" and sim_cfg.variant == "full" and sim_cfg.domain_id == 77
    assert sim_cfg.rviz is True and sim_cfg.no_http is True and sim_cfg.with_driver is True
    rsp_file = bringup.write_rsp_params_file(
        bringup.resolve_variant_paths("full")["urdf_path"], use_sim_time=True
    )
    try:
        specs_sim = bringup.build_child_specs(sim_cfg, rsp_file)
        names_sim = [s.name for s in specs_sim]
        assert names_sim == ["nerv-world-ros2", "robot_state_publisher", "rviz2", "city_autonomous_driver"]
        assert "--no-http" in specs_sim[0].argv
        assert "--traffic-light-mode" in specs_sim[0].argv and "green" in specs_sim[0].argv
        assert "--junction-sign" in specs_sim[0].argv and "right_turn" in specs_sim[0].argv
        assert "use_sim_time:=true" in specs_sim[2].argv
        assert "--use-sim-time" in specs_sim[3].argv
        params_loaded = yaml.safe_load(rsp_file.read_text(encoding="utf-8"))
        assert params_loaded["robot_state_publisher"]["ros__parameters"]["use_sim_time"] is True
        assert "file://" in params_loaded["robot_state_publisher"]["ros__parameters"]["robot_description"]
    finally:
        rsp_file.unlink(missing_ok=True)

    real_cfg = bringup.parse_args(["--mode", "real", "--variant", "base", "--rviz", "--with-driver"])
    rsp_real = bringup.write_rsp_params_file(
        bringup.resolve_variant_paths("base")["urdf_path"], use_sim_time=False
    )
    try:
        specs_real = bringup.build_child_specs(real_cfg, rsp_real)
        names_real = [s.name for s in specs_real]
        assert "nerv-world-ros2" not in names_real
        assert names_real == ["robot_state_publisher", "rviz2", "city_autonomous_driver"]
        assert "use_sim_time:=false" in specs_real[1].argv
        assert "--use-sim-time" not in specs_real[2].argv
        params_loaded = yaml.safe_load(rsp_real.read_text(encoding="utf-8"))
        assert params_loaded["robot_state_publisher"]["ros__parameters"]["use_sim_time"] is False
    finally:
        rsp_real.unlink(missing_ok=True)

    # 3. Autonomous driver purity: zero cv2, zero cv_bridge, zero mujoco, zero hardcoded user paths.
    drv_src = DRIVER_SCRIPT.read_text(encoding="utf-8")
    assert ("/home/" + "jeff") not in drv_src
    assert ("/home/" + "jeff") not in BRINGUP_SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(drv_src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not (imported & {"cv2", "cv_bridge", "mujoco"})

    # 4. Vision perception accuracy across multiple resolutions (320x240, 640x480, 800x600).
    vision = cad.CityVisionPerception()
    for size in ((640, 480), (320, 240), (800, 600)):
        for color in ("red", "yellow", "green"):
            im = Image.open(RAW_CAM_DIR / f"south_tl_{color}.png")
            if im.size != size:
                im = im.resize(size, Image.Resampling.BILINEAR)
            rgb = np.array(im)
            assert vision.detect_traffic_light(rgb).state == color, f"{size} tl {color}"
            assert vision.detect_stop_line(rgb).detected is True, f"{size} stop_line {color}"
            assert vision.detect_blue_sign(rgb) is None, f"{size} blue_sign {color}"

        for expected_sign, fname in (
            ("straight", "west_sign_straight.png"),
            ("right_turn", "west_sign_right_turn.png"),
            ("parking", "central_sign_parking.png"),
        ):
            im = Image.open(RAW_CAM_DIR / fname)
            if im.size != size:
                im = im.resize(size, Image.Resampling.BILINEAR)
            rgb = np.array(im)
            det = vision.detect_blue_sign(rgb)
            assert det is not None and det.kind == expected_sign, f"{size} {fname} -> {det}"

        c_im = Image.open(RAW_CAM_DIR / "north_sign_construction.png")
        if c_im.size != size:
            c_im = c_im.resize(size, Image.Resampling.BILINEAR)
        c_rgb = np.array(c_im)
        cdet = vision.detect_construction_sign(c_rgb)
        assert cdet.detected is True and cdet.amber_pixels >= 200, f"{size} construction -> {cdet}"
        assert vision.detect_orange_cones_ahead(c_rgb) >= 200, f"{size} cones"

    # 5. Edge cases: empty/blank/saturated images, NaN/speckle scans, frame-freshness voting, invalid CLI args.
    cam = cad.CameraIntrinsics()
    for shape in ((0, 0, 3), (10, 10, 3)):
        tiny = np.zeros(shape, dtype=np.uint8)
        assert vision.detect_stop_line(tiny).detected is False
        assert vision.detect_traffic_light(tiny).state == "none"
        assert vision.detect_blue_sign(tiny) is None
        assert vision.detect_construction_sign(tiny).detected is False
        assert vision.detect_orange_cones_ahead(tiny) == 0
        assert vision.detect_lane(tiny, cam).valid is False

    for fill in (0, 128, 255):
        blank = np.full((480, 640, 3), fill, dtype=np.uint8)
        assert vision.detect_stop_line(blank).detected is False
        assert vision.detect_traffic_light(blank).state == "none"
        assert vision.detect_blue_sign(blank) is None
        assert vision.detect_construction_sign(blank).detected is False
        assert vision.detect_orange_cones_ahead(blank) == 0
        lane = vision.detect_lane(blank, cam, use_white=True)
        assert isinstance(lane.valid, bool)

    ctrl = cad.CityAutonomousController()
    assert ctrl.step(None, None, None, None, 0.0) == (0.0, 0.0, 0.0)
    nan_scan = cad.ScanSnapshot(
        ranges=np.full(450, np.nan, dtype=np.float64),
        angle_min=0.0,
        angle_increment=2.0 * math.pi / 450.0,
        range_min=0.02,
        range_max=12.0,
        stamp_s=0.1,
    )
    odom0 = cad.OdomSnapshot(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.1)
    blank0 = np.zeros((480, 640, 3), dtype=np.uint8)
    vx, vy, wz = ctrl.step(blank0, cam, nan_scan, odom0, 0.1)
    assert all(math.isfinite(v) for v in (vx, vy, wz))

    # Distinct-frame voting guard: repeated identical frame_seq must only count once.
    clear_scan = cad.ScanSnapshot(
        ranges=np.full(450, 3.0, dtype=np.float64),
        angle_min=0.0,
        angle_increment=2.0 * math.pi / 450.0,
        range_min=0.02,
        range_max=12.0,
        stamp_s=1.0,
    )
    img_rt = np.array(Image.open(RAW_CAM_DIR / "west_sign_right_turn.png"))
    c_vote = cad.CityAutonomousController()
    c_vote.status.state = "READ_JUNCTION_SIGN"
    c_vote._sign_read_started_s = 1.0
    for i in range(4):
        c_vote.step(img_rt, cam, clear_scan, odom0, 1.0 + 0.05 * i, frame_seq=42)
    assert c_vote.status.state == "READ_JUNCTION_SIGN" and c_vote._sign_votes["right_turn"] == 1
    c_vote.step(img_rt, cam, clear_scan, odom0, 1.25, frame_seq=43)
    c_vote.step(img_rt, cam, clear_scan, odom0, 1.30, frame_seq=44)
    assert c_vote.status.state == "WEST_RIGHT_TURN_ENTER" and c_vote.status.junction_decision == "right_turn"

    # Yellow traffic light sets saw_yellow (never falsely sets saw_red).
    img_yel = np.array(Image.open(RAW_CAM_DIR / "south_tl_yellow.png"))
    c_yel = cad.CityAutonomousController()
    c_yel.status.state = "WAIT_TRAFFIC_LIGHT"
    c_yel.step(img_yel, cam, clear_scan, odom0, 1.0, frame_seq=1)
    assert c_yel.status.traffic_light_saw_yellow is True and c_yel.status.traffic_light_saw_red is False

    # Single-ray LiDAR speckle rejection vs real 2-ray obstacle detection.
    sp_ranges = np.full(450, 1.50, dtype=np.float64)
    sp_ranges[0] = 0.05
    assert cad._scan_sector_min(
        cad.ScanSnapshot(sp_ranges, 0.0, 2.0 * math.pi / 450.0, 0.02, 12.0, 1.0), 0.0, 18.0
    ) == pytest.approx(1.50)
    sp_ranges[1] = 0.05
    assert cad._scan_sector_min(
        cad.ScanSnapshot(sp_ranges, 0.0, 2.0 * math.pi / 450.0, 0.02, 12.0, 1.0), 0.0, 18.0
    ) == pytest.approx(0.05)

    # Parking align overshoot guard stops cleanly instead of driving past bay forever.
    c_over = cad.CityAutonomousController()
    c_over.status.state = "PARKING_ALIGN"
    c_over._park_align_anchor = (0.0, 0.0, 0.0)
    c_over._park_target_fwd_m = 0.01
    blocked_scan = cad.ScanSnapshot(np.full(450, 0.35), 0.0, 2.0 * math.pi / 450.0, 0.02, 12.0, 2.0)
    c_over.step(blank0, cam, blocked_scan, cad.OdomSnapshot(0.35, 0.0, 0.0, 0.0, 0.0, 0.0, 2.0), 2.0)
    assert c_over.status.state == "STOPPING_COMPLETE" and c_over.status.mission_outcome == "parking_aborted"

    with pytest.raises(ValueError, match="Unsupported variant"):
        bringup.resolve_variant_paths("unknown_variant")
    with pytest.raises(ValueError, match="Unsupported mode"):
        bringup.build_child_specs(bringup.BringupConfig(mode="invalid"), Path("/tmp/unused.yaml"))
    for bad_cli in (
        ["--domain-id", "-1"],
        ["--domain-id", "233"],
        ["--camera-fps", "0"],
        ["--lidar-hz", "-5"],
        ["--odom-hz", "0"],
        ["--realtime-factor", "-1"],
        ["--port", "-1"],
        ["--port", "70000"],
    ):
        with pytest.raises(SystemExit):
            bringup.parse_args(bad_cli)


# ---------------------------------------------------------------------------
# Live ROS 2 Jazzy Verification 1: Bringup + robot_state_publisher TF tree + clean shutdown
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_RCLPY, reason="ROS 2 Jazzy rclpy not on PYTHONPATH")
def test_live_bringup_sim_tf_tree_zero_rsp_warnings_and_clean_shutdown(monkeypatch):
    """Launch real lekiwi_city_bringup.py --mode sim, verify full TF tree, 0 RSP warnings, and 0 orphans."""
    domain_id = _isolated_domain_id(6, 96)
    monkeypatch.setenv("ROS_DOMAIN_ID", str(domain_id))
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.setenv("LIBGL_ALWAYS_SOFTWARE", "1")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")

    import rclpy
    from rclpy.context import Context
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
    from std_msgs.msg import String
    from tf2_msgs.msg import TFMessage

    env = bringup.build_ros2_env(domain_id=domain_id)
    env["MUJOCO_GL"] = "egl"
    env["LIBGL_ALWAYS_SOFTWARE"] = "1"
    env["CUDA_VISIBLE_DEVICES"] = "-1"

    proc = subprocess.Popen(
        [
            sys.executable,
            str(BRINGUP_SCRIPT),
            "--mode",
            "sim",
            "--variant",
            "base",
            "--domain-id",
            str(domain_id),
            "--no-http",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    ctx = Context()
    node = None
    ex = None
    stop_ev = threading.Event()
    th = None
    edges: dict[tuple[str, str], Any] = {}
    robot_desc_msgs: list[str] = []
    lock = threading.Lock()
    child_pids: list[int] = []

    try:
        # Read bringup banner line to capture actual child PIDs for orphan verification.
        assert proc.stdout is not None
        banner = ""
        banner_deadline = time.monotonic() + 10.0
        while time.monotonic() < banner_deadline:
            line = proc.stdout.readline()
            if "[lekiwi_city_bringup]" in line:
                banner = line.strip()
                break
            if proc.poll() is not None:
                break
        assert banner, f"Bringup did not emit banner (rc={proc.poll()})"
        child_pids = [int(m) for m in re.findall(r"pid=(\d+)", banner)]
        assert len(child_pids) == 2, f"Expected 2 children (world + rsp), got banner: {banner}"

        rclpy.init(args=None, context=ctx)
        node = rclpy.create_node("test_bringup_tf_probe", context=ctx)
        dyn_qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=50,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.VOLATILE,
        )
        static_qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=50,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )

        def _on_tf(msg: Any) -> None:
            with lock:
                for tr in msg.transforms:
                    edges[(tr.header.frame_id, tr.child_frame_id)] = tr

        def _on_desc(msg: Any) -> None:
            with lock:
                robot_desc_msgs.append(msg.data)

        node.create_subscription(TFMessage, "/tf", _on_tf, dyn_qos)
        node.create_subscription(TFMessage, "/tf_static", _on_tf, static_qos)
        node.create_subscription(String, "/robot_description", _on_desc, static_qos)

        ex = SingleThreadedExecutor(context=ctx)
        ex.add_node(node)

        def _spin() -> None:
            while not stop_ev.is_set() and ctx.ok():
                try:
                    ex.spin_once(timeout_sec=0.02)
                except Exception:
                    break

        th = threading.Thread(target=_spin, daemon=True)
        th.start()

        required_edges = {
            ("odom", "base_footprint"),
            ("base_footprint", "base_link"),
            ("base_link", "laser_frame"),
            ("base_link", "imu_link"),
            ("base_link", "front_camera_link"),
            ("front_camera_link", "front_camera_optical_frame"),
            ("base_link", "base_left_wheel_link"),
            ("base_link", "base_back_wheel_link"),
            ("base_link", "base_right_wheel_link"),
        }

        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            with lock:
                if required_edges <= set(edges) and robot_desc_msgs:
                    break
            time.sleep(0.05)

        with lock:
            missing = required_edges - set(edges)
            assert not missing, f"Missing TF edges: {sorted(missing)} (saw {sorted(edges)})"
            assert robot_desc_msgs and "<robot name=\"lekiwi_base\">" in robot_desc_msgs[0]
            # Confirm full chain connectivity from odom -> every required sensor/wheel frame.
            parent_of = {child: parent for parent, child in edges}
            for leaf in (
                "laser_frame",
                "imu_link",
                "front_camera_optical_frame",
                "base_left_wheel_link",
                "base_back_wheel_link",
                "base_right_wheel_link",
            ):
                cur = leaf
                hops = 0
                while cur != "odom" and cur in parent_of and hops < 12:
                    cur = parent_of[cur]
                    hops += 1
                assert cur == "odom", f"TF chain for {leaf} did not resolve to odom (stopped at {cur})"
    finally:
        stop_ev.set()
        if th is not None:
            th.join(timeout=2.0)
        if ex is not None:
            try:
                ex.shutdown()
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

        # Clean SIGTERM shutdown & zero-orphan + zero-RSP-warning assertion.
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=10.0)

    assert proc.returncode == 0, f"Bringup exited non-zero ({proc.returncode}): stderr={err}"
    # Verify robot_state_publisher emitted zero WARN/ERROR lines.
    rsp_bad = [
        line
        for line in (out + "\n" + err).splitlines()
        if "robot_state_publisher" in line and ("[WARN]" in line or "[ERROR]" in line or "[FATAL]" in line)
    ]
    assert not rsp_bad, f"Unexpected robot_state_publisher warnings/errors: {rsp_bad}"

    # Verify zero orphan child processes remain alive.
    time.sleep(0.15)
    for pid in child_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


# ---------------------------------------------------------------------------
# Live ROS 2 Jazzy Verification 2: Closed-Loop Autonomous Driving Scenarios A & B + Evidence PNG
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_RCLPY, reason="ROS 2 Jazzy rclpy not on PYTHONPATH")
def test_live_closed_loop_autonomous_driving_scenarios_a_and_b_with_evidence(monkeypatch, tmp_path):
    """Run live pure-ROS-2 Scenario A (Straight + Bypass) & Scenario B (Right-Turn + Parking) + 4:3 evidence."""
    if os.environ.get("NERV_WRITE_EVIDENCE") != "1":
        monkeypatch.setattr(
            sys.modules[__name__],
            "EVIDENCE_PNG_PATH",
            tmp_path / "wave3_autonomous_driving_evidence.png",
        )
    monkeypatch.setenv("ROS_DOMAIN_ID", str(_isolated_domain_id(7, 97)))
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.setenv("LIBGL_ALWAYS_SOFTWARE", "1")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")

    import mujoco
    import rclpy
    from rclpy.context import Context
    from rclpy.executors import SingleThreadedExecutor
    from std_srvs.srv import SetBool, Trigger

    from nerv_bridge_mujoco_ros2.world_bridge import MuJoCoRos2Sim, Ros2WorldPublisher

    sim = MuJoCoRos2Sim(
        ARENA_BASE,
        world_name="city-sandbox",
        body_name="mobile-lekiwi",
        traffic_light_mode="red",
        junction_sign="straight",
        enable_renderer=True,
        physics={"realtime_factor": 2.0},
    )
    bridge = Ros2WorldPublisher(sim, odom_hz=50.0, lidar_hz=12.0, camera_fps=18.0)
    gnd_id = mujoco.mj_name2id(sim.model, mujoco.mjtObj.mjOBJ_GEOM, "city_ground_col")

    # External ROS 2 service controller node (drives traffic light / junction sign strictly via ROS 2 services).
    ctl_ctx = Context()
    ctl_node = None
    ctl_exec = None
    ctl_stop = threading.Event()
    ctl_thread = None

    def _call_srv(cli: Any, req: Any, timeout: float = 4.0) -> Any:
        assert cli.wait_for_service(timeout_sec=timeout), f"Service {cli.srv_name} unavailable"
        fut = cli.call_async(req)
        deadline = time.monotonic() + timeout
        while not fut.done() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert fut.done(), f"Service {cli.srv_name} timed out"
        return fut.result()

    try:
        sim.start()
        bridge.start()
        time.sleep(0.35)

        rclpy.init(args=None, context=ctl_ctx)
        ctl_node = rclpy.create_node("test_city_scenario_ctl", context=ctl_ctx)
        srv_reset = ctl_node.create_client(Trigger, "/city/reset")
        srv_sign = ctl_node.create_client(SetBool, "/city/set_junction_sign_right")
        srv_tl_green = ctl_node.create_client(SetBool, "/city/set_traffic_light_green")
        ctl_exec = SingleThreadedExecutor(context=ctl_ctx)
        ctl_exec.add_node(ctl_node)

        def _spin_ctl() -> None:
            while not ctl_stop.is_set() and ctl_ctx.ok():
                try:
                    ctl_exec.spin_once(timeout_sec=0.02)
                except Exception:
                    break

        ctl_thread = threading.Thread(target=_spin_ctl, daemon=True)
        ctl_thread.start()

        def _run_scenario(name: str, *, right_turn: bool) -> tuple[list[tuple[float, float]], dict[str, np.ndarray], dict[str, Any]]:
            assert _call_srv(srv_sign, SetBool.Request(data=right_turn)).success is True
            assert _call_srv(srv_tl_green, SetBool.Request(data=False)).success is True
            assert _call_srv(srv_reset, Trigger.Request()).success is True
            time.sleep(0.20)

            driver = cad.CityAutonomousDriverNode(
                config=cad.DriverConfig(),
                use_sim_time=True,
                rate_hz=15.0,
                node_name=f"city_drv_{name}",
            )
            traj: list[tuple[float, float]] = []
            contacts: set[str] = set()
            red_seen_t: float | None = None
            red_hold_xy: tuple[float, float] | None = None
            max_red_drift_m = 0.0
            switched_green = False
            driver.start()
            t0 = time.monotonic()
            try:
                while time.monotonic() - t0 < 45.0:
                    with sim._lock:
                        x = float(sim.data.qpos[sim.free_qadr])
                        y = float(sim.data.qpos[sim.free_qadr + 1])
                        for ci in range(sim.data.ncon):
                            con = sim.data.contact[ci]
                            for g in (con.geom1, con.geom2):
                                if int(sim.model.geom_group[g]) == 4 and int(g) != gnd_id:
                                    contacts.add(
                                        mujoco.mj_id2name(sim.model, mujoco.mjtObj.mjOBJ_GEOM, g)
                                        or f"geom_{g}"
                                    )
                    traj.append((x, y))
                    st = driver.status
                    if st.traffic_light_saw_red:
                        if red_seen_t is None:
                            red_seen_t = time.monotonic()
                            red_hold_xy = (x, y)
                        elif not switched_green and red_hold_xy is not None:
                            drift = math.hypot(x - red_hold_xy[0], y - red_hold_xy[1])
                            max_red_drift_m = max(max_red_drift_m, drift)
                            if (time.monotonic() - red_seen_t) >= 1.2:
                                assert _call_srv(srv_tl_green, SetBool.Request(data=True)).success is True
                                switched_green = True
                    if st.state == "COMPLETED":
                        break
                    time.sleep(0.04)

                st = driver.status
                frames = driver.captured_frames
                bypass_ev = next(
                    (ev for ev in st.events if ev.get("event") == "construction_bypass_past_cones"),
                    {},
                )
                return (
                    traj,
                    frames,
                    {
                        "state": st.state,
                        "outcome": st.mission_outcome,
                        "saw_red": st.traffic_light_saw_red,
                        "cleared_green": st.traffic_light_cleared_green,
                        "max_red_drift_m": round(max_red_drift_m, 4),
                        "junction_decision": st.junction_decision,
                        "construction_sign_seen": st.construction_sign_seen,
                        "bypass_completed": st.construction_bypass_completed,
                        "lidar_cleared": bool(bypass_ev.get("lidar_cleared", False)),
                        "parking_sign_seen": st.parking_sign_seen,
                        "parked": st.parking_completed,
                        "final_xy": traj[-1],
                        "contacts": sorted(contacts),
                        "events": list(st.events),
                    },
                )
            finally:
                driver.stop()

        # Scenario A: Red -> Green -> South Gantry -> West 'straight' -> North Construction Bypass -> Merge Back
        traj_a, frames_a, sum_a = _run_scenario("scenario_a", right_turn=False)
        assert sum_a["state"] == "COMPLETED" and sum_a["outcome"] == "bypass_complete", sum_a
        assert sum_a["saw_red"] is True and sum_a["cleared_green"] is True
        assert sum_a["max_red_drift_m"] < 0.03, f"Drifted during RED traffic light: {sum_a}"
        assert sum_a["junction_decision"] == "straight"
        assert sum_a["construction_sign_seen"] is True
        assert sum_a["bypass_completed"] is True
        assert sum_a["lidar_cleared"] is True, f"Expected LiDAR left-clearance trigger: {sum_a['events']}"
        assert not sum_a["contacts"], f"Scenario A non-ground contacts: {sum_a['contacts']}"
        # Confirm trajectory actually entered the North clear bypass zone (y in [0.58, 1.22], x in [-0.85, 0.85]).
        in_bypass = [pt for pt in traj_a if -0.85 <= pt[0] <= 0.85 and 0.58 <= pt[1] <= 1.22]
        assert len(in_bypass) >= 15, "Scenario A trajectory did not traverse North inner bypass zone"

        # Scenario B: Red -> Green -> West 'right_turn' -> Central Street -> Blue 'P' Sign -> Parking Bay Stop
        traj_b, frames_b, sum_b = _run_scenario("scenario_b", right_turn=True)
        assert sum_b["state"] == "COMPLETED" and sum_b["outcome"] == "parked", sum_b
        assert sum_b["saw_red"] is True and sum_b["cleared_green"] is True
        assert sum_b["max_red_drift_m"] < 0.03, f"Drifted during RED traffic light: {sum_b}"
        assert sum_b["junction_decision"] == "right_turn"
        assert sum_b["parking_sign_seen"] is True and sum_b["parked"] is True
        assert not sum_b["contacts"], f"Scenario B non-ground contacts: {sum_b['contacts']}"
        fx, fy = sum_b["final_xy"]
        assert -0.25 <= fx <= 0.25 and -0.55 <= fy <= -0.05, (
            f"Scenario B stopped outside 0.60x0.60 m parking bay: ({fx:.3f}, {fy:.3f})"
        )

        # Render 1280x960 (4:3) evidence sheet from the ACTUAL driven runs & onboard frames.
        _render_evidence_sheet(sim, traj_a, traj_b, frames_a, frames_b, sum_a, sum_b, EVIDENCE_PNG_PATH)
        assert EVIDENCE_PNG_PATH.is_file()
        ev_img = Image.open(EVIDENCE_PNG_PATH)
        assert ev_img.size == (1280, 960), f"Expected 1280x960 (4:3), got {ev_img.size}"
        assert float(np.std(np.asarray(ev_img, dtype=np.float32))) > 20.0
    finally:
        ctl_stop.set()
        if ctl_thread is not None:
            ctl_thread.join(timeout=2.0)
        if ctl_exec is not None:
            try:
                ctl_exec.shutdown()
            except Exception:
                pass
        if ctl_node is not None:
            try:
                ctl_node.destroy_node()
            except Exception:
                pass
        if ctl_ctx.ok():
            try:
                rclpy.shutdown(context=ctl_ctx)
            except Exception:
                pass
        bridge.stop()
        sim.stop()


# ---------------------------------------------------------------------------
# Live ROS 2 Jazzy Verification 3: mode=real switch with external standalone loopback node (NO MuJoCo)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_RCLPY, reason="ROS 2 Jazzy rclpy not on PYTHONPATH")
def test_live_mode_real_switch_without_simulator_loopback_ros2(monkeypatch):
    """Prove mode=real (bringup + Ros2Runtime) switches cleanly to external ROS 2 graph with NO simulator."""
    domain_id = _isolated_domain_id(8, 98)
    monkeypatch.setenv("ROS_DOMAIN_ID", str(domain_id))

    # 1. Confirm body.yaml preserves real hardware safety gate (verified: false, use_sim_time: false).
    body_yaml = yaml.safe_load((REPO_ROOT / "bodies" / "mobile-lekiwi" / "body.yaml").read_text(encoding="utf-8"))
    assert body_yaml["buses"]["real"]["verified"] is False
    assert body_yaml["buses"]["real"]["settings"]["use_sim_time"] is False

    import rclpy
    from geometry_msgs.msg import TransformStamped, TwistStamped
    from nav_msgs.msg import Odometry
    from rclpy.context import Context
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
    from sensor_msgs.msg import CameraInfo, Image as RosImage, Imu, JointState, LaserScan
    from tf2_msgs.msg import TFMessage

    from nerv_runtime_ros2.kinematics import yaw_to_quat_xyzw
    from nerv_runtime_ros2.runtime import Ros2Runtime
    from nerv_runtime_sdk.contracts import EnvironmentBinding, RobotProfile

    # 2. Standalone external ROS 2 loopback node (wall-clock, NO MuJoCo, emulates Pi 5 lekiwi_ros2 topics).
    loop_ctx = Context()
    loop_node = None
    loop_exec = None
    loop_stop = threading.Event()
    loop_threads: list[threading.Thread] = []
    state_lock = threading.Lock()
    state = {"x": 0.0, "y": 0.0, "yaw": 0.0, "vx": 0.0, "vy": 0.0, "wz": 0.0, "cmd_t": 0.0}
    tf_edges: set[tuple[str, str]] = set()
    tf_lock = threading.Lock()

    real_bringup: bringup.BringupSession | None = None
    runtime: Ros2Runtime | None = None

    try:
        rclpy.init(args=None, context=loop_ctx)
        loop_node = rclpy.create_node("standalone_real_lekiwi_loopback", context=loop_ctx)
        rel_qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=10,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.VOLATILE,
        )
        static_qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=50,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )

        odom_pub = loop_node.create_publisher(Odometry, "/base_controller/odom", rel_qos)
        tf_pub = loop_node.create_publisher(TFMessage, "/tf", rel_qos)
        scan_pub = loop_node.create_publisher(LaserScan, "/scan", rel_qos)
        img_pub = loop_node.create_publisher(RosImage, "/front_camera/image_raw", rel_qos)
        ci_pub = loop_node.create_publisher(CameraInfo, "/front_camera/camera_info", rel_qos)
        js_pub = loop_node.create_publisher(JointState, "/joint_states", rel_qos)
        imu_pub = loop_node.create_publisher(Imu, "/imu/data", rel_qos)

        def _on_cmd(msg: Any) -> None:
            with state_lock:
                state["vx"] = float(msg.twist.linear.x)
                state["vy"] = float(msg.twist.linear.y)
                state["wz"] = float(msg.twist.angular.z)
                state["cmd_t"] = time.monotonic()

        def _on_tf(msg: Any) -> None:
            with tf_lock:
                for tr in msg.transforms:
                    tf_edges.add((tr.header.frame_id, tr.child_frame_id))

        loop_node.create_subscription(TwistStamped, "/base_controller/cmd_vel", _on_cmd, rel_qos)
        loop_node.create_subscription(TFMessage, "/tf", _on_tf, rel_qos)
        loop_node.create_subscription(TFMessage, "/tf_static", _on_tf, static_qos)

        loop_exec = SingleThreadedExecutor(context=loop_ctx)
        loop_exec.add_node(loop_node)

        def _spin_loop() -> None:
            while not loop_stop.is_set() and loop_ctx.ok():
                try:
                    loop_exec.spin_once(timeout_sec=0.02)
                except Exception:
                    break

        frame_rgb = np.full((480, 640, 3), 96, dtype=np.uint8)
        frame_rgb[100:220, 220:420] = (32, 148, 220)
        frame_bytes = frame_rgb.tobytes()
        ranges_450 = [2.5] * 450

        def _pub_loop() -> None:
            dt = 0.02
            tick = 0
            while not loop_stop.is_set() and loop_ctx.ok():
                now = time.monotonic()
                stamp = loop_node.get_clock().now().to_msg()
                with state_lock:
                    if (now - state["cmd_t"]) > 0.35:
                        vx = vy = wz = 0.0
                    else:
                        vx, vy, wz = state["vx"], state["vy"], state["wz"]
                    c, s = math.cos(state["yaw"]), math.sin(state["yaw"])
                    state["x"] += (c * vx - s * vy) * dt
                    state["y"] += (s * vx + c * vy) * dt
                    state["yaw"] = (state["yaw"] + wz * dt + math.pi) % (2.0 * math.pi) - math.pi
                    x, y, yaw = state["x"], state["y"], state["yaw"]

                qx, qy, qz, qw = yaw_to_quat_xyzw(yaw)
                om = Odometry()
                om.header.stamp = stamp
                om.header.frame_id = "odom"
                om.child_frame_id = "base_footprint"
                om.pose.pose.position.x = x
                om.pose.pose.position.y = y
                om.pose.pose.orientation.x = qx
                om.pose.pose.orientation.y = qy
                om.pose.pose.orientation.z = qz
                om.pose.pose.orientation.w = qw
                om.twist.twist.linear.x = vx
                om.twist.twist.linear.y = vy
                om.twist.twist.angular.z = wz
                odom_pub.publish(om)

                tr = TransformStamped()
                tr.header.stamp = stamp
                tr.header.frame_id = "odom"
                tr.child_frame_id = "base_footprint"
                tr.transform.translation.x = x
                tr.transform.translation.y = y
                tr.transform.rotation.x = qx
                tr.transform.rotation.y = qy
                tr.transform.rotation.z = qz
                tr.transform.rotation.w = qw
                tf_pub.publish(TFMessage(transforms=[tr]))

                js = JointState()
                js.header.stamp = stamp
                js.name = ["base_left_wheel", "base_back_wheel", "base_right_wheel"]
                js.position = [0.0, 0.0, 0.0]
                js.velocity = [0.0, 0.0, 0.0]
                js_pub.publish(js)

                imu = Imu()
                imu.header.stamp = stamp
                imu.header.frame_id = "imu_link"
                imu.orientation.w = 1.0
                imu.linear_acceleration.z = 9.81
                imu_pub.publish(imu)

                if tick % 5 == 0:
                    sc = LaserScan()
                    sc.header.stamp = stamp
                    sc.header.frame_id = "laser_frame"
                    sc.angle_min = 0.0
                    sc.angle_increment = 2.0 * math.pi / 450.0
                    sc.angle_max = 449.0 * sc.angle_increment
                    sc.range_min = 0.02
                    sc.range_max = 12.0
                    sc.ranges = list(ranges_450)
                    scan_pub.publish(sc)

                    im = RosImage()
                    im.header.stamp = stamp
                    im.header.frame_id = "front_camera_optical_frame"
                    im.height = 480
                    im.width = 640
                    im.encoding = "rgb8"
                    im.step = 640 * 3
                    im.data = frame_bytes
                    img_pub.publish(im)

                    ci = CameraInfo()
                    ci.header.stamp = stamp
                    ci.header.frame_id = "front_camera_optical_frame"
                    ci.width = 640
                    ci.height = 480
                    ci.k = [376.725, 0.0, 320.0, 0.0, 376.725, 240.0, 0.0, 0.0, 1.0]
                    ci_pub.publish(ci)

                tick += 1
                loop_stop.wait(dt)

        for target in (_spin_loop, _pub_loop):
            th = threading.Thread(target=target, daemon=True)
            th.start()
            loop_threads.append(th)

        # 3. Start lekiwi_city_bringup in --mode real (must NOT start nerv-world-ros2).
        real_bringup = bringup.BringupSession(
            bringup.BringupConfig(mode="real", variant="base", domain_id=domain_id),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        started = real_bringup.start()
        assert [name for name, _pid in started] == ["robot_state_publisher"]

        tf_deadline = time.monotonic() + 6.0
        req_real_edges = {
            ("odom", "base_footprint"),
            ("base_footprint", "base_link"),
            ("base_link", "laser_frame"),
            ("base_link", "front_camera_link"),
        }
        while time.monotonic() < tf_deadline:
            with tf_lock:
                if req_real_edges <= tf_edges:
                    break
            time.sleep(0.05)
        with tf_lock:
            assert req_real_edges <= tf_edges, f"Real-mode TF missing {req_real_edges - tf_edges}"

        # 4. Attach Ros2Runtime in mode="real" (use_sim_time=False) and verify identical Protocol 3.1 flow!
        real_settings = dict(body_yaml["buses"]["real"]["settings"])
        real_settings["prepare_wait_s"] = 4.0
        real_settings["hold_still_s"] = 0.15
        real_settings["hold_settle_s"] = 2.0
        profile = RobotProfile(
            id="mobile-lekiwi",
            family="mobile_base",
            label="LeKiwi real loopback",
            configuration={"sensors": body_yaml["sensors"]},
        )
        binding = EnvironmentBinding(
            id="mobile-lekiwi:real:loopback",
            profile_id="mobile-lekiwi",
            mode="real",
            provider="ros2",
            world="",
            configuration=real_settings,
        )
        runtime = Ros2Runtime(profile, binding)
        prep = runtime.prepare()
        assert prep["ok"] is True
        assert prep["preparation"]["use_sim_time"] is False

        obs_deadline = time.monotonic() + 5.0
        obs_state: dict[str, Any] = {}
        obs_imgs: list[tuple[str, bytes]] = []
        while time.monotonic() < obs_deadline:
            obs_state, obs_imgs = runtime.observe()
            if obs_imgs and obs_state.get("lidar") and obs_state.get("odometry"):
                break
            time.sleep(0.05)
        assert len(obs_imgs) == 1 and obs_imgs[0][0] == "camera:front"
        assert Image.open(io.BytesIO(obs_imgs[0][1])).size == (640, 480)
        assert len(obs_state["lidar"]["sectors_12"]) == 12
        assert not (_all_keys_recursive(obs_state) & TRUTH_KEYS)

        assert runtime.supervise(obs_state["frame_seq"])["ok"] is True
        runtime.set_armed(True)

        mv = runtime.invoke("move_relative", dx_m=0.18, dy_m=0.0, dyaw_deg=0.0, speed_m_s=0.18, timeout_s=5.0)
        assert mv["ok"] is True and mv["data"]["reached"] is True and mv["data"]["stop_confirmed"] is True
        with state_lock:
            assert state["x"] == pytest.approx(0.18, abs=0.035)

        hold_res = runtime.hold("real_mode_estop")
        assert hold_res["held"] is True and hold_res["stop_confirmed"] is True
        assert runtime.status()["stop_evidence"]["stop_confirmed"] is True
    finally:
        if runtime is not None:
            runtime.close()
        if real_bringup is not None:
            real_bringup.stop()
        loop_stop.set()
        for th in loop_threads:
            th.join(timeout=2.0)
        if loop_exec is not None:
            try:
                loop_exec.shutdown()
            except Exception:
                pass
        if loop_node is not None:
            try:
                loop_node.destroy_node()
            except Exception:
                pass
        if loop_ctx.ok():
            try:
                rclpy.shutdown(context=loop_ctx)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Live ROS 2 Jazzy Verification 4: Full NERV Host + BrainCore/AgentGateway + MCP stdio + Ros2Runtime
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_RCLPY, reason="ROS 2 Jazzy rclpy not on PYTHONPATH")
def test_live_nerv_host_brain_core_mcp_protocol_city_sandbox_e2e(tmp_path, monkeypatch):
    """End-to-end MCP stdio -> Host HTTP -> BrainCore/AgentGateway -> Ros2Runtime -> nerv-world-ros2."""
    from fastapi import FastAPI
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    import uvicorn

    from nerv import paths
    from nerv.platform.hub import Nerv
    from nerv.platform.mcp_host import publish_host
    from nerv.platform import project_api
    from nerv.platform.registry import Registry
    from nerv.platform.session import SessionStore

    domain_id = _isolated_domain_id(9, 99)
    nerv_home = tmp_path / "nerv_home"
    nerv_home.mkdir(parents=True)

    monkeypatch.setenv("ROS_DOMAIN_ID", str(domain_id))
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.setenv("LIBGL_ALWAYS_SOFTWARE", "1")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    monkeypatch.setenv("NERV_HOME", str(nerv_home))
    monkeypatch.setenv("NERV_STORAGE_HOME", str(nerv_home))
    monkeypatch.setattr(paths, "NERV_HOME", str(nerv_home))
    monkeypatch.setattr(paths, "DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(paths, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(paths, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(paths, "node_coordination_dir", lambda: str(tmp_path / "coord"))

    # Temporary dist-info + nerv-world-ros2 executable shim (no mutations to checkout or managed venv).
    meta_dir = tmp_path / "site_meta"
    dist_info = meta_dir / "nerv_runtime_ros2-1.2.1.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: nerv-runtime-ros2\nVersion: 1.2.1\n")
    (dist_info / "entry_points.txt").write_text("[nerv.runtime_providers]\nros2 = nerv_runtime_ros2:Ros2Provider\n")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "nerv-world-ros2"
    shim.write_text(
        f"#!{sys.executable}\nfrom nerv_bridge_mujoco_ros2.world_bridge import main\nraise SystemExit(main())\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    py_path = os.pathsep.join(
        [
            str(meta_dir),
            str(REPO_ROOT / "src"),
            str(REPO_ROOT / "packages" / "nerv-runtime-sdk" / "src"),
            str(REPO_ROOT / "packages" / "nerv-runtime-ros2" / "src"),
            str(REPO_ROOT / "packages" / "nerv-bridge-mujoco-ros2" / "src"),
        ]
    )
    monkeypatch.setenv("PYTHONPATH", py_path)

    reg = Registry(roots=[str(REPO_ROOT)])
    store = SessionStore(root=str(tmp_path / "sessions"))
    hub = Nerv(registry=reg, store=store)
    projects, core = project_api.services(hub)

    # Start real NERV Host HTTP server on an ephemeral loopback port for MCP HostBridge.
    host_port = _free_port()
    app = FastAPI(title="NERV Test Host MCP E2E")
    app.include_router(project_api.router(lambda: hub))
    receipt = publish_host(nerv_home, "127.0.0.1", host_port)
    assert receipt is not None
    app.state.agent_host_instance = receipt["instance_id"]

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=host_port, log_level="error"))
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()

    try:
        import urllib.request

        t_srv = time.monotonic() + 6.0
        while time.monotonic() < t_srv:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{host_port}/api/agent-connections", timeout=1.0) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.05)

        # Operator setup: create External VLM ControlScheme, Project, paired MCP Agent, and SharedWorld city-sandbox.
        scheme = hub.schemes.save(
            {
                "name": "LeKiwi MCP City Scheme",
                "robot": "mobile-lekiwi",
                "mode": "sim",
                "template": "external_vlm",
                "actions": ["drive_velocity", "move_relative", "stop_base"],
                "max_runtime_s": 90.0,
                "action_budget": 12,
            }
        )
        proj = projects.create(
            {
                "name": "LeKiwi City MCP E2E",
                "mode": "sim",
                "robot": "mobile-lekiwi",
                "world": "city-sandbox",
                "execution": "external_vlm",
                "scheme": scheme.id,
                "scheme_revision": scheme.revision,
            }
        )
        pid = proj["id"]
        conn = core.create("City MCP Agent", [pid], permissions=["observe", "control"])
        cid = conn["connection"]["id"]

        w = projects.worlds.create("city-sandbox", "mobile-lekiwi")
        w = projects.worlds.prepare(w)
        assert w["status"] == "ready"

        binding = core.reserve(pid, cid)
        rid = binding["robot_instance_id"]
        res_rec = projects.resources.bind_world(pid, w["world_instance_id"])
        res_rec = projects.resources.save(dict(res_rec, allow_control=True))
        # Spawn on North straight facing construction cones (~0.62 m ahead) so one continuous MCP session
        # exercises observe -> supervise -> clean move_relative -> live LiDAR obstacle brake -> hold.
        w = projects.worlds.add_robot(res_rec, {"x": -0.62, "y": 1.50, "z": 0.0, "yaw": 0.0})
        assert w["topology_revision"] == 2
        hub.body_client(rid).approve()

        # Connect an actual MCP stdio ClientSession to nerv.platform.mcp_host.serve()!
        mcp_env = {
            k: os.environ[k]
            for k in ("PATH", "PYTHONPATH", "HOME", "SYSTEMROOT", "ROS_DOMAIN_ID")
            if k in os.environ
        }
        mcp_env.update(
            NERV_HOME=str(nerv_home),
            NERV_STORAGE_HOME=str(nerv_home),
            PYTHONDONTWRITEBYTECODE="1",
        )
        mcp_prog = (
            "import asyncio; "
            "from nerv.platform import mcp_host; "
            f"asyncio.run(mcp_host.serve({cid!r}, {binding['brain_instance_id']!r}))"
        )
        params = StdioServerParameters(command=sys.executable, args=["-c", mcp_prog], env=mcp_env)

        async def _run_mcp_flow() -> None:
            async with stdio_client(params) as (read_s, write_s):
                async with ClientSession(read_s, write_s) as mcp_sess:
                    init = await mcp_sess.initialize()
                    assert init.serverInfo.name == "nerv-host"
                    tool_names = {t.name for t in (await mcp_sess.list_tools()).tools}
                    assert {
                        "run_start",
                        "observe",
                        "control_acquire",
                        "acknowledge",
                        "task_start",
                        "action",
                        "task_cancel",
                    } <= tool_names

                    async def _mcp_call(name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], list[Any]]:
                        res = await mcp_sess.call_tool(name, arguments)
                        assert not res.isError, f"MCP tool {name} failed: {res.content}"
                        payload = json.loads(res.content[0].text)
                        img_blocks = [b for b in res.content if getattr(b, "type", "") == "image"]
                        return payload, img_blocks

                    r_run, _ = await _mcp_call("run_start", {"project_id": pid, "request_id": "mcp-run-1"})
                    assert r_run["run"]["status"] == "running"

                    # 1. observe() over MCP: verify native JPEG camera image + 12-sector LiDAR + ZERO truth leakage.
                    obs1: dict[str, Any] = {}
                    imgs1: list[Any] = []
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline:
                        obs1, imgs1 = await _mcp_call("observe", {"project_id": pid})
                        if imgs1 and obs1["state"].get("lidar") and obs1["state"].get("odometry"):
                            break
                        await asyncio.sleep(0.1)
                    assert len(imgs1) == 1 and imgs1[0].mimeType == "image/jpeg"
                    jpg_bytes = base64.b64decode(imgs1[0].data)
                    assert jpg_bytes.startswith(b"\xff\xd8\xff")
                    assert Image.open(io.BytesIO(jpg_bytes)).size == (640, 480)
                    assert len(obs1["state"]["lidar"]["sectors_12"]) == 12
                    assert not (_all_keys_recursive(obs1["state"]) & TRUTH_KEYS)

                    # 2. control_acquire + fresh observe + acknowledge (supervise) + task_start.
                    acq, _ = await _mcp_call(
                        "control_acquire", {"project_id": pid, "receipt_id": obs1["receipt_id"]}
                    )
                    assert acq["ok"] is True

                    obs2, _ = await _mcp_call("observe", {"project_id": pid})
                    ack, _ = await _mcp_call(
                        "acknowledge", {"project_id": pid, "receipt_id": obs2["receipt_id"]}
                    )
                    assert ack["ok"] is True

                    ts, _ = await _mcp_call(
                        "task_start",
                        {"project_id": pid, "request_id": "mcp-task-1", "goal": "Approach North construction cones"},
                    )
                    assert ts["ok"] is True
                    tid, tver = ts["data"]["task_id"], ts["data"]["version"]

                    # 3. Bounded move_relative forward (+0.14 m) in clear corridor -> reaches goal cleanly.
                    act1, _ = await _mcp_call(
                        "action",
                        {
                            "project_id": pid,
                            "request_id": "mcp-act-1",
                            "task_id": tid,
                            "version": tver,
                            "action": "move_relative",
                            "arguments": {"dx_m": 0.14, "dy_m": 0.0, "dyaw_deg": 0.0, "speed_m_s": 0.22},
                        },
                    )
                    assert act1["ok"] is True and act1["data"]["reached"] is True, act1
                    assert act1["data"]["stop_confirmed"] is True

                    # Refresh supervision receipt before issuing the second motion primitive.
                    obs3, _ = await _mcp_call("observe", {"project_id": pid})
                    ack3, _ = await _mcp_call(
                        "acknowledge", {"project_id": pid, "receipt_id": obs3["receipt_id"]}
                    )
                    assert ack3["ok"] is True

                    # 4. Command forward move (+0.70 m) toward North construction cones -> live LiDAR obstacle brake!
                    act_brake, _ = await _mcp_call(
                        "action",
                        {
                            "project_id": pid,
                            "request_id": "mcp-act-brake",
                            "task_id": tid,
                            "version": tver,
                            "action": "move_relative",
                            "arguments": {"dx_m": 0.70, "dy_m": 0.0, "dyaw_deg": 0.0, "speed_m_s": 0.22},
                        },
                    )
                    assert act_brake["ok"] is True, act_brake
                    assert act_brake["data"]["brake_triggered"] is True, act_brake
                    assert act_brake["data"]["reason"] == "lidar_obstacle", act_brake
                    assert act_brake["data"]["stop_confirmed"] is True, act_brake

                    # 5. Operator emergency hold confirms quiet stop window.
                    hold_res = hub.body_client(rid).post("/hold", {"reason": "mcp_e2e_estop"})
                    assert hold_res["held"] is True and hold_res["stop_confirmed"] is True

                    tc1, _ = await _mcp_call(
                        "task_cancel", {"project_id": pid, "request_id": "mcp-cancel-1"}
                    )
                    assert tc1["ok"] is True and tc1["stop_confirmed"] is True
                    re1, _ = await _mcp_call("run_end", {"project_id": pid, "request_id": "mcp-end-1"})
                    assert re1["ok"] is True

        asyncio.run(_run_mcp_flow())

        projects.worlds.remove_robot(projects.resources.for_project(pid))
        assert projects.worlds.stop(w["world_instance_id"])["ok"] is True
    finally:
        server.should_exit = True
        srv_thread.join(timeout=5.0)
        project_api.shutdown(hub)
        hub.launcher.stop_all()
        assert not hub.launcher.nodes


# ---------------------------------------------------------------------------
# Live ROS 2 Jazzy Verification 5: --variant full TF/wrist cam, --with-driver CLI, crash cleanup
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_RCLPY, reason="ROS 2 Jazzy rclpy not on PYTHONPATH")
def test_live_bringup_full_variant_combined_with_driver_and_crash_cleanup(monkeypatch):
    """Verify --variant full TF+wrist cam, combined --with-driver completion, and critical-child teardown."""
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.setenv("LIBGL_ALWAYS_SOFTWARE", "1")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")

    import rclpy
    from rclpy.context import Context
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
    from sensor_msgs.msg import Image as RosImage
    from tf2_msgs.msg import TFMessage

    # Derive both isolated domains from caller ROS_DOMAIN_ID before monkeypatch mutates env.
    dom_full = _isolated_domain_id(10, 94)
    dom_drv = _isolated_domain_id(11, 95)

    # Part A: --variant full live TF tree (arm + wrist_camera_optical_frame) + dual cameras + SIGINT.
    monkeypatch.setenv("ROS_DOMAIN_ID", str(dom_full))
    env_full = bringup.build_ros2_env(domain_id=dom_full)
    env_full.update(MUJOCO_GL="egl", LIBGL_ALWAYS_SOFTWARE="1", CUDA_VISIBLE_DEVICES="-1")
    proc_full = subprocess.Popen(
        [
            sys.executable,
            str(BRINGUP_SCRIPT),
            "--mode",
            "sim",
            "--variant",
            "full",
            "--domain-id",
            str(dom_full),
            "--no-http",
        ],
        env=env_full,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    ctx = Context()
    node = None
    ex = None
    stop_ev = threading.Event()
    th = None
    edges: set[tuple[str, str]] = set()
    cam_counts = {"front": 0, "wrist": 0}
    lock = threading.Lock()
    full_pids: list[int] = []
    try:
        assert proc_full.stdout is not None
        banner = ""
        t_b = time.monotonic() + 10.0
        while time.monotonic() < t_b:
            line = proc_full.stdout.readline()
            if "[lekiwi_city_bringup]" in line:
                banner = line.strip()
                break
            if proc_full.poll() is not None:
                break
        assert banner, f"Full bringup missing banner (rc={proc_full.poll()})"
        full_pids = [int(m) for m in re.findall(r"pid=(\d+)", banner)]
        assert len(full_pids) == 2

        rclpy.init(args=None, context=ctx)
        node = rclpy.create_node("test_full_variant_e2e", context=ctx)
        dyn_qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=50,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.VOLATILE,
        )
        st_qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=50,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )
        cam_qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=5,
            reliability=ReliabilityPolicy.BEST_EFFORT,
            durability=DurabilityPolicy.VOLATILE,
        )

        def _on_tf(msg: Any) -> None:
            with lock:
                for tr in msg.transforms:
                    edges.add((tr.header.frame_id, tr.child_frame_id))

        def _on_front(_msg: Any) -> None:
            with lock:
                cam_counts["front"] += 1

        def _on_wrist(_msg: Any) -> None:
            with lock:
                cam_counts["wrist"] += 1

        node.create_subscription(TFMessage, "/tf", _on_tf, dyn_qos)
        node.create_subscription(TFMessage, "/tf_static", _on_tf, st_qos)
        node.create_subscription(RosImage, "/front_camera/image_raw", _on_front, cam_qos)
        node.create_subscription(RosImage, "/wrist_camera/image_raw", _on_wrist, cam_qos)
        ex = SingleThreadedExecutor(context=ctx)
        ex.add_node(node)

        def _spin() -> None:
            while not stop_ev.is_set() and ctx.ok():
                try:
                    ex.spin_once(timeout_sec=0.02)
                except Exception:
                    break

        th = threading.Thread(target=_spin, daemon=True)
        th.start()

        req_full_edges = {
            ("odom", "base_footprint"),
            ("base_footprint", "base_link"),
            ("base_link", "arm_base_link"),
            ("arm_gripper_link", "wrist_camera_link"),
            ("wrist_camera_link", "wrist_camera_optical_frame"),
        }
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            with lock:
                if req_full_edges <= edges and cam_counts["front"] > 0 and cam_counts["wrist"] > 0:
                    break
            time.sleep(0.05)
        with lock:
            assert req_full_edges <= edges, f"Missing full-variant TF edges: {req_full_edges - edges}"
            assert cam_counts["front"] > 0 and cam_counts["wrist"] > 0, cam_counts
    finally:
        stop_ev.set()
        if th is not None:
            th.join(timeout=2.0)
        if ex is not None:
            try:
                ex.shutdown()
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
        if proc_full.poll() is None:
            proc_full.send_signal(signal.SIGINT)
        out_f, err_f = proc_full.communicate(timeout=10.0)

    assert proc_full.returncode == 0, f"Full bringup SIGINT rc={proc_full.returncode}: {err_f}"
    rsp_bad = [
        ln
        for ln in (out_f + "\n" + err_f).splitlines()
        if "robot_state_publisher" in ln and ("[WARN]" in ln or "[ERROR]" in ln or "[FATAL]" in ln)
    ]
    assert not rsp_bad, f"Unexpected full-variant RSP warnings/errors: {rsp_bad}"
    time.sleep(0.15)
    for pid in full_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

    # Part B: Combined --with-driver CLI run + critical-child crash teardown (0 orphans).
    env_drv = dict(os.environ)
    env_drv.update(
        ROS_DOMAIN_ID=str(dom_drv),
        MUJOCO_GL="egl",
        LIBGL_ALWAYS_SOFTWARE="1",
        CUDA_VISIBLE_DEVICES="-1",
    )
    proc_drv = subprocess.Popen(
        [
            sys.executable,
            str(BRINGUP_SCRIPT),
            "--mode",
            "sim",
            "--variant",
            "base",
            "--domain-id",
            str(dom_drv),
            "--traffic-light-mode",
            "auto",
            "--junction-sign",
            "right_turn",
            "--realtime-factor",
            "2.5",
            "--no-http",
            "--with-driver",
        ],
        env=env_drv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    drv_lines: list[str] = []
    drv_pids: list[int] = []
    driver_completed = False
    try:
        assert proc_drv.stdout is not None
        t_d = time.monotonic() + 40.0
        while time.monotonic() < t_d:
            ln = proc_drv.stdout.readline()
            if not ln:
                if proc_drv.poll() is not None:
                    break
                time.sleep(0.05)
                continue
            drv_lines.append(ln.rstrip())
            if "child city_autonomous_driver exited with code 0" in ln:
                driver_completed = True
                break
        assert driver_completed, f"--with-driver did not complete cleanly: {drv_lines[-15:]}"
        joined = "\n".join(drv_lines)
        assert "outcome=parked" in joined
        drv_pids = [int(m) for m in re.findall(r"pid=(\d+)", joined)]
        assert len(drv_pids) == 3

        # Simulate critical child crash (kill robot_state_publisher) -> bringup exits non-zero & reaps world.
        rsp_pid = drv_pids[1]
        os.kill(rsp_pid, signal.SIGKILL)
        rest, _ = proc_drv.communicate(timeout=10.0)
        assert proc_drv.returncode != 0, f"Expected non-zero exit after critical crash, got 0: {rest}"
    finally:
        if proc_drv.poll() is None:
            proc_drv.send_signal(signal.SIGTERM)
            proc_drv.communicate(timeout=10.0)

    time.sleep(0.15)
    for pid in drv_pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


# ---------------------------------------------------------------------------
# Live ROS 2 Jazzy Verification 6: Continuous multi-lap & perturbed/noisy stress test
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_RCLPY, reason="ROS 2 Jazzy rclpy not on PYTHONPATH")
def test_live_continuous_multilap_and_perturbed_noisy_driving(monkeypatch):
    """Verify --continuous Lap 1 -> Lap 2 live sign switch AND perturbed start + noisy LiDAR (0 contacts)."""
    monkeypatch.setenv("ROS_DOMAIN_ID", str(_isolated_domain_id(12, 93)))
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.setenv("LIBGL_ALWAYS_SOFTWARE", "1")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")

    import mujoco
    from nerv_bridge_mujoco_ros2.world_bridge import MuJoCoRos2Sim, Ros2WorldPublisher

    sim = MuJoCoRos2Sim(
        ARENA_BASE,
        world_name="city-sandbox",
        body_name="mobile-lekiwi",
        traffic_light_mode="green",
        junction_sign="straight",
        lidar_noise_std_m=0.025,
        enable_renderer=True,
        physics={"realtime_factor": 2.5},
    )
    bridge = Ros2WorldPublisher(sim, odom_hz=50.0, lidar_hz=12.0, camera_fps=18.0)
    gnd_id = mujoco.mj_name2id(sim.model, mujoco.mjtObj.mjOBJ_GEOM, "city_ground_col")

    try:
        sim.start()
        # Start with lateral +0.08 m and yaw +10 deg perturbation + 25 mm Gaussian LiDAR noise.
        sim.reset((0.60, -1.50 + 0.08, 0.0, math.pi + math.radians(10.0)))
        bridge.start()
        time.sleep(0.25)

        driver = cad.CityAutonomousDriverNode(
            config=cad.DriverConfig(stop_on_complete=False),
            use_sim_time=True,
            rate_hz=15.0,
            node_name="city_drv_continuous_noisy",
        )
        contacts: set[str] = set()
        switched_lap2 = False
        final_xy = (0.0, 0.0)
        driver.start()
        t0 = time.monotonic()
        try:
            while time.monotonic() - t0 < 55.0:
                with sim._lock:
                    final_xy = (float(sim.data.qpos[sim.free_qadr]), float(sim.data.qpos[sim.free_qadr + 1]))
                    for ci in range(sim.data.ncon):
                        con = sim.data.contact[ci]
                        for g in (con.geom1, con.geom2):
                            if int(sim.model.geom_group[g]) == 4 and int(g) != gnd_id:
                                contacts.add(
                                    mujoco.mj_id2name(sim.model, mujoco.mjtObj.mjOBJ_GEOM, g) or f"geom_{g}"
                                )
                st = driver.status
                if st.laps_completed >= 1 and not switched_lap2:
                    sim.set_junction_sign("right_turn")
                    switched_lap2 = True
                if st.state == "COMPLETED":
                    break
                time.sleep(0.05)

            st = driver.status
            assert st.laps_completed >= 1, f"Did not cycle continuous lap 1 -> lap 2: {st}"
            assert st.construction_bypass_completed is True
            assert st.junction_decision == "right_turn"
            assert st.parking_completed is True and st.mission_outcome == "parked"
            assert not contacts, f"Non-ground contacts during continuous noisy run: {sorted(contacts)}"
            fx, fy = final_xy
            assert -0.25 <= fx <= 0.25 and -0.55 <= fy <= -0.05, f"Parked outside bay: ({fx:.3f}, {fy:.3f})"
            # Confirm event timestamps come from ROS 2 /clock sim time (not raw host monotonic uptime).
            assert st.events and 0.0 <= st.events[0]["t"] < 200.0, st.events[:3]
        finally:
            driver.stop()
    finally:
        bridge.stop()
        sim.stop()
