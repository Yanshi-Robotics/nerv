#!/usr/bin/env python3
"""Build reproducible 3D showroom GLB/poster assets and world cover renders for NERV.

Usage (from repository root):
    PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/build_robot_showroom_assets.py --all
    PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/build_robot_showroom_assets.py --robots
    PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/build_robot_showroom_assets.py --worlds
    PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/build_robot_showroom_assets.py --robots --only g1
    PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/build_robot_showroom_assets.py --worlds --only apt

Robot GLBs and studio posters are generated from official CAD/MJCF meshes in
`nerv-assets/robots/` using headless Blender 5.2 with Draco compression.
Simulation world covers are rendered from compiled MuJoCo scenes in
`nerv-assets/build/` using headless MuJoCo EGL, and the `real-world` cover is
rendered in Blender Cycles.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ASSETS_ROOT = REPO_ROOT / "nerv-assets"
PUBLIC_ROBOTS = REPO_ROOT / "frontend" / "public" / "robots"
PUBLIC_WORLDS = REPO_ROOT / "frontend" / "public" / "worlds"

def _default_blender() -> Path:
    found = shutil.which("blender")
    if found:
        return Path(found)
    return Path.home() / ".local" / "bin" / "blender"


def _default_mujoco_python() -> Path:
    env_py = os.environ.get("NERV_MUJOCO_PYTHON")
    if env_py:
        return Path(env_py)
    nerv_home = Path(os.environ.get("NERV_HOME") or (Path.home() / ".nerv"))
    for pattern in (
        "envs/so101-sim/*/bin/python",
        "builds/*/validation/bin/python",
        "runtimes/so101-sim/*/bin/python",
    ):
        for candidate in sorted(nerv_home.glob(pattern), reverse=True):
            if candidate.is_file():
                return candidate
    return Path(sys.executable)


DEFAULT_BLENDER = _default_blender()
DEFAULT_MUJOCO_PYTHON = _default_mujoco_python()

# ---------------------------------------------------------------------------
# Robot showroom build definitions (100% genuine CAD/MJCF meshes)
# ---------------------------------------------------------------------------

ROBOT_CONFIGS: dict[str, dict] = {
    "lekiwi-base": {
        "mjcf": "robots/lekiwi/mujoco/lekiwi_base/model.xml",
        "mesh_dir": "robots/lekiwi/mujoco/lekiwi_base/meshes",
        "output_dir": "lekiwi-base",
        "decimate_ratio": 0.42,
        "decimate_min_faces": 1500,
        "camera_direction": [1.0, -1.05, 0.72],
        "camera_distance": 1.32,
        "target_height_ratio": 0.44,
        "radius_ratio": 0.56,
        "rest_pose_degrees": {},
        "lidar_turret_geom": "ld19_turret_visual",
        "idle_rig": [
            {"node": "base_left_wheel", "axis": "z", "mode": "spin", "speed": 1.4},
            {"node": "base_back_wheel", "axis": "z", "mode": "spin", "speed": 1.4},
            {"node": "base_right_wheel", "axis": "z", "mode": "spin", "speed": 1.4},
            {"node": "lidar_turret", "axis": "z", "mode": "spin", "speed": 3.2},
        ],
        "materials": {
            "pla_white": {"rgba": (0.88, 0.90, 0.92, 1.0), "roughness": 0.38, "metallic": 0.12},
            "pla_gray": {"rgba": (0.48, 0.53, 0.59, 1.0), "roughness": 0.36, "metallic": 0.48},
            "sts3215_dark": {"rgba": (0.14, 0.16, 0.19, 1.0), "roughness": 0.38, "metallic": 0.28},
            "rubber_dark": {"rgba": (0.17, 0.18, 0.21, 1.0), "roughness": 0.78, "metallic": 0.04},
            "battery_blue": {"rgba": (0.12, 0.38, 0.76, 1.0), "roughness": 0.32, "metallic": 0.18},
            "pcb_green": {"rgba": (0.09, 0.44, 0.24, 1.0), "roughness": 0.30, "metallic": 0.22},
            "lidar_dark": {"rgba": (0.18, 0.21, 0.26, 1.0), "roughness": 0.28, "metallic": 0.58},
            "estop_red": {"rgba": (0.82, 0.15, 0.17, 1.0), "roughness": 0.30, "metallic": 0.08},
        },
        "license_source": "robots/lekiwi/LICENSE",
        "notice": (
            "# LeKiwi Mobile Base Showroom Model\n\n"
            "Generated from `nerv-assets/robots/lekiwi/mujoco/lekiwi_base/model.xml` and official STL CAD meshes.\n\n"
            "- **Upstream license**: Apache-2.0 (see `LICENSE` and `nerv-assets/robots/lekiwi/UPSTREAM.json`).\n"
            "- **Modifications**: Visual STL meshes decimated for lightweight web delivery, PBR engineering materials applied, "
            "wheel and LD19 LiDAR turret pivot nodes preserved for showroom idle animation, and exported as a Z-up Draco GLB.\n"
            "- **Display only**: Represents the standard simulation/CAD model, not live device telemetry.\n"
        ),
    },
    "lekiwi-full": {
        "mjcf": "robots/lekiwi/mujoco/lekiwi_full/model.xml",
        "mesh_dir": "robots/lekiwi/mujoco/lekiwi_full/meshes",
        "output_dir": "lekiwi-full",
        "decimate_ratio": 0.24,
        "decimate_min_faces": 1200,
        "camera_direction": [1.05, -1.0, 0.62],
        "camera_distance": 1.34,
        "target_height_ratio": 0.44,
        "radius_ratio": 0.54,
        "rest_pose_degrees": {
            "arm_shoulder_pan": {"axis": "z", "deg": 0},
            "arm_shoulder_lift": {"axis": "z", "deg": -28},
            "arm_elbow_flex": {"axis": "z", "deg": 56},
            "arm_wrist_flex": {"axis": "z", "deg": -24},
            "arm_wrist_roll": {"axis": "z", "deg": 0},
            "arm_gripper": {"axis": "z", "deg": 28},
        },
        "lidar_turret_geom": "ld19_turret_visual",
        "idle_rig": [
            {"node": "base_left_wheel", "axis": "z", "mode": "spin", "speed": 1.2},
            {"node": "base_back_wheel", "axis": "z", "mode": "spin", "speed": 1.2},
            {"node": "base_right_wheel", "axis": "z", "mode": "spin", "speed": 1.2},
            {"node": "lidar_turret", "axis": "z", "mode": "spin", "speed": 3.0},
            {"node": "arm_shoulder_pan", "axis": "z", "mode": "wave", "ampDeg": 7.0, "speed": 0.55, "phase": 0.0},
            {"node": "arm_shoulder_lift", "axis": "z", "mode": "wave", "ampDeg": 3.5, "speed": 0.85, "phase": 0.4},
            {"node": "arm_elbow_flex", "axis": "z", "mode": "wave", "ampDeg": 4.5, "speed": 0.85, "phase": 1.2},
            {"node": "arm_gripper", "axis": "z", "mode": "wave", "ampDeg": 8.0, "speed": 1.25, "phase": 0.7},
        ],
        "materials": {
            "pla_white": {"rgba": (0.88, 0.90, 0.92, 1.0), "roughness": 0.38, "metallic": 0.12},
            "pla_gray": {"rgba": (0.48, 0.53, 0.59, 1.0), "roughness": 0.36, "metallic": 0.48},
            "sts3215_dark": {"rgba": (0.14, 0.16, 0.19, 1.0), "roughness": 0.38, "metallic": 0.28},
            "rubber_dark": {"rgba": (0.17, 0.18, 0.21, 1.0), "roughness": 0.78, "metallic": 0.04},
            "battery_blue": {"rgba": (0.12, 0.38, 0.76, 1.0), "roughness": 0.32, "metallic": 0.18},
            "pcb_green": {"rgba": (0.09, 0.44, 0.24, 1.0), "roughness": 0.30, "metallic": 0.22},
            "lidar_dark": {"rgba": (0.18, 0.21, 0.26, 1.0), "roughness": 0.28, "metallic": 0.58},
            "estop_red": {"rgba": (0.82, 0.15, 0.17, 1.0), "roughness": 0.30, "metallic": 0.08},
            "so101_yellow": {"rgba": (0.86, 0.67, 0.16, 1.0), "roughness": 0.40, "metallic": 0.12},
        },
        "license_source": "robots/lekiwi/LICENSE",
        "notice": (
            "# LeKiwi Mobile Manipulator Showroom Model\n\n"
            "Generated from `nerv-assets/robots/lekiwi/mujoco/lekiwi_full/model.xml` combining the LeKiwi 3-omni chassis "
            "and mounted SO-101 6-DoF manipulator STL meshes.\n\n"
            "- **Upstream license**: Apache-2.0 (see `LICENSE` and `nerv-assets/robots/lekiwi/UPSTREAM.json`).\n"
            "- **Modifications**: Visual STL meshes decimated for web delivery, PBR engineering materials applied, "
            "omni-wheel, LiDAR turret, and 6-DoF arm joint pivot nodes preserved, exported as a Z-up Draco GLB.\n"
            "- **Display only**: Represents the standard simulation/CAD model, not live device telemetry.\n"
        ),
    },
    "g1": {
        "mjcf": "robots/g1/g1.xml",
        "mesh_dir": "robots/g1/meshes",
        "output_dir": "g1",
        "decimate_ratio": 0.36,
        "decimate_min_faces": 1500,
        "camera_direction": [1.18, -0.78, 0.24],
        "camera_distance": 1.62,
        "target_height_ratio": 0.50,
        "radius_ratio": 0.52,
        "rest_pose_degrees": {
            "left_hip_pitch_joint": {"axis": "y", "deg": -6},
            "right_hip_pitch_joint": {"axis": "y", "deg": -6},
            "left_knee_joint": {"axis": "y", "deg": 12},
            "right_knee_joint": {"axis": "y", "deg": 12},
            "left_ankle_pitch_joint": {"axis": "y", "deg": -6},
            "right_ankle_pitch_joint": {"axis": "y", "deg": -6},
            "left_shoulder_pitch_joint": {"axis": "y", "deg": 8},
            "right_shoulder_pitch_joint": {"axis": "y", "deg": 8},
            "left_shoulder_roll_joint": {"axis": "x", "deg": 10},
            "right_shoulder_roll_joint": {"axis": "x", "deg": -10},
            "left_elbow_joint": {"axis": "y", "deg": 32},
            "right_elbow_joint": {"axis": "y", "deg": 32},
        },
        "idle_rig": [
            {"node": "waist_yaw_joint", "axis": "z", "mode": "wave", "ampDeg": 5.5, "speed": 0.55, "phase": 0.0},
            {"node": "waist_pitch_joint", "axis": "y", "mode": "wave", "ampDeg": 1.8, "speed": 1.05, "phase": 0.3},
            {"node": "left_shoulder_pitch_joint", "axis": "y", "mode": "wave", "ampDeg": 3.5, "speed": 0.9, "phase": 0.0},
            {"node": "right_shoulder_pitch_joint", "axis": "y", "mode": "wave", "ampDeg": 3.5, "speed": 0.9, "phase": 3.14},
            {"node": "left_elbow_joint", "axis": "y", "mode": "wave", "ampDeg": 4.0, "speed": 0.9, "phase": 0.6},
            {"node": "right_elbow_joint", "axis": "y", "mode": "wave", "ampDeg": 4.0, "speed": 0.9, "phase": 3.74},
        ],
        "materials": {
            "metal": {"rgba": (0.78, 0.81, 0.85, 1.0), "roughness": 0.28, "metallic": 0.62},
            "black": {"rgba": (0.16, 0.18, 0.22, 1.0), "roughness": 0.42, "metallic": 0.24},
        },
        "license_source": "robots/g1/G1_MODEL_LICENSE",
        "notice": (
            "# Unitree G1 29-DoF Showroom Model\n\n"
            "Generated from `nerv-assets/robots/g1/g1.xml` and official Unitree G1 29-DoF STL meshes "
            "(derived from `unitree_ros` / MuJoCo Menagerie `unitree_g1`, see `nerv-assets/robots/g1/G1_MODEL_UPSTREAM.md`).\n\n"
            "- **Upstream license**: BSD-3-Clause, Copyright (c) 2016-2023 HangZhou YuShu TECHNOLOGY CO.,LTD. (\"Unitree Robotics\"). See `LICENSE`.\n"
            "- **Modifications**: Visual STL meshes decimated for lightweight browser loading, brushed titanium and matte charcoal PBR materials applied, "
            "torso/waist/arm/leg joint pivot hierarchy preserved, exported as a Z-up Draco GLB.\n"
            "- **Display only**: Represents the standard simulation model, not live device telemetry.\n"
        ),
    },
    "go2": {
        "mjcf": "robots/go2/go2.xml",
        "mesh_dir": "robots/go2/meshes",
        "output_dir": "go2",
        "decimate_ratio": 0.15,
        "decimate_min_faces": 800,
        "camera_direction": [1.05, -1.0, 0.50],
        "camera_distance": 1.32,
        "target_height_ratio": 0.46,
        "radius_ratio": 0.56,
        "rest_pose_degrees": {
            "FL_thigh_joint": {"axis": "y", "deg": 42},
            "FR_thigh_joint": {"axis": "y", "deg": 42},
            "RL_thigh_joint": {"axis": "y", "deg": 42},
            "RR_thigh_joint": {"axis": "y", "deg": 42},
            "FL_calf_joint": {"axis": "y", "deg": -84},
            "FR_calf_joint": {"axis": "y", "deg": -84},
            "RL_calf_joint": {"axis": "y", "deg": -84},
            "RR_calf_joint": {"axis": "y", "deg": -84},
        },
        "idle_rig": [
            {"node": "FL_thigh_joint", "axis": "y", "mode": "wave", "ampDeg": 2.4, "speed": 1.15, "phase": 0.0},
            {"node": "FR_thigh_joint", "axis": "y", "mode": "wave", "ampDeg": 2.4, "speed": 1.15, "phase": 0.0},
            {"node": "RL_thigh_joint", "axis": "y", "mode": "wave", "ampDeg": 2.4, "speed": 1.15, "phase": 0.25},
            {"node": "RR_thigh_joint", "axis": "y", "mode": "wave", "ampDeg": 2.4, "speed": 1.15, "phase": 0.25},
            {"node": "FL_calf_joint", "axis": "y", "mode": "wave", "ampDeg": -4.6, "speed": 1.15, "phase": 0.0},
            {"node": "FR_calf_joint", "axis": "y", "mode": "wave", "ampDeg": -4.6, "speed": 1.15, "phase": 0.0},
            {"node": "RL_calf_joint", "axis": "y", "mode": "wave", "ampDeg": -4.6, "speed": 1.15, "phase": 0.25},
            {"node": "RR_calf_joint", "axis": "y", "mode": "wave", "ampDeg": -4.6, "speed": 1.15, "phase": 0.25},
        ],
        "materials": {
            "white": {"rgba": (0.86, 0.89, 0.92, 1.0), "roughness": 0.30, "metallic": 0.24},
            "metal": {"rgba": (0.74, 0.79, 0.84, 1.0), "roughness": 0.24, "metallic": 0.72},
            "gray": {"rgba": (0.45, 0.50, 0.57, 1.0), "roughness": 0.36, "metallic": 0.44},
            "black": {"rgba": (0.15, 0.17, 0.21, 1.0), "roughness": 0.46, "metallic": 0.18},
        },
        "license_source": "robots/go2/GO2_MODEL_LICENSE",
        "notice": (
            "# Unitree Go2 Quadruped Showroom Model\n\n"
            "Generated from `nerv-assets/robots/go2/go2.xml` and official Unitree Go2 OBJ meshes "
            "(derived from MuJoCo Menagerie `unitree_go2`).\n\n"
            "- **Upstream license**: BSD-3-Clause, Copyright (c) 2016-2022 HangZhou YuShu TECHNOLOGY CO.,LTD. (\"Unitree Robotics\"). See `LICENSE`.\n"
            "- **Modifications**: Visual OBJ meshes decimated for web delivery, brushed aluminum and slate PBR materials applied, "
            "hip/thigh/calf joint pivot hierarchy preserved in natural standing pose, exported as a Z-up Draco GLB.\n"
            "- **Display only**: Represents the standard simulation model, not live device telemetry.\n"
        ),
    },
    "kite1": {
        "mjcf": "robots/kite1/mujoco/kite1/model.xml",
        "mesh_dir": "robots/kite1/mujoco/kite1/meshes",
        "output_dir": "kite1",
        "decimate_ratio": 0.25,
        "decimate_min_faces": 1200,
        "camera_direction": [1.05, -0.95, 0.78],
        "camera_distance": 1.30,
        "target_height_ratio": 0.45,
        "radius_ratio": 0.54,
        "rest_pose_degrees": {},
        "idle_rig": [
            {"node": "rotor_0_joint", "axis": "z", "mode": "spin", "speed": 10.0},
            {"node": "rotor_1_joint", "axis": "z", "mode": "spin", "speed": 10.0},
            {"node": "rotor_2_joint", "axis": "z", "mode": "spin", "speed": -10.0},
            {"node": "rotor_3_joint", "axis": "z", "mode": "spin", "speed": -10.0},
        ],
        "materials": {
            "kite1_carbon": {"rgba": (0.17, 0.19, 0.22, 1.0), "roughness": 0.30, "metallic": 0.32},
            "kite1_graphite_pa12": {"rgba": (0.29, 0.32, 0.36, 1.0), "roughness": 0.56, "metallic": 0.06},
            "kite1_tpu_dark": {"rgba": (0.15, 0.16, 0.19, 1.0), "roughness": 0.76, "metallic": 0.02},
            "kite1_copper_accent": {"rgba": (0.88, 0.42, 0.15, 1.0), "roughness": 0.36, "metallic": 0.24},
            "kite1_nylon": {"rgba": (0.86, 0.85, 0.81, 1.0), "roughness": 0.48, "metallic": 0.02},
            "kite1_motor_gunmetal": {"rgba": (0.48, 0.52, 0.58, 1.0), "roughness": 0.26, "metallic": 0.78},
            "kite1_carrier_black": {"rgba": (0.11, 0.125, 0.15, 1.0), "roughness": 0.28, "metallic": 0.28},
            "kite1_pcb_emerald": {"rgba": (0.10, 0.42, 0.24, 1.0), "roughness": 0.32, "metallic": 0.16},
            "kite1_aluminum": {"rgba": (0.80, 0.83, 0.87, 1.0), "roughness": 0.22, "metallic": 0.88},
            "kite1_charcoal": {"rgba": (0.21, 0.23, 0.27, 1.0), "roughness": 0.40, "metallic": 0.18},
        },
        "license_source": None,
        "notice": (
            "# Kite-1 Indoor Micro-Drone Showroom Model\n\n"
            "Generated from `nerv-assets/robots/kite1/mujoco/kite1/model.xml` and first-party CadQuery 2.8.0 parametric STL meshes "
            "(2.0 mm CNC 3K carbon top plate, 18 mm rolled-lip Pusher ducts, custom 4-layer `Kite1-Carrier-RevA` PCB, "
            "`MicoAir743-AIO`, `Radxa Zero 3W`, `MTF-02`, and `IMX219`).\n\n"
            "- **Upstream license**: MIT (first-party design by Yanshi Robotics; see `nerv-assets/robots/kite1/UPSTREAM.json` and repository `LICENSE`).\n"
            "- **Modifications**: Visual STL meshes decimated for lightweight web delivery, engineering PBR materials applied, "
            "all four counter-rotating rotor hinge pivots preserved for showroom idle animation, and exported as a Z-up Draco GLB.\n"
            "- **Display only**: Represents the standard simulation/CAD model, not live flight telemetry.\n"
        ),
    },
}


# ---------------------------------------------------------------------------
# MuJoCo world cover definitions (960x600 16:10 beauty shots)
# ---------------------------------------------------------------------------

MUJOCO_WORLD_CONFIGS: dict[str, dict] = {
    "city-sandbox": {
        "xml": "build/city-sandbox-lekiwi.xml",
        "width": 960,
        "height": 600,
        "lookat": [0.20, -0.95, 0.22],
        "distance": 3.40,
        "azimuth": 152.0,
        "elevation": -29.0,
    },
    "apt": {
        "xml": "build/apt-g1.xml",
        "width": 960,
        "height": 600,
        "keyframe": "stand",
        "robot_xy_yaw": (3.2, 2.0, 2.35),
        "lookat": [2.7, 3.2, 1.25],
        "distance": 3.8,
        "azimuth": 58.0,
        "elevation": -11.0,
    },
    "house": {
        "xml": "build/house-g1.xml",
        "width": 960,
        "height": 600,
        "keyframe": "stand",
        "robot_xy_yaw": (1.5, 10.6, -0.55),
        "lookat": [0.8, 10.2, 1.18],
        "distance": 3.7,
        "azimuth": 146.0,
        "elevation": -12.0,
    },
    "tabletop-workbench": {
        "builder": "tabletop_workbench",
        "build_config": {"preset": "sort-snacks", "table_size": "compact"},
        "body": "arm-lerobot-so101",
        "width": 960,
        "height": 600,
        "initial_joints": {
            "shoulder_pan": -0.15,
            "shoulder_lift": -0.75,
            "elbow_flex": 1.02,
            "wrist_flex": 0.85,
            "wrist_roll": 0.0,
            "gripper": 0.50,
        },
        "lookat": [0.23, 0.0, 0.76],
        "distance": 0.70,
        "azimuth": -46.0,
        "elevation": -33.0,
        "variants": {
            "preset-pick-place.webp": {
                "build_config": {"preset": "pick-place", "table_size": "compact"},
                "width": 720,
                "height": 405,
                "lookat": [0.22, 0.0, 0.76],
                "distance": 0.66,
                "azimuth": -48.0,
                "elevation": -33.0,
            },
            "preset-sort-snacks.webp": {
                "build_config": {"preset": "sort-snacks", "table_size": "compact"},
                "width": 720,
                "height": 405,
                "lookat": [0.23, 0.0, 0.76],
                "distance": 0.70,
                "azimuth": -46.0,
                "elevation": -33.0,
            },
            "preset-hanoi-five.webp": {
                "build_config": {"preset": "hanoi-five", "table_size": "compact"},
                "width": 720,
                "height": 405,
                "initial_joints": {
                    "shoulder_pan": -0.25,
                    "shoulder_lift": -0.75,
                    "elbow_flex": 1.05,
                    "wrist_flex": 0.85,
                    "wrist_roll": 0.0,
                    "gripper": 0.45,
                },
                "lookat": [0.22, -0.02, 0.77],
                "distance": 0.68,
                "azimuth": -128.0,
                "elevation": -32.0,
            },
            "preset-empty.webp": {
                "build_config": {"preset": "empty", "table_size": "compact"},
                "width": 720,
                "height": 405,
                "initial_joints": {
                    "shoulder_pan": 0.0,
                    "shoulder_lift": -0.85,
                    "elbow_flex": 0.90,
                    "wrist_flex": 0.95,
                    "wrist_roll": 0.0,
                    "gripper": 0.40,
                },
                "lookat": [0.20, 0.0, 0.77],
                "distance": 0.74,
                "azimuth": -50.0,
                "elevation": -30.0,
            },
        },
    },
}


# ---------------------------------------------------------------------------
# Blender Worker Mode: MJCF -> GLB + Studio Poster + Real World Cover
# ---------------------------------------------------------------------------


def _parse_floats(raw: str | None, default: list[float]) -> list[float]:
    if not raw:
        return list(default)
    return [float(x) for x in raw.strip().split()]


def _clear_blender_scene():
    import bpy

    bpy.ops.wm.read_factory_settings(use_empty=True)


def _srgb_to_linear(c: float) -> float:
    c = max(0.0, min(1.0, float(c)))
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _create_pbr_material(name: str, rgba: tuple[float, float, float, float], roughness: float, metallic: float):
    import bpy

    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf is not None:
        # Blender Principled BSDF Base Color expects linear RGB; convert from sRGB palette values.
        lin = (_srgb_to_linear(rgba[0]), _srgb_to_linear(rgba[1]), _srgb_to_linear(rgba[2]), 1.0)
        bsdf.inputs["Base Color"].default_value = lin
        bsdf.inputs["Roughness"].default_value = float(roughness)
        bsdf.inputs["Metallic"].default_value = float(metallic)
        if "Specular IOR Level" in bsdf.inputs:
            bsdf.inputs["Specular IOR Level"].default_value = 0.55
    return mat


def _apply_smooth_normals(obj) -> None:
    import bpy

    mesh = obj.data
    if not isinstance(mesh, bpy.types.Mesh) or len(mesh.polygons) == 0:
        return
    # Smooth-shade polygons and add an Edge Split modifier for crisp mechanical chamfers.
    mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))
    mesh.update()
    mod = obj.modifiers.new(name="EdgeSplit", type="EDGE_SPLIT")
    mod.split_angle = math.radians(38.0)
    mod.use_edge_angle = True
    bpy.context.view_layer.objects.active = obj
    bpy.ops.object.modifier_apply(modifier=mod.name)


def _decimate_mesh_object(obj, ratio: float, min_faces: int) -> None:
    import bpy

    mesh = obj.data
    if not isinstance(mesh, bpy.types.Mesh):
        return
    n_polys = len(mesh.polygons)
    if ratio >= 0.99 or n_polys <= min_faces:
        return
    effective_ratio = max(ratio, min_faces / float(max(n_polys, 1)))
    if effective_ratio >= 0.98:
        return
    mod = obj.modifiers.new(name="Decimate", type="DECIMATE")
    mod.decimate_type = "COLLAPSE"
    mod.ratio = effective_ratio
    mod.use_collapse_triangulate = True
    bpy.context.view_layer.objects.active = obj
    bpy.ops.object.modifier_apply(modifier=mod.name)


def _import_mesh_data(mesh_path: Path, scale: list[float], decimate_ratio: float, min_faces: int):
    import bpy

    before = set(bpy.data.objects)
    suffix = mesh_path.suffix.lower()
    if suffix == ".stl":
        bpy.ops.wm.stl_import(
            filepath=str(mesh_path),
            forward_axis="Y",
            up_axis="Z",
            use_mesh_validate=True,
        )
    elif suffix == ".obj":
        bpy.ops.wm.obj_import(
            filepath=str(mesh_path),
            forward_axis="Y",
            up_axis="Z",
            use_split_objects=False,
            use_split_groups=False,
            validate_meshes=True,
        )
    else:
        raise ValueError(f"Unsupported mesh format: {mesh_path}")

    created = [o for o in bpy.data.objects if o not in before and o.type == "MESH"]
    if not created:
        raise RuntimeError(f"No mesh imported from {mesh_path}")

    # Join if multiple objects were imported for one mesh file
    if len(created) > 1:
        bpy.ops.object.select_all(action="DESELECT")
        for o in created:
            o.select_set(True)
        bpy.context.view_layer.objects.active = created[0]
        bpy.ops.object.join()
        obj = bpy.context.view_layer.objects.active
    else:
        obj = created[0]

    # Bake mesh scale directly into vertices so node transforms remain uniform
    if any(abs(s - 1.0) > 1e-6 for s in scale):
        obj.scale = (scale[0], scale[1], scale[2])
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)

    _decimate_mesh_object(obj, decimate_ratio, min_faces)
    _apply_smooth_normals(obj)
    mesh_data = obj.data.copy()
    bpy.data.objects.remove(obj, do_unlink=True)
    return mesh_data


def _create_primitive_geom_mesh(geom_type: str, size: list[float], name: str):
    import bmesh
    import bpy

    mesh = bpy.data.meshes.new(name)
    bm = bmesh.new()
    if geom_type == "box":
        sx, sy, sz = size[0] * 2.0, size[1] * 2.0, size[2] * 2.0
        bmesh.ops.create_cube(bm, size=1.0)
        bmesh.ops.scale(bm, vec=(sx, sy, sz), verts=bm.verts)
        bmesh.ops.bevel(
            bm,
            geom=list(bm.edges),
            offset=min(sx, sy, sz) * 0.08,
            segments=2,
            affect="EDGES",
            clamp_overlap=True,
        )
    elif geom_type == "cylinder":
        radius = size[0]
        half_len = size[1] if len(size) > 1 else radius
        bmesh.ops.create_cone(
            bm,
            cap_ends=True,
            cap_tris=False,
            segments=32,
            radius1=radius,
            radius2=radius,
            depth=half_len * 2.0,
        )
    elif geom_type == "sphere":
        bmesh.ops.create_uvsphere(bm, u_segments=24, v_segments=16, radius=size[0])
    else:
        bm.free()
        return None
    bm.to_mesh(mesh)
    bm.free()
    mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))
    mesh.update()
    return mesh


def _parse_defaults(root_el: ET.Element) -> dict[str, dict[str, dict[str, str]]]:
    """Flatten MJCF <default> class inheritance for geom/joint attributes."""
    classes: dict[str, dict[str, dict[str, str]]] = {}

    def walk(el: ET.Element, inherited: dict[str, dict[str, str]]) -> None:
        current = {tag: dict(attrs) for tag, attrs in inherited.items()}
        for child in el:
            if child.tag in ("geom", "joint", "site"):
                current.setdefault(child.tag, {}).update(child.attrib)
        cname = el.attrib.get("class")
        if cname:
            classes[cname] = current
        for child in el:
            if child.tag == "default":
                walk(child, current)

    for top_def in root_el.findall("default"):
        walk(top_def, {})
    return classes


def _set_obj_transform(obj, pos: list[float], quat: list[float]) -> None:
    obj.location = (pos[0], pos[1], pos[2])
    obj.rotation_mode = "QUATERNION"
    # MJCF quat is (w, x, y, z), matching Blender Quaternion (w, x, y, z)
    obj.rotation_quaternion = (quat[0], quat[1], quat[2], quat[3])


def _apply_rest_pose_blender(rest_pose_degrees: dict) -> None:
    import bpy
    from mathutils import Euler

    for joint_name, spec in rest_pose_degrees.items():
        obj = bpy.data.objects.get(joint_name)
        if obj is None:
            continue
        if isinstance(spec, (int, float)):
            axis = "z"
            deg = float(spec)
        else:
            axis = str(spec.get("axis", "z")).lower()
            deg = float(spec.get("deg", 0.0))
        rad = math.radians(deg)
        obj.rotation_mode = "XYZ"
        euler = Euler((0.0, 0.0, 0.0), "XYZ")
        if axis == "x":
            euler.x = rad
        elif axis == "y":
            euler.y = rad
        else:
            euler.z = rad
        obj.rotation_euler = euler


def _world_bbox_meshes():
    import bpy
    from mathutils import Vector

    min_v = Vector((1e9, 1e9, 1e9))
    max_v = Vector((-1e9, -1e9, -1e9))
    found = False
    bpy.context.view_layer.update()
    for obj in bpy.data.objects:
        if obj.type != "MESH" or obj.hide_render:
            continue
        found = True
        for corner in obj.bound_box:
            wc = obj.matrix_world @ Vector(corner)
            min_v.x = min(min_v.x, wc.x)
            min_v.y = min(min_v.y, wc.y)
            min_v.z = min(min_v.z, wc.z)
            max_v.x = max(max_v.x, wc.x)
            max_v.y = max(max_v.y, wc.y)
            max_v.z = max(max_v.z, wc.z)
    if not found:
        raise RuntimeError("Scene has no visible meshes")
    return min_v, max_v


def _render_robot_poster_blender(
    out_webp: Path,
    camera_direction: list[float],
    target_height_ratio: float,
    camera_distance_mult: float,
) -> None:
    import bpy
    from mathutils import Vector

    min_v, max_v = _world_bbox_meshes()
    size = max_v - min_v
    center_xy = Vector(((min_v.x + max_v.x) * 0.5, (min_v.y + max_v.y) * 0.5, min_v.z))
    diag = max(size.length, 0.05)
    target = Vector((center_xy.x, center_xy.y, min_v.z + size.z * 0.50))

    cam_dir = Vector(camera_direction).normalized()
    # Compute camera distance by projecting all 8 bbox corners onto camera right/up axes
    # so no tall (G1) or wide (LeKiwi/Go2) robot is ever clipped at any frame edge.
    up_world = Vector((0.0, 0.0, 1.0))
    right = up_world.cross(cam_dir)
    if right.length < 1e-4:
        right = Vector((1.0, 0.0, 0.0))
    else:
        right.normalize()
    cam_up = cam_dir.cross(right).normalized()

    corners = [
        Vector((x, y, z))
        for x in (min_v.x, max_v.x)
        for y in (min_v.y, max_v.y)
        for z in (min_v.z, max_v.z)
    ]
    half_w = max(abs((c - target).dot(right)) for c in corners)
    half_h = max(abs((c - target).dot(cam_up)) for c in corners)
    half_d = max(abs((c - target).dot(cam_dir)) for c in corners)

    lens_mm = 50.0
    sensor_w = 36.0
    aspect = 960.0 / 720.0
    fov_x = 2.0 * math.atan(sensor_w / (2.0 * lens_mm))
    fov_y = 2.0 * math.atan(math.tan(fov_x * 0.5) / aspect)
    fill_margin = 1.24  # ~19% breathing margin around full silhouette
    dist_h = (half_h * fill_margin) / math.tan(fov_y * 0.5)
    dist_w = (half_w * fill_margin) / math.tan(fov_x * 0.5)
    dist = max(dist_h, dist_w) + half_d * 0.65
    cam_pos = target + cam_dir * dist

    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 48
    scene.cycles.use_denoising = True
    scene.render.film_transparent = True
    scene.render.resolution_x = 960
    scene.render.resolution_y = 720
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA"
    scene.view_settings.view_transform = "AgX"
    scene.view_settings.look = "AgX - Medium High Contrast"
    scene.view_settings.exposure = -0.10

    # Subtle neutral studio world ambient (prevents washed-out blacks)
    world = bpy.data.worlds.new("ShowroomWorld")
    scene.world = world
    world.use_nodes = True
    bg = world.node_tree.nodes.get("Background")
    if bg is not None:
        bg.inputs["Color"].default_value = (0.32, 0.37, 0.44, 1.0)
        bg.inputs["Strength"].default_value = 0.35

    # Camera
    cam_data = bpy.data.cameras.new("PosterCam")
    cam_data.lens = lens_mm
    cam_data.sensor_width = sensor_w
    cam_data.clip_start = 0.01
    cam_data.clip_end = 100.0
    cam_obj = bpy.data.objects.new("PosterCam", cam_data)
    scene.collection.objects.link(cam_obj)
    cam_obj.location = cam_pos
    direction = (target - cam_pos).normalized()
    cam_obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()
    scene.camera = cam_obj

    # Balanced 3-point studio area lights scaled to robot diagonal
    def add_area(name: str, offset: Vector, energy: float, color: tuple[float, float, float], light_size: float):
        ldata = bpy.data.lights.new(name, type="AREA")
        ldata.energy = energy * (diag ** 2)
        ldata.color = color
        ldata.size = diag * light_size
        lobj = bpy.data.objects.new(name, ldata)
        scene.collection.objects.link(lobj)
        lobj.location = target + offset * diag
        lobj.rotation_euler = (target - lobj.location).normalized().to_track_quat("-Z", "Y").to_euler()

    add_area("KeyLight", Vector((1.6, -1.7, 2.1)), 62.0, (1.0, 0.96, 0.90), 1.2)
    add_area("FillLight", Vector((-1.9, -1.0, 1.1)), 22.0, (0.76, 0.88, 1.0), 1.9)
    add_area("RimLight", Vector((-1.5, 1.9, 1.7)), 54.0, (0.82, 0.93, 1.0), 1.1)

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_png = Path(tmp.name)
    try:
        scene.render.filepath = str(tmp_png)
        bpy.ops.render.render(write_still=True)
        # Convert to crisp lossless/high-quality RGBA WebP using Blender or Pillow
        img = bpy.data.images.load(str(tmp_png))
        scene.render.image_settings.file_format = "WEBP"
        scene.render.image_settings.quality = 90
        scene.render.image_settings.color_mode = "RGBA"
        img.save_render(str(out_webp), scene=scene)
        bpy.data.images.remove(img)
    finally:
        tmp_png.unlink(missing_ok=True)


def _blender_build_robot(robot_key: str) -> None:
    import bpy
    from mathutils import Vector

    cfg = ROBOT_CONFIGS[robot_key]
    mjcf_path = ASSETS_ROOT / cfg["mjcf"]
    mesh_dir = ASSETS_ROOT / cfg["mesh_dir"]
    out_dir = PUBLIC_ROBOTS / cfg["output_dir"]
    out_dir.mkdir(parents=True, exist_ok=True)

    _clear_blender_scene()
    scene = bpy.context.scene

    tree = ET.parse(mjcf_path)
    xml_root = tree.getroot()
    defaults = _parse_defaults(xml_root)

    # Parse <asset> materials and meshes
    asset_materials: dict[str, dict] = {}
    asset_meshes: dict[str, tuple[Path, list[float]]] = {}
    asset_el = xml_root.find("asset")
    if asset_el is not None:
        for mat_el in asset_el.findall("material"):
            mname = mat_el.attrib["name"]
            rgba = _parse_floats(mat_el.attrib.get("rgba"), [0.7, 0.72, 0.75, 1.0])
            asset_materials[mname] = {
                "rgba": tuple(rgba),
                "roughness": float(mat_el.attrib.get("roughness", 0.45)),
                "metallic": float(mat_el.attrib.get("metallic", 0.2)),
            }
        for mesh_el in asset_el.findall("mesh"):
            fname = mesh_el.attrib["file"]
            mname = mesh_el.attrib.get("name") or Path(fname).stem
            scale = _parse_floats(mesh_el.attrib.get("scale"), [1.0, 1.0, 1.0])
            asset_meshes[mname] = (mesh_dir / fname, scale)

    # Create Blender PBR materials (applying showroom overrides where provided)
    bl_materials: dict[str, object] = {}
    all_mat_names = set(asset_materials.keys()) | set(cfg["materials"].keys())
    for mname in all_mat_names:
        spec = cfg["materials"].get(mname) or asset_materials[mname]
        bl_materials[mname] = _create_pbr_material(
            mname, spec["rgba"], spec["roughness"], spec["metallic"]
        )
    default_mat = bl_materials.get("metal") or _create_pbr_material(
        "showroom_default", (0.76, 0.79, 0.82, 1.0), 0.35, 0.35
    )

    # Cache imported mesh data blocks so repeated parts (wheels, servos) reuse geometry!
    mesh_cache: dict[str, object] = {}

    def get_mesh_block(mesh_key: str):
        if mesh_key in mesh_cache:
            return mesh_cache[mesh_key]
        mesh_path, scale = asset_meshes[mesh_key]
        block = _import_mesh_data(
            mesh_path, scale, cfg["decimate_ratio"], cfg["decimate_min_faces"]
        )
        mesh_cache[mesh_key] = block
        return block

    # Root empty for clean hierarchy
    root_empty = bpy.data.objects.new(f"{robot_key}_root", None)
    scene.collection.objects.link(root_empty)

    lidar_turret_geom = cfg.get("lidar_turret_geom")
    geom_counter = [0]

    def walk_body(body_el: ET.Element, parent_obj, active_childclass: str | None) -> None:
        bname = body_el.attrib.get("name", f"body_{geom_counter[0]}")
        childclass = body_el.attrib.get("childclass") or active_childclass
        pos = _parse_floats(body_el.attrib.get("pos"), [0.0, 0.0, 0.0])
        quat = _parse_floats(body_el.attrib.get("quat"), [1.0, 0.0, 0.0, 0.0])

        origin_empty = bpy.data.objects.new(f"{bname}__origin", None)
        scene.collection.objects.link(origin_empty)
        origin_empty.parent = parent_obj
        _set_obj_transform(origin_empty, pos, quat)

        # Find hinge/revolute joint (skip freejoint)
        hinge_joint = None
        for j_el in body_el.findall("joint"):
            if j_el.attrib.get("type") == "free":
                continue
            hinge_joint = j_el
            break

        if hinge_joint is not None and hinge_joint.attrib.get("name"):
            pivot_empty = bpy.data.objects.new(hinge_joint.attrib["name"], None)
            scene.collection.objects.link(pivot_empty)
            pivot_empty.parent = origin_empty
            attach_target = pivot_empty
        else:
            attach_target = origin_empty

        # Process visual geoms on this body
        for g_el in body_el.findall("geom"):
            gclass = g_el.attrib.get("class") or childclass
            merged = dict(defaults.get(gclass, {}).get("geom", {})) if gclass else {}
            merged.update(g_el.attrib)
            # Only include visual geoms (group 2 or explicit class="visual")
            is_visual = (merged.get("group") == "2") or (g_el.attrib.get("class") == "visual")
            if not is_visual:
                continue

            geom_counter[0] += 1
            gname = merged.get("name") or f"{bname}_geom_{geom_counter[0]}"
            gpos = _parse_floats(merged.get("pos"), [0.0, 0.0, 0.0])
            gquat = _parse_floats(merged.get("quat"), [1.0, 0.0, 0.0, 0.0])
            mat_name = merged.get("material", "")
            mat = bl_materials.get(mat_name, default_mat)

            mesh_ref = merged.get("mesh")
            gtype = merged.get("type") or ("mesh" if mesh_ref else "sphere")
            if mesh_ref and mesh_ref in asset_meshes:
                mesh_block = get_mesh_block(mesh_ref)
            else:
                size = _parse_floats(merged.get("size"), [0.01, 0.01, 0.01])
                mesh_block = _create_primitive_geom_mesh(gtype, size, f"{gname}_mesh")
                if mesh_block is None:
                    continue

            gobj = bpy.data.objects.new(gname, mesh_block)
            if len(gobj.data.materials) == 0:
                gobj.data.materials.append(mat)
            else:
                gobj.data = gobj.data.copy()
                gobj.data.materials.clear()
                gobj.data.materials.append(mat)
            scene.collection.objects.link(gobj)

            # Special pivot for LD19 LiDAR turret so it spins visibly in the showroom
            if lidar_turret_geom and gname == lidar_turret_geom:
                turret_origin = bpy.data.objects.new("lidar_turret__origin", None)
                scene.collection.objects.link(turret_origin)
                turret_origin.parent = attach_target
                _set_obj_transform(turret_origin, gpos, gquat)
                turret_pivot = bpy.data.objects.new("lidar_turret", None)
                scene.collection.objects.link(turret_pivot)
                turret_pivot.parent = turret_origin
                gobj.parent = turret_pivot
                _set_obj_transform(gobj, [0.0, 0.0, 0.0], [1.0, 0.0, 0.0, 0.0])
                # Add a fine optical scan window accent ring on top of the LD19 turret so rotation reads clearly
                accent_mesh = _create_primitive_geom_mesh("box", [0.008, 0.0025, 0.002], "lidar_emitter_mesh")
                if accent_mesh is not None:
                    accent_obj = bpy.data.objects.new("lidar_emitter_window", accent_mesh)
                    accent_mat = _create_pbr_material("lidar_accent", (0.28, 0.72, 0.88, 1.0), 0.18, 0.75)
                    accent_obj.data.materials.append(accent_mat)
                    scene.collection.objects.link(accent_obj)
                    accent_obj.parent = turret_pivot
                    accent_obj.location = (0.011, 0.0, 0.009)
            else:
                gobj.parent = attach_target
                _set_obj_transform(gobj, gpos, gquat)

        for child_body in body_el.findall("body"):
            walk_body(child_body, attach_target, childclass)

    worldbody = xml_root.find("worldbody")
    if worldbody is None:
        raise RuntimeError(f"No <worldbody> in {mjcf_path}")
    for top_body in worldbody.findall("body"):
        walk_body(top_body, root_empty, None)

    # Export Z-up Draco-compressed GLB at zero joint pose (view.json applies restPoseDegrees & idleRig cleanly)
    glb_path = out_dir / "model.glb"
    bpy.ops.export_scene.gltf(
        filepath=str(glb_path),
        export_format="GLB",
        export_yup=False,
        export_apply=False,
        export_normals=True,
        export_materials="EXPORT",
        export_draco_mesh_compression_enable=True,
        export_draco_mesh_compression_level=6,
        export_draco_position_quantization=14,
        export_draco_normal_quantization=10,
        export_draco_texcoord_quantization=10,
    )
    glb_size = glb_path.stat().st_size

    # Apply showcase rest pose in Blender and render transparent 960x720 studio poster.webp
    _apply_rest_pose_blender(cfg["rest_pose_degrees"])
    poster_path = out_dir / "poster.webp"
    _render_robot_poster_blender(
        poster_path,
        cfg["camera_direction"],
        cfg["target_height_ratio"],
        cfg["camera_distance"],
    )

    # Write view.json compatible with RobotShowroomStage.tsx
    view_json = {
        "up": [0, 0, 1],
        "restPoseDegrees": cfg["rest_pose_degrees"],
        "cameraDirection": cfg["camera_direction"],
        "hideNodes": [],
        "idleRig": cfg["idle_rig"],
        "source": f"Generated by scripts/build_robot_showroom_assets.py from nerv-assets/{cfg['mjcf']}.",
        "stage": {
            "description": "Display-only normalized scene. Z=0 is the platform top; distances scale with the robot bounding diagonal.",
            "fillIntensity": 1.25,
            "keyIntensity": 26,
            "keyPosition": [1.2, -1.6, 2.5],
            "keyAngle": 0.58,
            "keyPenumbra": 0.78,
            "shadowResolution": 1024,
            "shadowNormalBias": 0.002,
            "rimIntensity": 1.45,
            "rimPosition": [-2.0, 1.2, 2.0],
            "radiusRatio": cfg["radius_ratio"],
            "height": 0.036,
            "segments": 96,
            "roughness": 0.55,
            "metalness": 0.30,
            "lightColor": "#9baeb4",
            "darkColor": "#2d3d45",
            "targetHeightRatio": cfg["target_height_ratio"],
            "cameraDistance": cfg["camera_distance"],
            "minDistance": 0.75,
            "maxDistance": 3.2,
        },
    }
    (out_dir / "view.json").write_text(json.dumps(view_json, indent=2) + "\n", encoding="utf-8")

    # Copy LICENSE and write NOTICE.md
    if cfg.get("license_source"):
        src_lic = ASSETS_ROOT / cfg["license_source"]
        if src_lic.is_file():
            shutil.copy2(src_lic, out_dir / "LICENSE")
    (out_dir / "NOTICE.md").write_text(cfg["notice"], encoding="utf-8")

    print(
        f"[OK] {robot_key}: model.glb={glb_size / 1024:.1f} KB, "
        f"poster.webp={poster_path.stat().st_size / 1024:.1f} KB"
    )


def _blender_render_real_world_cover() -> None:
    """Render an authentic architectural physical robotics workbench & lab cover in Cycles."""
    import bmesh
    import bpy
    from mathutils import Vector

    _clear_blender_scene()
    scene = bpy.context.scene
    out_dir = PUBLIC_WORLDS / "real-world"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_webp = out_dir / "cover.webp"

    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 64
    scene.cycles.use_denoising = True
    scene.render.resolution_x = 960
    scene.render.resolution_y = 600
    scene.render.resolution_percentage = 100
    scene.view_settings.view_transform = "AgX"
    scene.view_settings.look = "AgX - Medium High Contrast"
    scene.view_settings.exposure = 0.2

    # Dark moody architectural studio world
    world = bpy.data.worlds.new("LabWorld")
    scene.world = world
    world.use_nodes = True
    bg = world.node_tree.nodes.get("Background")
    if bg is not None:
        bg.inputs["Color"].default_value = (0.018, 0.022, 0.028, 1.0)
        bg.inputs["Strength"].default_value = 0.45

    def make_beveled_slab(name: str, sx: float, sy: float, sz: float, loc: tuple[float, float, float], bevel_w: float):
        mesh = bpy.data.meshes.new(name)
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=1.0)
        bmesh.ops.scale(bm, vec=(sx, sy, sz), verts=bm.verts)
        bmesh.ops.bevel(bm, geom=list(bm.edges), offset=bevel_w, segments=3, affect="EDGES", clamp_overlap=True)
        bm.to_mesh(mesh)
        bm.free()
        mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))
        obj = bpy.data.objects.new(name, mesh)
        obj.location = loc
        scene.collection.objects.link(obj)
        return obj

    # 1. Optical breadboard / dark brushed anodized ESD workbench with procedural machined grid + brushed grain
    bench_mat = bpy.data.materials.new("AnodizedBench")
    bench_mat.use_nodes = True
    nt = bench_mat.node_tree
    bsdf = nt.nodes["Principled BSDF"]
    tex_coord = nt.nodes.new("ShaderNodeTexCoord")
    mapping = nt.nodes.new("ShaderNodeMapping")
    mapping.inputs["Scale"].default_value = (14.0, 14.0, 14.0)
    nt.links.new(tex_coord.outputs["Object"], mapping.inputs["Vector"])

    # Precision metric calibration grid lines using Brick texture
    brick = nt.nodes.new("ShaderNodeTexBrick")
    brick.offset = 0.0
    brick.inputs["Color1"].default_value = (0.045, 0.052, 0.062, 1.0)
    brick.inputs["Color2"].default_value = (0.042, 0.048, 0.058, 1.0)
    brick.inputs["Mortar"].default_value = (0.28, 0.21, 0.12, 1.0)  # Subtle amber-etched calibration lines
    brick.inputs["Scale"].default_value = 1.0
    brick.inputs["Mortar Size"].default_value = 0.016
    brick.inputs["Mortar Smooth"].default_value = 0.35
    brick.inputs["Brick Width"].default_value = 1.0
    brick.inputs["Row Height"].default_value = 1.0
    nt.links.new(mapping.outputs["Vector"], brick.inputs["Vector"])

    # Fine micro-brushed roughness variation
    noise = nt.nodes.new("ShaderNodeTexNoise")
    noise.inputs["Scale"].default_value = 120.0
    noise.inputs["Detail"].default_value = 8.0
    noise.inputs["Roughness"].default_value = 0.6
    nt.links.new(tex_coord.outputs["Object"], noise.inputs["Vector"])

    rough_map = nt.nodes.new("ShaderNodeMapRange")
    rough_map.inputs["From Min"].default_value = 0.3
    rough_map.inputs["From Max"].default_value = 0.7
    rough_map.inputs["To Min"].default_value = 0.24
    rough_map.inputs["To Max"].default_value = 0.42
    nt.links.new(noise.outputs["Fac"], rough_map.inputs["Value"])

    bump = nt.nodes.new("ShaderNodeBump")
    bump.inputs["Strength"].default_value = 0.08
    bump.inputs["Distance"].default_value = 0.002
    nt.links.new(brick.outputs["Fac"], bump.inputs["Height"])

    nt.links.new(brick.outputs["Color"], bsdf.inputs["Base Color"])
    nt.links.new(rough_map.outputs["Result"], bsdf.inputs["Roughness"])
    bsdf.inputs["Metallic"].default_value = 0.58
    nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])

    bench = make_beveled_slab("Workbench", 4.6, 2.8, 0.08, (0.0, 0.0, -0.04), 0.008)
    bench.data.materials.append(bench_mat)

    # 2. Machined optical breadboard M6 threaded hole grid + brushed aluminum extrusion gantry backdrop
    alu_mat = _create_pbr_material("BrushedAluminum", (0.76, 0.79, 0.83, 1.0), 0.24, 0.88)
    dark_steel = _create_pbr_material("DarkAnodizedSteel", (0.24, 0.27, 0.32, 1.0), 0.32, 0.78)
    amber_led = bpy.data.materials.new("AmberAccentLED")
    amber_led.use_nodes = True
    a_bsdf = amber_led.node_tree.nodes["Principled BSDF"]
    a_bsdf.inputs["Base Color"].default_value = (1.0, 0.62, 0.18, 1.0)
    a_bsdf.inputs["Emission Color"].default_value = (1.0, 0.58, 0.14, 1.0)
    a_bsdf.inputs["Emission Strength"].default_value = 8.5

    # Optical rail along back of bench
    back_rail = make_beveled_slab("OpticalRail", 3.6, 0.075, 0.065, (0.0, 0.72, 0.0325), 0.005)
    back_rail.data.materials.append(alu_mat)
    # Recessed dark aluminum groove & subtle warm amber calibration bar
    rail_groove = make_beveled_slab("RailGroove", 3.55, 0.016, 0.018, (0.0, 0.684, 0.0325), 0.002)
    rail_groove.data.materials.append(dark_steel)
    led_strip = make_beveled_slab("CalibrationLED", 1.85, 0.008, 0.006, (0.0, 0.68, 0.0325), 0.001)
    led_strip.data.materials.append(amber_led)

    # Vertical 4040 T-slot sensor uprights framing the background cleanly in bokeh
    for sx in (-0.95, 0.95):
        post = make_beveled_slab(f"GantryPost_{sx}", 0.06, 0.06, 1.45, (sx, 0.72, 0.725), 0.005)
        post.data.materials.append(dark_steel)
        bracket = make_beveled_slab(f"Bracket_{sx}", 0.11, 0.11, 0.024, (sx, 0.72, 0.012), 0.004)
        bracket.data.materials.append(alu_mat)
    crossbar = make_beveled_slab("GantryCrossbar", 2.15, 0.055, 0.055, (0.0, 0.72, 1.15), 0.005)
    crossbar.data.materials.append(alu_mat)

    # Precision machined calibration plate (subtle checkerboard / fiducial reference) resting flat on bench
    plate = make_beveled_slab("CalibrationPlate", 0.34, 0.24, 0.008, (-0.32, 0.14, 0.004), 0.002)
    plate_mat = bpy.data.materials.new("CalibPlateMat")
    plate_mat.use_nodes = True
    pnt = plate_mat.node_tree
    pbsdf = pnt.nodes["Principled BSDF"]
    ptc = pnt.nodes.new("ShaderNodeTexCoord")
    checker = pnt.nodes.new("ShaderNodeTexChecker")
    checker.inputs["Scale"].default_value = 9.0
    checker.inputs["Color1"].default_value = (0.08, 0.09, 0.11, 1.0)
    checker.inputs["Color2"].default_value = (0.76, 0.78, 0.80, 1.0)
    pnt.links.new(ptc.outputs["Generated"], checker.inputs["Vector"])
    pnt.links.new(checker.outputs["Color"], pbsdf.inputs["Base Color"])
    pbsdf.inputs["Roughness"].default_value = 0.34
    pbsdf.inputs["Metallic"].default_value = 0.15
    plate.data.materials.append(plate_mat)
    plate.rotation_euler = (0.0, 0.0, math.radians(-14.0))

    # Place real LeKiwi STL servo + omni-wheel hub hardware assembly resting on the physical calibration workbench
    lekiwi_mesh_dir = ASSETS_ROOT / "robots" / "lekiwi" / "mujoco" / "lekiwi_base" / "meshes"
    wheel_stl = lekiwi_mesh_dir / "omni_wheel_4in.stl"
    servo_stl = lekiwi_mesh_dir / "sts3215_servo.stl"
    if wheel_stl.is_file():
        wblock = _import_mesh_data(wheel_stl, [0.001, 0.001, 0.001], 0.45, 1200)
        wobj = bpy.data.objects.new("BenchOmniWheel", wblock)
        wobj.data.materials.append(dark_steel)
        scene.collection.objects.link(wobj)
        wobj.location = (0.32, 0.14, 0.051)
        wobj.rotation_euler = (math.radians(90.0), 0.0, math.radians(-26.0))
    if servo_stl.is_file():
        sblock = _import_mesh_data(servo_stl, [0.001, 0.001, 0.001], 0.5, 1000)
        sobj = bpy.data.objects.new("BenchServo", sblock)
        sobj.data.materials.append(alu_mat)
        scene.collection.objects.link(sobj)
        sobj.rotation_euler = (0.0, 0.0, math.radians(32.0))
        bpy.context.view_layer.update()
        min_z = min((sobj.matrix_world @ Vector(c)).z for c in sobj.bound_box)
        sobj.location = (0.14, 0.28, -min_z)

    # Back acoustic studio wall so light reflects softly
    wall = make_beveled_slab("LabBackWall", 8.0, 0.1, 4.0, (0.0, 1.65, 1.8), 0.01)
    wall.data.materials.append(_create_pbr_material("LabWall", (0.14, 0.17, 0.21, 1.0), 0.72, 0.12))

    # Cinematic warm-amber key + cool studio rim lighting
    def add_light(name: str, loc: tuple[float, float, float], target: tuple[float, float, float], energy: float, color: tuple[float, float, float], size_x: float, size_y: float):
        ld = bpy.data.lights.new(name, type="AREA")
        ld.shape = "RECTANGLE"
        ld.size = size_x
        ld.size_y = size_y
        ld.energy = energy
        ld.color = color
        lo = bpy.data.objects.new(name, ld)
        scene.collection.objects.link(lo)
        lo.location = loc
        lo.rotation_euler = (Vector(target) - Vector(loc)).normalized().to_track_quat("-Z", "Y").to_euler()

    add_light("WarmAmberKey", (1.25, -0.75, 1.15), (0.0, 0.2, 0.05), 115.0, (1.0, 0.72, 0.42), 1.4, 0.6)
    add_light("CoolOverheadFill", (-1.1, -0.6, 1.45), (0.0, 0.25, 0.0), 42.0, (0.64, 0.80, 1.0), 2.2, 1.2)
    add_light("BackAmberRim", (0.0, 1.25, 0.95), (0.0, 0.15, 0.0), 70.0, (1.0, 0.66, 0.30), 2.6, 0.35)

    # Low architectural camera with shallow DOF bokeh
    cam_data = bpy.data.cameras.new("LabCam")
    cam_data.lens = 42.0
    cam_data.dof.use_dof = True
    cam_data.dof.focus_distance = 1.28
    cam_data.dof.aperture_fstop = 2.8
    cam_obj = bpy.data.objects.new("LabCam", cam_data)
    scene.collection.objects.link(cam_obj)
    cam_loc = Vector((-0.78, -0.95, 0.44))
    cam_target = Vector((0.06, 0.24, 0.08))
    cam_obj.location = cam_loc
    cam_obj.rotation_euler = (cam_target - cam_loc).normalized().to_track_quat("-Z", "Y").to_euler()
    scene.camera = cam_obj

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_png = Path(tmp.name)
    try:
        scene.render.filepath = str(tmp_png)
        bpy.ops.render.render(write_still=True)
        img = bpy.data.images.load(str(tmp_png))
        scene.render.image_settings.file_format = "WEBP"
        scene.render.image_settings.quality = 88
        scene.render.image_settings.color_mode = "RGB"
        img.save_render(str(out_webp), scene=scene)
        bpy.data.images.remove(img)
    finally:
        tmp_png.unlink(missing_ok=True)

    print(f"[OK] real-world: cover.webp={out_webp.stat().st_size / 1024:.1f} KB")


# ---------------------------------------------------------------------------
# MuJoCo Worker Mode: Render real simulation world covers
# ---------------------------------------------------------------------------


def _render_single_mujoco_shot(xml_path: Path, shot_cfg: dict, out_webp: Path) -> None:
    import mujoco
    from PIL import Image

    model = mujoco.MjModel.from_xml_path(str(xml_path))
    data = mujoco.MjData(model)

    # Apply stand keyframe when present (e.g. G1 in apt/house)
    if shot_cfg.get("keyframe"):
        kid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_KEY, shot_cfg["keyframe"])
        if kid >= 0:
            mujoco.mj_resetDataKeyframe(model, data, kid)

    # Reposition floating-base robot cleanly into scenic room coordinates if specified
    if shot_cfg.get("robot_xy_yaw"):
        rx, ry, yaw = shot_cfg["robot_xy_yaw"]
        data.qpos[0] = rx
        data.qpos[1] = ry
        half = yaw * 0.5
        data.qpos[3] = math.cos(half)
        data.qpos[4] = 0.0
        data.qpos[5] = 0.0
        data.qpos[6] = math.sin(half)

    # Apply initial arm joints for tabletop workbenches
    if shot_cfg.get("initial_joints"):
        for jname, val in shot_cfg["initial_joints"].items():
            jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, jname)
            if jid >= 0:
                qadr = model.jnt_qposadr[jid]
                data.qpos[qadr] = float(val)
            aid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_ACTUATOR, jname)
            if aid >= 0:
                data.ctrl[aid] = float(val)

    mujoco.mj_forward(model, data)

    width = int(shot_cfg["width"])
    height = int(shot_cfg["height"])
    renderer = mujoco.Renderer(model, height=height, width=width)
    try:
        cam = mujoco.MjvCamera()
        cam.type = mujoco.mjtCamera.mjCAMERA_FREE
        cam.lookat[:] = shot_cfg["lookat"]
        cam.distance = float(shot_cfg["distance"])
        cam.azimuth = float(shot_cfg["azimuth"])
        cam.elevation = float(shot_cfg["elevation"])

        opt = mujoco.MjvOption()
        opt.geomgroup[0] = 1
        opt.geomgroup[1] = 1
        opt.geomgroup[2] = 1
        opt.geomgroup[3] = 0  # Hide collision hulls
        opt.geomgroup[4] = 0  # Hide helper sites
        opt.geomgroup[5] = 0

        renderer.update_scene(data, camera=cam, scene_option=opt)
        rgb = renderer.render()
    finally:
        renderer.close()

    Image.fromarray(rgb).save(out_webp, format="WEBP", quality=88, method=6)
    print(f"[OK] {out_webp.parent.name}/{out_webp.name}={out_webp.stat().st_size / 1024:.1f} KB")


def _mujoco_render_world(world_key: str) -> None:
    src_root = str(REPO_ROOT / "src")
    if src_root not in sys.path:
        sys.path.insert(0, src_root)
    from nerv.world.rendering import configure_software_egl

    configure_software_egl()

    cfg = MUJOCO_WORLD_CONFIGS[world_key]
    out_dir = PUBLIC_WORLDS / world_key
    out_dir.mkdir(parents=True, exist_ok=True)

    if cfg.get("builder") == "tabletop_workbench":
        assets_str = str(ASSETS_ROOT)
        if assets_str not in sys.path:
            sys.path.insert(0, assets_str)
        from scenes.tabletop_workbench.generate import build

        with tempfile.TemporaryDirectory(prefix="nerv-cover-") as td:
            tmp_dir = Path(td)
            shots = [("cover.webp", cfg)]
            for filename, vcfg in (cfg.get("variants") or {}).items():
                merged = {**cfg, **vcfg}
                shots.append((filename, merged))
            for idx, (filename, shot_cfg) in enumerate(shots):
                xml_path = tmp_dir / f"shot_{idx}.xml"
                bcfg = shot_cfg.get("build_config") or {}
                build(
                    bcfg.get("preset", "pick-place"),
                    xml_path,
                    body=shot_cfg.get("body"),
                    table_size=bcfg.get("table_size"),
                )
                _render_single_mujoco_shot(xml_path, shot_cfg, out_dir / filename)
        return

    xml_path = ASSETS_ROOT / cfg["xml"]
    _render_single_mujoco_shot(xml_path, cfg, out_dir / "cover.webp")


# ---------------------------------------------------------------------------
# Orchestrator CLI
# ---------------------------------------------------------------------------


def _run_blender_worker(blender_bin: Path, task_args: list[str]) -> None:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [
        str(blender_bin),
        "--background",
        "--factory-startup",
        "--python",
        str(Path(__file__).resolve()),
        "--",
        *task_args,
    ]
    subprocess.run(cmd, check=True, env=env)


def _run_mujoco_worker(mujoco_py: Path, worlds: list[str]) -> None:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["MUJOCO_GL"] = "egl"
    env["LIBGL_ALWAYS_SOFTWARE"] = "1"
    cmd = [
        str(mujoco_py),
        "-B",
        str(Path(__file__).resolve()),
        "--mujoco-worker",
        *worlds,
    ]
    subprocess.run(cmd, check=True, env=env)


def main(argv: list[str]) -> int:
    # Handle internal Blender worker invocation (`blender ... -- --blender-worker ...`)
    if "--" in argv:
        argv = argv[argv.index("--") + 1 :]

    parser = argparse.ArgumentParser(description="Build NERV showroom 3D GLBs and world covers.")
    parser.add_argument("--robots", action="store_true", help="Build 3D showroom GLBs & studio posters")
    parser.add_argument("--worlds", action="store_true", help="Render real simulation & real-world covers")
    parser.add_argument("--all", action="store_true", help="Build both robots and world covers")
    parser.add_argument("--only", action="append", default=[], help="Restrict to specific robot/world key(s)")
    parser.add_argument("--blender", type=Path, default=DEFAULT_BLENDER)
    parser.add_argument("--mujoco-python", type=Path, default=DEFAULT_MUJOCO_PYTHON)
    parser.add_argument("--blender-worker-robot", action="append", default=[])
    parser.add_argument("--blender-worker-real-world", action="store_true")
    parser.add_argument("--mujoco-worker", nargs="*", default=None)
    args = parser.parse_args(argv)

    if args.blender_worker_robot or args.blender_worker_real_world:
        for rk in args.blender_worker_robot:
            _blender_build_robot(rk)
        if args.blender_worker_real_world:
            _blender_render_real_world_cover()
        return 0

    if args.mujoco_worker is not None:
        for wk in args.mujoco_worker:
            _mujoco_render_world(wk)
        return 0

    do_robots = args.robots or args.all
    do_worlds = args.worlds or args.all
    if not do_robots and not do_worlds:
        parser.print_help()
        return 1

    only = set(args.only)

    if do_robots:
        target_robots = [k for k in ROBOT_CONFIGS if not only or k in only]
        if target_robots:
            worker_args = []
            for rk in target_robots:
                worker_args.extend(["--blender-worker-robot", rk])
            _run_blender_worker(args.blender, worker_args)

    if do_worlds:
        target_sim = [k for k in MUJOCO_WORLD_CONFIGS if not only or k in only]
        if target_sim:
            _run_mujoco_worker(args.mujoco_python, target_sim)
        if not only or "real-world" in only:
            _run_blender_worker(args.blender, ["--blender-worker-real-world"])

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
