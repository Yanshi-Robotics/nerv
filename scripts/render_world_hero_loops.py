#!/usr/bin/env python3
"""Render seamless 10-second looping hero MP4 animations for all NERV Worlds.

Each simulation world is rendered offline with MuJoCo at 960x540 (16:9), 24 fps
(240 frames = 10.0 s) on a closed sinusoidal/orbital camera curve so frame N-1
flows seamlessly into frame 0 with zero jump cut. Real World renders a gentle
seamless Ken Burns studio pan/zoom loop from the high-resolution cover artwork.

Usage:
    ~/.nerv/dev/venv/<hash>/bin/python scripts/render_world_hero_loops.py
    ~/.nerv/dev/venv/<hash>/bin/python scripts/render_world_hero_loops.py --preview-only
"""
from __future__ import annotations

import argparse
import math
import os
from pathlib import Path
import subprocess
import sys

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
WORLDS_PUBLIC = REPO_ROOT / "frontend" / "public" / "worlds"

WIDTH = 960
HEIGHT = 540
FPS = 24
DURATION_S = 10
N_FRAMES = FPS * DURATION_S


def _set_camera_lookat(cam, eye: tuple[float, float, float], target: tuple[float, float, float]) -> None:
    import mujoco

    ex, ey, ez = eye
    tx, ty, tz = target
    dx, dy, dz = ex - tx, ey - ty, ez - tz
    dist = math.sqrt(dx * dx + dy * dy + dz * dz)
    horiz = math.hypot(dx, dy)
    # MuJoCo free camera: azimuth is angle of look-direction from +X toward +Y in XY plane;
    # look direction is from camera -> target = (-dx, -dy, -dz).
    az_deg = math.degrees(math.atan2(-dy, -dx))
    el_deg = math.degrees(math.atan2(-dz, max(horiz, 1e-6)))
    cam.type = mujoco.mjtCamera.mjCAMERA_FREE
    cam.lookat[:] = [tx, ty, tz]
    cam.distance = dist
    cam.azimuth = az_deg
    cam.elevation = el_deg


def _encode_frames_to_mp4(frames_iter, out_path: Path, *, crf: int = 23) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".tmp.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-vcodec",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{WIDTH}x{HEIGHT}",
        "-r",
        str(FPS),
        "-i",
        "-",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(tmp_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for rgb in frames_iter:
            proc.stdin.write(np.ascontiguousarray(rgb, dtype=np.uint8).tobytes())
        proc.stdin.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg failed with exit code {rc} for {out_path}")
        os.replace(tmp_path, out_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _camera_for_world(world: str, phase: float):
    """Return (eye, target) or ('orbit', lookat, dist, az_deg, el_deg) for phase in [0, 2*pi)."""
    if world == "apt":
        # Architectural sweep across the bright double-height Manhattan Great Room
        # (rect x=[-0.5, 5.5], y=[1.4, 7.5], sofa at (2.5, 3.2), gallery south, park north).
        # Sweeps smoothly across the north window bay, showing G1, beige sofa, marble table,
        # colorful gallery artwork, and dining room opening with zero wall clipping.
        eye = (
            2.4 + 2.15 * math.sin(phase),
            6.15 + 0.45 * math.cos(phase),
            1.78 + 0.14 * math.sin(phase * 2.0),
        )
        target = (
            2.35 - 0.25 * math.sin(phase),
            2.95,
            1.02,
        )
        return ("lookat", eye, target)

    if world == "house":
        # Sunny Beverly Hills estate courtyard, sunken pool, and three-storey glass facade sweep.
        az = 128.0 + 24.0 * math.sin(phase)
        el = -21.0 + 3.0 * math.cos(phase)
        dist = 55.0 + 4.0 * math.sin(phase)
        return ("orbit", (2.0, -6.0, 3.2), dist, az, el)

    if world == "city-sandbox":
        # Smooth 360-degree aerial orbit over the 6m x 6m urban sandbox & rooftop helipads.
        az = 45.0 + math.degrees(phase)
        el = -37.0 + 3.0 * math.sin(phase * 2.0)
        dist = 6.25
        return ("orbit", (0.0, 0.0, 0.25), dist, az, el)

    if world == "tabletop-workbench":
        # Studio arc sweeping cleanly over the SO-101 robotic arm and tabletop props.
        az = 138.0 + 36.0 * math.sin(phase)
        el = -28.0 + 4.0 * math.cos(phase)
        dist = 1.02
        return ("orbit", (0.24, 0.0, 0.72), dist, az, el)

    raise ValueError(f"Unknown MuJoCo world: {world}")


def _render_mujoco_world(
    world: str,
    xml_path: Path,
    out_path: Path,
    *,
    preview_dir: Path | None = None,
    crf: int = 23,
) -> None:
    os.environ.setdefault("MUJOCO_GL", "egl")
    import mujoco

    model = mujoco.MjModel.from_xml_path(str(xml_path))
    model.vis.global_.offwidth = max(int(model.vis.global_.offwidth), WIDTH)
    model.vis.global_.offheight = max(int(model.vis.global_.offheight), HEIGHT)
    data = mujoco.MjData(model)
    base_qpos = model.qpos0.copy()
    mujoco.mj_forward(model, data)

    # Subtle articulated showcase animation for tabletop-workbench SO-101 arm joints (closed-loop).
    arm_joints: list[tuple[int, float, float]] = []
    if world == "tabletop-workbench":
        for jname, amp, offset in (
            ("shoulder_pan", 0.35, 0.0),
            ("shoulder_lift", 0.14, 0.7),
            ("elbow_flex", 0.18, 1.3),
            ("wrist_flex", 0.16, 2.0),
            ("gripper", 0.28, 0.4),
        ):
            jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, jname)
            if jid >= 0:
                arm_joints.append((int(model.jnt_qposadr[jid]), amp, offset))

    renderer = mujoco.Renderer(model, height=HEIGHT, width=WIDTH)
    cam = mujoco.MjvCamera()
    opt = mujoco.MjvOption()
    # Keep all visual groups enabled for architectural authenticity.
    try:
        def render_frame(idx: int) -> np.ndarray:
            phase = (2.0 * math.pi * idx) / N_FRAMES
            if arm_joints:
                data.qpos[:] = base_qpos
                for adr, amp, offset in arm_joints:
                    data.qpos[adr] = base_qpos[adr] + amp * math.sin(phase + offset)
                mujoco.mj_forward(model, data)
            spec = _camera_for_world(world, phase)
            if spec[0] == "lookat":
                _set_camera_lookat(cam, spec[1], spec[2])
            else:
                _, lookat, dist, az, el = spec
                cam.type = mujoco.mjtCamera.mjCAMERA_FREE
                cam.lookat[:] = lookat
                cam.distance = dist
                cam.azimuth = az
                cam.elevation = el
            renderer.update_scene(data, camera=cam, scene_option=opt)
            return renderer.render()

        if preview_dir is not None:
            preview_dir.mkdir(parents=True, exist_ok=True)
            for idx in (0, N_FRAMES // 4, N_FRAMES // 2):
                rgb = render_frame(idx)
                Image.fromarray(rgb).save(preview_dir / f"{world}_f{idx:03d}.png")
            return

        _encode_frames_to_mp4((render_frame(i) for i in range(N_FRAMES)), out_path, crf=crf)
    finally:
        renderer.close()


def _render_real_world_ken_burns(src_image: Path, out_path: Path, *, crf: int = 22) -> None:
    base = Image.open(src_image).convert("RGB")
    bw, bh = base.size
    target_aspect = WIDTH / HEIGHT

    # Ensure source covers 16:9 cleanly.
    if bw / bh > target_aspect:
        crop_h = bh
        crop_w = int(round(bh * target_aspect))
    else:
        crop_w = bw
        crop_h = int(round(bw / target_aspect))

    def frame_gen():
        for i in range(N_FRAMES):
            phase = (2.0 * math.pi * i) / N_FRAMES
            # Seamless closed-loop sinusoidal breathe: zoom 1.00 -> 1.075 -> 1.00 with subtle pan.
            t = 0.5 - 0.5 * math.cos(phase)  # 0 -> 1 -> 0 smoothly
            zoom = 1.0 + 0.075 * t
            vw = crop_w / zoom
            vh = crop_h / zoom
            max_dx = max(0.0, (bw - vw) / 2.0)
            max_dy = max(0.0, (bh - vh) / 2.0)
            cx = bw / 2.0 + max_dx * 0.55 * math.sin(phase)
            cy = bh / 2.0 + max_dy * 0.25 * math.cos(phase)
            x0 = max(0.0, min(bw - vw, cx - vw / 2.0))
            y0 = max(0.0, min(bh - vh, cy - vh / 2.0))
            crop = base.crop((x0, y0, x0 + vw, y0 + vh)).resize(
                (WIDTH, HEIGHT), Image.Resampling.LANCZOS
            )
            yield np.asarray(crop, dtype=np.uint8)

    _encode_frames_to_mp4(frame_gen(), out_path, crf=crf)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render 10s looping hero videos for NERV worlds.")
    parser.add_argument("--preview-only", action="store_true", help="Render 3 keyframe PNGs per sim world into /tmp/nerv_hero_previews")
    parser.add_argument("--worlds", nargs="*", default=["apt", "house", "city-sandbox", "tabletop-workbench", "real-world"])
    parser.add_argument("--real-world-src", default=str(WORLDS_PUBLIC / "real-world" / "cover.webp"))
    args = parser.parse_args(argv)

    sim_xmls = {
        "apt": REPO_ROOT / "nerv-assets" / "build" / "apt-g1.xml",
        "house": REPO_ROOT / "nerv-assets" / "build" / "house-g1.xml",
        "city-sandbox": REPO_ROOT / "nerv-assets" / "build" / "city-sandbox-kite1.xml",
        "tabletop-workbench": REPO_ROOT / "nerv-assets" / "build" / "tabletop-workbench-so101.xml",
    }

    preview_dir = Path("/tmp/nerv_hero_previews") if args.preview_only else None
    for world in args.worlds:
        out_mp4 = WORLDS_PUBLIC / world / "hero.mp4"
        if world in sim_xmls:
            print(f"[render] {world} -> {'preview' if preview_dir else out_mp4}", flush=True)
            _render_mujoco_world(world, sim_xmls[world], out_mp4, preview_dir=preview_dir)
        elif world == "real-world":
            if preview_dir is None:
                print(f"[render] real-world -> {out_mp4}", flush=True)
                _render_real_world_ken_burns(Path(args.real_world_src), out_mp4)
        else:
            raise ValueError(f"Unknown world: {world}")
        if preview_dir is None and out_mp4.is_file():
            mb = out_mp4.stat().st_size / (1024 * 1024)
            print(f"   wrote {out_mp4} ({mb:.2f} MB)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
