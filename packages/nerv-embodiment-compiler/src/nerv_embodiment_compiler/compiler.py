"""One-source-multi-target EmbodimentSpec v2 compiler emitting the canonical 9-file bundle."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
from typing import Any
import xml.etree.ElementTree as ET

import mujoco
import numpy as np
import yaml

from nerv_runtime_sdk.dof import (
    DoFGroup,
    DriveMode,
    opengl_to_opencv_extrinsics,
)
from nerv_runtime_sdk.license_firewall import (
    LicenseFirewall,
    LicenseViolationError,
    ProvenanceAssetRecord,
    TargetPool,
)

from .spec import EmbodimentSpecV2, JointDefSpec, load_embodiment_spec
from .usd_export import export_mjcf_to_openusd

BUNDLE_FILENAMES: tuple[str, ...] = (
    "model.xml",
    "model.urdf",
    "model.usd",
    "model.srdf",
    "joint_map.json",
    "camera_rig.json",
    "dof_partitions.json",
    "reachability_profile.json",
    "provenance.json",
)

# Canonical 1:1 normal-apt task working heights & doorway requirements (no scene falsification).
NORMAL_APT_TASK_SPECS: tuple[dict[str, Any], ...] = (
    {
        "task_id": "T01_cold_drink_delivery",
        "name": "Cold Drink Delivery",
        "required_z_min_m": 0.45,
        "required_z_max_m": 1.15,
        "requires_0p72m_door": False,
        "required_payload_kg": 0.36,
    },
    {
        "task_id": "T02_grocery_restock",
        "name": "Grocery Restocking",
        "required_z_min_m": 0.75,
        "required_z_max_m": 1.15,
        "requires_0p72m_door": False,
        "required_payload_kg": 1.04,
    },
    {
        "task_id": "T03_vegetable_slicing",
        "name": "Vegetable Slicing Prep",
        "required_z_min_m": 0.85,
        "required_z_max_m": 0.90,
        "requires_0p72m_door": False,
        "required_payload_kg": 0.30,
    },
    {
        "task_id": "T04_bread_breakfast_plate",
        "name": "Bread Slicing & Breakfast Plating",
        "required_z_min_m": 0.75,
        "required_z_max_m": 0.88,
        "requires_0p72m_door": False,
        "required_payload_kg": 0.60,
    },
    {
        "task_id": "T05_dining_cleanup_trash",
        "name": "Dining Cleanup & Trash Sort",
        "required_z_min_m": 0.66,
        "required_z_max_m": 0.85,
        "requires_0p72m_door": False,
        "required_payload_kg": 0.60,
    },
    {
        "task_id": "T06_gather_dirty_clothes",
        "name": "Gather Dirty Clothes to Hamper",
        "required_z_min_m": 0.42,
        "required_z_max_m": 0.58,
        "requires_0p72m_door": False,
        "required_payload_kg": 0.30,
    },
    {
        "task_id": "T07_load_washing_machine",
        "name": "Load Front-Load Washer & Start",
        "required_z_min_m": 0.45,
        "required_z_max_m": 0.80,
        "requires_0p72m_door": False,
        "required_payload_kg": 0.30,
    },
    {
        "task_id": "T08_washer_to_dryer",
        "name": "Washer-to-Dryer Laundry Transfer",
        "required_z_min_m": 0.45,
        "required_z_max_m": 0.55,
        "requires_0p72m_door": False,
        "required_payload_kg": 0.30,
    },
    {
        "task_id": "T09_cat_wand_play",
        "name": "Closed-Loop Cat Wand Play",
        "required_z_min_m": 0.45,
        "required_z_max_m": 0.95,
        "requires_0p72m_door": False,
        "required_payload_kg": 0.10,
    },
    {
        "task_id": "T10_toilet_scrub",
        "name": "Bathroom Toilet Lid & Bowl Scrubbing",
        "required_z_min_m": 0.38,
        "required_z_max_m": 0.80,
        "requires_0p72m_door": True,
        "required_payload_kg": 0.25,
    },
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _box_inertia(mass: float, lx: float, ly: float, lz: float) -> tuple[float, float, float]:
    """Solid cuboid principal diagonal inertia (strictly satisfies triangle inequality)."""
    m = max(float(mass), 1e-4)
    ix = m * (ly * ly + lz * lz) / 12.0
    iy = m * (lx * lx + lz * lz) / 12.0
    iz = m * (lx * lx + ly * ly) / 12.0
    return (max(ix, 1e-6), max(iy, 1e-6), max(iz, 1e-6))


def _cyl_inertia(mass: float, r: float, length: float, axis_idx: int = 2) -> tuple[float, float, float]:
    """Solid cylinder principal diagonal inertia aligned with ``axis_idx`` (0=X,1=Y,2=Z)."""
    m = max(float(mass), 1e-4)
    i_axial = 0.5 * m * r * r
    i_trans = (1.0 / 12.0) * m * (3.0 * r * r + length * length)
    vals = [i_trans, i_trans, i_trans]
    vals[axis_idx] = i_axial
    return (max(vals[0], 1e-6), max(vals[1], 1e-6), max(vals[2], 1e-6))


def _fmt_vec(vals: tuple[float, ...] | list[float], prec: int = 6) -> str:
    return " ".join(f"{float(v):.{prec}g}" for v in vals)


def _quat_wxyz_to_rotmat(q: tuple[float, float, float, float]) -> np.ndarray:
    w, x, y, z = q
    return np.array(
        [
            [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)],
            [2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)],
            [2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)],
        ],
        dtype=np.float64,
    )


def _pose_to_matrix(pos: tuple[float, float, float], quat_wxyz: tuple[float, float, float, float]) -> np.ndarray:
    mat = np.eye(4, dtype=np.float64)
    mat[:3, :3] = _quat_wxyz_to_rotmat(quat_wxyz)
    mat[:3, 3] = np.asarray(pos, dtype=np.float64)
    return mat


def _indent_xml(elem: ET.Element, level: int = 0) -> None:
    pad = "\n" + "  " * level
    if len(elem):
        if not elem.text or not elem.text.strip():
            elem.text = pad + "  "
        for child in elem:
            _indent_xml(child, level + 1)
        if not elem[-1].tail or not elem[-1].tail.strip():
            elem[-1].tail = pad
    if level and (not elem.tail or not elem.tail.strip()):
        elem.tail = pad


@dataclass(frozen=True)
class LinkRecord:
    """Flattened link/joint graph node shared across MJCF, URDF, OpenUSD, and SRDF emitters."""

    name: str
    parent: str | None
    pos_m: tuple[float, float, float]
    mass_kg: float
    inertia_diag: tuple[float, float, float]
    com_local_m: tuple[float, float, float]
    shape: str  # "box" | "cylinder" | "capsule" | "sphere"
    size: tuple[float, ...]
    rgba: tuple[float, float, float, float]
    joint: JointDefSpec | None = None
    dof_group: DoFGroup | None = None
    geom_fromto: tuple[float, float, float, float, float, float] | None = None
    collision_friction: tuple[float, float, float] = (0.8, 0.005, 0.0005)
    condim: int = 3
    priority: int = 0
    is_wheel: bool = False
    wheel_axis: tuple[float, float, float] = (0.0, 1.0, 0.0)


@dataclass
class CompiledBundle:
    """Paths and verification receipts produced by ``compile_embodiment``."""

    embodiment_id: str
    output_dir: Path
    files: dict[str, Path]
    reachability_profile: dict[str, Any]
    provenance: dict[str, Any]


def _build_kinematic_graph(
    spec: EmbodimentSpecV2,
) -> tuple[list[LinkRecord], dict[str, list[tuple[str, tuple[float, float, float], tuple[float, float, float, float] | None]]], list[tuple[str, str]]]:
    """Construct the unified link tree, site placements, and adjacent exclude pairs."""
    links: list[LinkRecord] = []
    sites_by_link: dict[str, list[tuple[str, tuple[float, float, float], tuple[float, float, float, float] | None]]] = {}
    excludes: list[tuple[str, str]] = []

    base = spec.base
    root_name = base.root_link_name
    bx, by, bz = base.length_m, base.width_m, base.height_m
    base_inert = _box_inertia(base.mass_kg, bx, by, bz)
    links.append(
        LinkRecord(
            name=root_name,
            parent=None,
            pos_m=(0.0, 0.0, base.start_height_m),
            mass_kg=base.mass_kg,
            inertia_diag=base_inert,
            com_local_m=(0.0, 0.0, base.com_z_m),
            shape="box",
            size=(bx * 0.5, by * 0.5, bz * 0.5),
            rgba=base.visual_color_rgba,
        )
    )
    sites_by_link.setdefault(root_name, []).append(("baseframe", (0.0, 0.0, 0.0), (1.0, 0.0, 0.0, 0.0)))
    sites_by_link.setdefault(spec.head_sensor_slot.imu.parent_link, []).append(
        ("imu_site", spec.head_sensor_slot.imu.pos_m, (1.0, 0.0, 0.0, 0.0))
    )
    if spec.head_sensor_slot.lidar_3d is not None:
        lidar = spec.head_sensor_slot.lidar_3d
        sites_by_link.setdefault(lidar.parent_link, []).append(
            ("lidar_3d_site", lidar.pos_m, (1.0, 0.0, 0.0, 0.0))
        )

    # Wheels (wheeled bases)
    for wj in base.wheel_joints:
        r = base.wheel_radius_m or 0.08
        w = base.wheel_width_m
        winert = _cyl_inertia(wj.link_mass_kg, r, w, axis_idx=1)
        links.append(
            LinkRecord(
                name=wj.link_name,
                parent=root_name,
                pos_m=wj.pos_m,
                mass_kg=wj.link_mass_kg,
                inertia_diag=winert,
                com_local_m=(0.0, 0.0, 0.0),
                shape="cylinder",
                size=(r, w * 0.5),
                rgba=(0.14, 0.15, 0.17, 1.0),
                joint=wj,
                dof_group=DoFGroup.BASE,
                collision_friction=base.wheel_friction,
                condim=3,
                priority=1,
                is_wheel=True,
                wheel_axis=wj.axis,
            )
        )
        excludes.append((root_name, wj.link_name))

    # Bipedal legs
    for leg in base.legs:
        parent = root_name
        first = True
        for idx, j in enumerate(leg.joints):
            pos = leg.hip_mount_pos_m if first else j.pos_m
            first = False
            dx, dy, dz = (c * j.link_length_m for c in j.link_dir)
            is_foot = idx == len(leg.joints) - 1
            if is_foot:
                fl, fw, fh = leg.foot_size_lwh_m
                inert = _box_inertia(leg.foot_mass_kg, fl, fw, fh)
                links.append(
                    LinkRecord(
                        name=j.link_name,
                        parent=parent,
                        pos_m=pos,
                        mass_kg=leg.foot_mass_kg,
                        inertia_diag=inert,
                        com_local_m=(0.025, 0.0, -fh * 0.5),
                        shape="box",
                        size=(fl * 0.5, fw * 0.5, fh * 0.5),
                        rgba=(0.18, 0.20, 0.23, 1.0),
                        joint=j,
                        dof_group=DoFGroup.LEGS_WBC,
                        collision_friction=leg.foot_friction,
                        condim=3,
                        priority=1,
                    )
                )
                sites_by_link.setdefault(j.link_name, []).append(
                    (f"{leg.side}_foot_site", (0.0, 0.0, -fh), (1.0, 0.0, 0.0, 0.0))
                )
            else:
                inert = _cyl_inertia(j.link_mass_kg, j.link_radius_m, j.link_length_m, axis_idx=2)
                links.append(
                    LinkRecord(
                        name=j.link_name,
                        parent=parent,
                        pos_m=pos,
                        mass_kg=j.link_mass_kg,
                        inertia_diag=inert,
                        com_local_m=(dx * 0.5, dy * 0.5, dz * 0.5),
                        shape="capsule",
                        size=(j.link_radius_m,),
                        rgba=j.color_rgba,
                        joint=j,
                        dof_group=DoFGroup.LEGS_WBC,
                        geom_fromto=(0.0, 0.0, 0.0, dx, dy, dz),
                    )
                )
            excludes.append((parent, j.link_name))
            parent = j.link_name

    # Torso chain
    torso = spec.torso
    torso_parent = root_name
    tx, ty, tz = torso.dimensions_lwh_m
    if torso.joints:
        for idx, j in enumerate(torso.joints):
            pos = torso.mount_pos_m if idx == 0 else j.pos_m
            is_last = idx == len(torso.joints) - 1
            if is_last:
                inert = _box_inertia(j.link_mass_kg, tx, ty, tz)
                links.append(
                    LinkRecord(
                        name=j.link_name,
                        parent=torso_parent,
                        pos_m=pos,
                        mass_kg=j.link_mass_kg,
                        inertia_diag=inert,
                        com_local_m=(0.0, 0.0, tz * 0.5),
                        shape="box",
                        size=(tx * 0.5, ty * 0.5, tz * 0.5),
                        rgba=torso.visual_color_rgba,
                        joint=j,
                        dof_group=DoFGroup.TORSO,
                    )
                )
            else:
                dx, dy, dz = (c * j.link_length_m for c in j.link_dir)
                inert = _cyl_inertia(j.link_mass_kg, j.link_radius_m, j.link_length_m, axis_idx=2)
                links.append(
                    LinkRecord(
                        name=j.link_name,
                        parent=torso_parent,
                        pos_m=pos,
                        mass_kg=j.link_mass_kg,
                        inertia_diag=inert,
                        com_local_m=(dx * 0.5, dy * 0.5, dz * 0.5),
                        shape="capsule",
                        size=(j.link_radius_m,),
                        rgba=j.color_rgba,
                        joint=j,
                        dof_group=DoFGroup.TORSO,
                        geom_fromto=(0.0, 0.0, 0.0, dx, dy, dz),
                    )
                )
            excludes.append((torso_parent, j.link_name))
            torso_parent = j.link_name
    else:
        inert = _box_inertia(torso.mass_kg, tx, ty, tz)
        links.append(
            LinkRecord(
                name="torso_link",
                parent=torso_parent,
                pos_m=torso.mount_pos_m,
                mass_kg=torso.mass_kg,
                inertia_diag=inert,
                com_local_m=(0.0, 0.0, tz * 0.5),
                shape="box",
                size=(tx * 0.5, ty * 0.5, tz * 0.5),
                rgba=torso.visual_color_rgba,
            )
        )
        excludes.append((torso_parent, "torso_link"))
        torso_parent = "torso_link"

    torso_top_link = torso_parent

    # Head sensor slot
    head = spec.head_sensor_slot
    hx, hy, hz = head.dimensions_lwh_m
    head_parent = torso_top_link
    if head.joints:
        for idx, j in enumerate(head.joints):
            pos = torso.head_mount_pos_m if idx == 0 else j.pos_m
            is_last = idx == len(head.joints) - 1
            if is_last:
                inert = _box_inertia(head.mass_kg, hx, hy, hz)
                links.append(
                    LinkRecord(
                        name=j.link_name,
                        parent=head_parent,
                        pos_m=pos,
                        mass_kg=head.mass_kg,
                        inertia_diag=inert,
                        com_local_m=(0.0, 0.0, hz * 0.5),
                        shape="box",
                        size=(hx * 0.5, hy * 0.5, hz * 0.5),
                        rgba=(0.88, 0.90, 0.92, 1.0),
                        joint=j,
                        dof_group=DoFGroup.HEAD,
                    )
                )
            else:
                inert = _cyl_inertia(j.link_mass_kg, 0.045, 0.08, axis_idx=2)
                links.append(
                    LinkRecord(
                        name=j.link_name,
                        parent=head_parent,
                        pos_m=pos,
                        mass_kg=j.link_mass_kg,
                        inertia_diag=inert,
                        com_local_m=(0.0, 0.0, 0.04),
                        shape="cylinder",
                        size=(0.045, 0.04),
                        rgba=(0.24, 0.27, 0.31, 1.0),
                        joint=j,
                        dof_group=DoFGroup.HEAD,
                    )
                )
            excludes.append((head_parent, j.link_name))
            head_parent = j.link_name
    else:
        inert = _box_inertia(head.mass_kg, hx, hy, hz)
        links.append(
            LinkRecord(
                name="head_link",
                parent=head_parent,
                pos_m=torso.head_mount_pos_m,
                mass_kg=head.mass_kg,
                inertia_diag=inert,
                com_local_m=(0.0, 0.0, hz * 0.5),
                shape="box",
                size=(hx * 0.5, hy * 0.5, hz * 0.5),
                rgba=(0.20, 0.22, 0.26, 1.0),
            )
        )
        excludes.append((head_parent, "head_link"))

    # Arms + End effectors
    arm_link_names: dict[str, list[str]] = {"left": [], "right": []}
    for side in ("left", "right"):
        if side not in spec.arms:
            continue
        arm = spec.arms[side]
        arm_group = DoFGroup.LEFT_ARM if side == "left" else DoFGroup.RIGHT_ARM
        ee_group = DoFGroup.LEFT_GRIPPER if side == "left" else DoFGroup.RIGHT_GRIPPER
        mount_pos = torso.arm_mount_left_pos_m if side == "left" else torso.arm_mount_right_pos_m
        parent = torso_top_link
        for idx, j in enumerate(arm.joints):
            pos = mount_pos if idx == 0 else j.pos_m
            dx, dy, dz = (c * j.link_length_m for c in j.link_dir)
            inert = _cyl_inertia(j.link_mass_kg, j.link_radius_m, j.link_length_m, axis_idx=2)
            links.append(
                LinkRecord(
                    name=j.link_name,
                    parent=parent,
                    pos_m=pos,
                    mass_kg=j.link_mass_kg,
                    inertia_diag=inert,
                    com_local_m=(dx * 0.5, dy * 0.5, dz * 0.5),
                    shape="capsule",
                    size=(j.link_radius_m,),
                    rgba=j.color_rgba,
                    joint=j,
                    dof_group=arm_group,
                    geom_fromto=(0.0, 0.0, 0.0, dx, dy, dz),
                )
            )
            excludes.append((parent, j.link_name))
            arm_link_names[side].append(j.link_name)
            parent = j.link_name

        # Canonical EE grasp frame site on tool flange link
        sites_by_link.setdefault(parent, []).append(
            (arm.ee_site_name, arm.ee_site_offset_m, (1.0, 0.0, 0.0, 0.0))
        )
        if arm.wrist_ft_sensor is not None:
            sites_by_link.setdefault(parent, []).append(
                (arm.wrist_ft_sensor.site_name, arm.wrist_ft_sensor.pos_m, (1.0, 0.0, 0.0, 0.0))
            )

        # End effector fingers/jaws
        if side in spec.end_effectors:
            ee = spec.end_effectors[side]
            for f_idx, fj in enumerate(ee.joints):
                dx, dy, dz = (c * fj.link_length_m for c in fj.link_dir)
                inert = _box_inertia(
                    fj.link_mass_kg,
                    max(fj.link_radius_m * 2.0, 0.014),
                    max(fj.link_radius_m * 2.0, 0.014),
                    fj.link_length_m,
                )
                finger_parent = parent if ee.kind == "parallel_gripper" or f_idx in (0, 3, 5) else ee.joints[f_idx - 1].link_name
                links.append(
                    LinkRecord(
                        name=fj.link_name,
                        parent=finger_parent,
                        pos_m=fj.pos_m,
                        mass_kg=fj.link_mass_kg,
                        inertia_diag=inert,
                        com_local_m=(dx * 0.5, dy * 0.5, dz * 0.5),
                        shape="capsule",
                        size=(fj.link_radius_m,),
                        rgba=(0.16, 0.18, 0.21, 1.0),
                        joint=fj,
                        dof_group=ee_group,
                        geom_fromto=(0.0, 0.0, 0.0, dx, dy, dz),
                        collision_friction=ee.grip_friction,
                        condim=ee.condim,
                        priority=1,
                    )
                )
                excludes.append((finger_parent, fj.link_name))
                excludes.append((parent, fj.link_name))
                arm_link_names[side].append(fj.link_name)

    # Disable self-collision between upper torso/chassis and upper arm shoulder housings + non-adjacent fingers
    for side in ("left", "right"):
        chain = arm_link_names[side]
        if chain:
            excludes.append((root_name, chain[0]))
            excludes.append((torso_top_link, chain[0]))
            if len(chain) > 1:
                excludes.append((torso_top_link, chain[1]))
            # Exclude adjacent + sibling finger collisions inside end effector
            for i in range(len(chain)):
                for k in range(i + 1, min(i + 3, len(chain))):
                    excludes.append((chain[i], chain[k]))
            if side in spec.end_effectors:
                ee_links = [fj.link_name for fj in spec.end_effectors[side].joints]
                for i in range(len(ee_links)):
                    for k in range(i + 1, len(ee_links)):
                        excludes.append((ee_links[i], ee_links[k]))

    # Exclude torso chain against root, wheels, and adjacent waist/torso gimbal hops
    torso_links = [j.link_name for j in spec.torso.joints] or ["torso_link"]
    for i, tl in enumerate(torso_links):
        excludes.append((root_name, tl))
        for wj in spec.base.wheel_joints:
            excludes.append((wj.link_name, tl))
        for k in range(i + 1, min(i + 3, len(torso_links))):
            excludes.append((tl, torso_links[k]))
    # Exclude hip joints against each other & adjacent torso links
    leg_roots = [leg.joints[0].link_name for leg in spec.base.legs if leg.joints]
    if len(leg_roots) == 2:
        excludes.append((leg_roots[0], leg_roots[1]))
    for leg in spec.base.legs:
        for idx in range(len(leg.joints)):
            for k in range(idx + 1, min(idx + 3, len(leg.joints))):
                excludes.append((leg.joints[idx].link_name, leg.joints[k].link_name))

    # Deduplicate excludes deterministically
    unique_excludes = sorted({(min(a, b), max(a, b)) for a, b in excludes if a != b})
    return links, sites_by_link, unique_excludes


def _emit_mjcf(
    spec: EmbodimentSpecV2,
    links: list[LinkRecord],
    sites_by_link: dict[str, list[tuple[str, tuple[float, float, float], tuple[float, float, float, float] | None]]],
    excludes: list[tuple[str, str]],
    staged_meshes: dict[str, tuple[str, str | None]] | None = None,
) -> str:
    """Emit NERV-compliant MuJoCo MJCF (`group=2` visual, `group=3` collision, `group=5` sites, zero `<option>`)."""
    root_el = ET.Element("mujoco", {"model": spec.embodiment_id.replace("-", "_")})
    ET.SubElement(root_el, "compiler", {"angle": "radian", "autolimits": "true"})

    # Defaults respecting NERV ray-mask groups
    default_el = ET.SubElement(root_el, "default")
    cls_name = spec.embodiment_id.replace("-", "_")
    robot_def = ET.SubElement(default_el, "default", {"class": cls_name})
    ET.SubElement(robot_def, "site", {"group": "5", "size": "0.012", "rgba": "0.95 0.25 0.20 0.85"})
    vis_def = ET.SubElement(robot_def, "default", {"class": f"{cls_name}_visual"})
    ET.SubElement(vis_def, "geom", {"group": "2", "contype": "0", "conaffinity": "0", "density": "0"})
    col_def = ET.SubElement(robot_def, "default", {"class": f"{cls_name}_collision"})
    ET.SubElement(
        col_def,
        "geom",
        {"group": "3", "rgba": "0.25 0.55 0.85 0.45", "solref": "0.01 1", "condim": "3"},
    )

    # Materials & audited visual meshes
    asset_el = ET.SubElement(root_el, "asset")
    meshes_by_link: dict[str, list[str]] = {}
    link_names = {rec.name for rec in links}
    for mesh_id, (staged_rel, attach_link) in sorted((staged_meshes or {}).items()):
        if staged_rel.lower().endswith((".obj", ".stl")):
            ET.SubElement(asset_el, "mesh", {"name": mesh_id, "file": staged_rel})
            if attach_link is not None:
                if attach_link not in link_names:
                    raise ValueError(
                        f"per_mesh_licenses {mesh_id!r} attach_link={attach_link!r} does not match any kinematic link"
                    )
                meshes_by_link.setdefault(attach_link, []).append(mesh_id)
    ET.SubElement(
        asset_el,
        "material",
        {
            "name": f"{cls_name}_body_mat",
            "rgba": _fmt_vec(spec.base.visual_color_rgba),
            "specular": "0.45",
            "shininess": "0.35",
        },
    )
    ET.SubElement(
        asset_el,
        "material",
        {
            "name": f"{cls_name}_accent_mat",
            "rgba": _fmt_vec(spec.base.accent_color_rgba),
            "specular": "0.60",
            "shininess": "0.50",
        },
    )
    ET.SubElement(
        asset_el,
        "material",
        {
            "name": f"{cls_name}_dark_mat",
            "rgba": "0.14 0.16 0.19 1",
            "specular": "0.35",
            "shininess": "0.25",
        },
    )

    worldbody = ET.SubElement(root_el, "worldbody")

    children_map: dict[str | None, list[LinkRecord]] = {}
    for rec in links:
        children_map.setdefault(rec.parent, []).append(rec)

    cams_by_link: dict[str, list[Any]] = {}
    for cam in spec.cameras:
        cams_by_link.setdefault(cam.parent_link, []).append(cam)

    def add_body(parent_xml: ET.Element, rec: LinkRecord) -> None:
        attrs = {"name": rec.name, "pos": _fmt_vec(rec.pos_m)}
        if rec.parent is None:
            attrs["childclass"] = cls_name
        body_el = ET.SubElement(parent_xml, "body", attrs)

        if rec.parent is None and spec.base.floating_base:
            ET.SubElement(body_el, "freejoint", {"name": f"{cls_name}_root_freejoint"})

        if rec.joint is not None:
            j = rec.joint
            j_attrs = {
                "name": j.name,
                "type": "hinge" if j.joint_type in ("hinge", "continuous") else "slide",
                "axis": _fmt_vec(j.axis),
                "damping": f"{j.damping:.6g}",
                "armature": f"{j.armature:.6g}",
                "frictionloss": f"{j.frictionloss:.6g}",
            }
            if j.joint_type != "continuous":
                j_attrs["limited"] = "true"
                j_attrs["range"] = f"{j.limits_si[0]:.6g} {j.limits_si[1]:.6g}"
            else:
                j_attrs["limited"] = "false"
            if j.joint_type == "slide" and abs(j.axis[2]) > 0.9:
                j_attrs["solreffriction"] = "0.004 1"
            ET.SubElement(body_el, "joint", j_attrs)

        ET.SubElement(
            body_el,
            "inertial",
            {
                "pos": _fmt_vec(rec.com_local_m),
                "mass": f"{rec.mass_kg:.6g}",
                "diaginertia": _fmt_vec(rec.inertia_diag),
            },
        )

        # Visual + Collision geoms
        attached_meshes = meshes_by_link.get(rec.name, [])
        if rec.parent is None:
            # Styled multi-part base chassis visual + clean collision hull lifted above floor clearance
            bx, by, bz = spec.base.length_m, spec.base.width_m, spec.base.height_m
            clearance = 0.045 if spec.base.wheel_radius_m else 0.0
            body_z_center = clearance + bz * 0.5 if spec.base.wheel_radius_m else 0.0
            if attached_meshes:
                for mesh_id in attached_meshes:
                    ET.SubElement(
                        body_el,
                        "geom",
                        {
                            "name": f"{rec.name}_vis_mesh_{mesh_id}",
                            "class": f"{cls_name}_visual",
                            "type": "mesh",
                            "mesh": mesh_id,
                            "material": f"{cls_name}_body_mat",
                        },
                    )
            else:
                ET.SubElement(
                    body_el,
                    "geom",
                    {
                        "name": f"{rec.name}_vis_shell",
                        "class": f"{cls_name}_visual",
                        "type": "box",
                        "pos": _fmt_vec((0.0, 0.0, body_z_center)),
                        "size": _fmt_vec((bx * 0.48, by * 0.48, bz * 0.46)),
                        "material": f"{cls_name}_body_mat",
                    },
                )
            emit_root_bumper = (
                spec.tier == "tier0"
                or (spec.base.kinematic_class != "fixed_base" and not attached_meshes)
            )
            if emit_root_bumper:
                ET.SubElement(
                    body_el,
                    "geom",
                    {
                        "name": f"{rec.name}_vis_bumper",
                        "class": f"{cls_name}_visual",
                        "type": "box",
                        "pos": _fmt_vec((0.0, 0.0, body_z_center - bz * 0.34)),
                        "size": _fmt_vec((bx * 0.50, by * 0.50, bz * 0.14)),
                        "material": f"{cls_name}_accent_mat",
                    },
                )
            ET.SubElement(
                body_el,
                "geom",
                {
                    "name": f"{rec.name}_col_chassis",
                    "class": f"{cls_name}_collision",
                    "type": "box",
                    "pos": _fmt_vec((0.0, 0.0, body_z_center)),
                    "size": _fmt_vec((bx * 0.49, by * 0.49, bz * 0.48)),
                    "friction": _fmt_vec(rec.collision_friction),
                },
            )
            # Low-friction caster spheres touching z=0 for wheeled bases
            for c_idx, (cx, cy) in enumerate(spec.base.caster_positions_xy_m):
                cr = spec.base.caster_radius_m
                ET.SubElement(
                    body_el,
                    "geom",
                    {
                        "name": f"{rec.name}_caster_vis_{c_idx}",
                        "class": f"{cls_name}_visual",
                        "type": "sphere",
                        "pos": _fmt_vec((cx, cy, cr)),
                        "size": f"{cr:.6g}",
                        "material": f"{cls_name}_dark_mat",
                    },
                )
                ET.SubElement(
                    body_el,
                    "geom",
                    {
                        "name": f"{rec.name}_caster_col_{c_idx}",
                        "class": f"{cls_name}_collision",
                        "type": "sphere",
                        "pos": _fmt_vec((cx, cy, cr)),
                        "size": f"{cr:.6g}",
                        "friction": _fmt_vec(spec.base.caster_friction),
                        "condim": "3",
                        "solref": "0.01 1",
                    },
                )
        elif rec.is_wheel:
            # MuJoCo cylinder axis is local Z; rotate +90deg about X so wheel axle aligns with FLU +Y
            quat_y = "0.707107 0.707107 0 0"
            ET.SubElement(
                body_el,
                "geom",
                {
                    "name": f"{rec.name}_vis_tire",
                    "class": f"{cls_name}_visual",
                    "type": "cylinder",
                    "quat": quat_y,
                    "size": _fmt_vec(rec.size),
                    "material": f"{cls_name}_dark_mat",
                },
            )
            ET.SubElement(
                body_el,
                "geom",
                {
                    "name": f"{rec.name}_vis_hub",
                    "class": f"{cls_name}_visual",
                    "type": "cylinder",
                    "quat": quat_y,
                    "size": _fmt_vec((rec.size[0] * 0.58, rec.size[1] * 1.05)),
                    "material": f"{cls_name}_accent_mat",
                },
            )
            ET.SubElement(
                body_el,
                "geom",
                {
                    "name": f"{rec.name}_col_tire",
                    "class": f"{cls_name}_collision",
                    "type": "cylinder",
                    "quat": quat_y,
                    "size": _fmt_vec(rec.size),
                    "friction": _fmt_vec(rec.collision_friction),
                    "condim": str(rec.condim),
                    "priority": str(rec.priority),
                    "solref": "0.01 1",
                },
            )
        elif rec.shape == "capsule" and rec.geom_fromto is not None:
            ET.SubElement(
                body_el,
                "geom",
                {
                    "name": f"{rec.name}_vis_seg",
                    "class": f"{cls_name}_visual",
                    "type": "capsule",
                    "fromto": _fmt_vec(rec.geom_fromto),
                    "size": f"{rec.size[0]:.6g}",
                    "rgba": _fmt_vec(rec.rgba),
                },
            )
            # Joint housing collar visual
            ET.SubElement(
                body_el,
                "geom",
                {
                    "name": f"{rec.name}_vis_joint_hub",
                    "class": f"{cls_name}_visual",
                    "type": "sphere",
                    "pos": "0 0 0",
                    "size": f"{rec.size[0] * 1.18:.6g}",
                    "material": f"{cls_name}_accent_mat",
                },
            )
            col_attrs = {
                "name": f"{rec.name}_col_seg",
                "class": f"{cls_name}_collision",
                "type": "capsule",
                "fromto": _fmt_vec(rec.geom_fromto),
                "size": f"{rec.size[0] * 0.96:.6g}",
                "friction": _fmt_vec(rec.collision_friction),
                "condim": str(rec.condim),
                "solref": "0.01 1",
            }
            if rec.priority > 0:
                col_attrs["priority"] = str(rec.priority)
            ET.SubElement(body_el, "geom", col_attrs)
        else:
            # Avoid co-planar primitive-vs-mesh z-fighting on Tier-1+ links that bind sculpted Blender .obj shells
            if spec.tier == "tier0" or not attached_meshes:
                vis_attrs = {
                    "name": f"{rec.name}_vis_body",
                    "class": f"{cls_name}_visual",
                    "type": rec.shape,
                    "pos": _fmt_vec(rec.com_local_m),
                    "size": _fmt_vec(rec.size),
                    "rgba": _fmt_vec(rec.rgba),
                }
                ET.SubElement(body_el, "geom", vis_attrs)
            col_attrs = {
                "name": f"{rec.name}_col_body",
                "class": f"{cls_name}_collision",
                "type": rec.shape,
                "pos": _fmt_vec(rec.com_local_m),
                "size": _fmt_vec(rec.size),
                "friction": _fmt_vec(rec.collision_friction),
                "condim": str(rec.condim),
                "solref": "0.01 1",
            }
            if rec.priority > 0:
                col_attrs["priority"] = str(rec.priority)
            ET.SubElement(body_el, "geom", col_attrs)

        # Audited sculpted Blender visual shells attached to non-root links (group=2, zero mass/collision)
        if rec.parent is not None and attached_meshes:
            for mesh_id in attached_meshes:
                mesh_mat = f"{cls_name}_body_mat"
                if spec.tier == "tier2":
                    mid_low = mesh_id.lower()
                    if any(tok in mid_low for tok in ("robotiq", "gripper", "gantry", "camera", "mast")):
                        mesh_mat = f"{cls_name}_dark_mat"
                    elif "ft_sensor" in mid_low:
                        mesh_mat = f"{cls_name}_accent_mat"
                ET.SubElement(
                    body_el,
                    "geom",
                    {
                        "name": f"{rec.name}_vis_mesh_{mesh_id}",
                        "class": f"{cls_name}_visual",
                        "type": "mesh",
                        "mesh": mesh_id,
                        "material": mesh_mat,
                    },
                )

        # Sites
        for site_name, spos, squat in sites_by_link.get(rec.name, []):
            s_attrs = {"name": site_name, "pos": _fmt_vec(spos), "group": "5"}
            if squat is not None:
                s_attrs["quat"] = _fmt_vec(squat)
            ET.SubElement(body_el, "site", s_attrs)

        # Cameras
        for cam in cams_by_link.get(rec.name, []):
            ET.SubElement(
                body_el,
                "camera",
                {
                    "name": cam.mjcf_camera,
                    "pos": _fmt_vec(cam.pos_m),
                    "quat": _fmt_vec(cam.quat_wxyz),
                    "fovy": f"{cam.fovy_deg:.4g}",
                },
            )

        for child in children_map.get(rec.name, []):
            add_body(body_el, child)

    for root_rec in children_map.get(None, []):
        add_body(worldbody, root_rec)

    # Contact exclusions
    contact_el = ET.SubElement(root_el, "contact")
    for b1, b2 in excludes:
        ET.SubElement(contact_el, "exclude", {"body1": b1, "body2": b2})

    # Actuators
    actuator_el = ET.SubElement(root_el, "actuator")
    for _, j in spec.all_joints():
        lo, hi = j.limits_si
        if j.drive_mode == DriveMode.VELOCITY_WHEEL:
            ET.SubElement(
                actuator_el,
                "velocity",
                {
                    "name": f"act_{j.name}",
                    "joint": j.name,
                    "kv": f"{max(j.kd, 2.0):.6g}",
                    "ctrlrange": f"{-j.velocity_limit_si:.6g} {j.velocity_limit_si:.6g}",
                    "forcerange": f"{-j.effort_limit_si:.6g} {j.effort_limit_si:.6g}",
                },
            )
        elif j.drive_mode == DriveMode.EXPLICIT:
            ET.SubElement(
                actuator_el,
                "motor",
                {
                    "name": f"act_{j.name}",
                    "joint": j.name,
                    "ctrlrange": f"{-j.effort_limit_si:.6g} {j.effort_limit_si:.6g}",
                    "forcerange": f"{-j.effort_limit_si:.6g} {j.effort_limit_si:.6g}",
                },
            )
        else:
            ET.SubElement(
                actuator_el,
                "position",
                {
                    "name": f"act_{j.name}",
                    "joint": j.name,
                    "kp": f"{j.kp:.6g}",
                    "kv": f"{j.kd:.6g}",
                    "ctrlrange": f"{lo:.6g} {hi:.6g}",
                    "forcerange": f"{-j.effort_limit_si:.6g} {j.effort_limit_si:.6g}",
                },
            )

    # Sensors (IMU gyro/acc + optional 6-axis wrist F/T sensors)
    sensor_el = ET.SubElement(root_el, "sensor")
    ET.SubElement(sensor_el, "gyro", {"name": f"{cls_name}_imu_gyro", "site": "imu_site"})
    ET.SubElement(sensor_el, "accelerometer", {"name": f"{cls_name}_imu_acc", "site": "imu_site"})
    for side in ("left", "right"):
        if side in spec.arms and spec.arms[side].wrist_ft_sensor is not None:
            ft = spec.arms[side].wrist_ft_sensor
            ET.SubElement(
                sensor_el,
                "force",
                {"name": f"{cls_name}_{side}_wrist_force", "site": ft.site_name},
            )
            ET.SubElement(
                sensor_el,
                "torque",
                {"name": f"{cls_name}_{side}_wrist_torque", "site": ft.site_name},
            )

    _indent_xml(root_el)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root_el, encoding="unicode") + "\n"


def _emit_urdf(spec: EmbodimentSpecV2, links: list[LinkRecord]) -> str:
    """Emit REP-103 FLU URDF matching the MJCF kinematic tree 1:1."""
    robot = ET.Element("robot", {"name": spec.embodiment_id.replace("-", "_")})

    for rec in links:
        link_el = ET.SubElement(robot, "link", {"name": rec.name})
        inert_el = ET.SubElement(link_el, "inertial")
        ET.SubElement(inert_el, "origin", {"xyz": _fmt_vec(rec.com_local_m), "rpy": "0 0 0"})
        ET.SubElement(inert_el, "mass", {"value": f"{rec.mass_kg:.6g}"})
        ix, iy, iz = rec.inertia_diag
        ET.SubElement(
            inert_el,
            "inertia",
            {
                "ixx": f"{ix:.6g}",
                "ixy": "0",
                "ixz": "0",
                "iyy": f"{iy:.6g}",
                "iyz": "0",
                "izz": f"{iz:.6g}",
            },
        )
        for tag in ("visual", "collision"):
            sub = ET.SubElement(link_el, tag)
            origin_xyz = rec.com_local_m
            origin_rpy = "1.570796 0 0" if rec.is_wheel else "0 0 0"
            ET.SubElement(sub, "origin", {"xyz": _fmt_vec(origin_xyz), "rpy": origin_rpy})
            geom = ET.SubElement(sub, "geometry")
            if rec.shape == "box":
                ET.SubElement(geom, "box", {"size": _fmt_vec((rec.size[0] * 2.0, rec.size[1] * 2.0, rec.size[2] * 2.0))})
            elif rec.shape == "cylinder":
                ET.SubElement(geom, "cylinder", {"radius": f"{rec.size[0]:.6g}", "length": f"{rec.size[1] * 2.0:.6g}"})
            elif rec.shape == "capsule" and rec.geom_fromto is not None:
                x0, y0, z0, x1, y1, z1 = rec.geom_fromto
                length = max(math.dist((x0, y0, z0), (x1, y1, z1)), 0.01)
                ET.SubElement(geom, "cylinder", {"radius": f"{rec.size[0]:.6g}", "length": f"{length:.6g}"})
            else:
                ET.SubElement(geom, "sphere", {"radius": f"{rec.size[0]:.6g}"})

        if rec.parent is not None:
            if rec.joint is not None:
                j = rec.joint
                urdf_type = {"hinge": "revolute", "slide": "prismatic", "continuous": "continuous"}[j.joint_type]
                j_el = ET.SubElement(robot, "joint", {"name": j.name, "type": urdf_type})
                ET.SubElement(j_el, "parent", {"link": rec.parent})
                ET.SubElement(j_el, "child", {"link": rec.name})
                ET.SubElement(j_el, "origin", {"xyz": _fmt_vec(rec.pos_m), "rpy": "0 0 0"})
                ET.SubElement(j_el, "axis", {"xyz": _fmt_vec(j.axis)})
                lim_attrs = {
                    "effort": f"{j.effort_limit_si:.6g}",
                    "velocity": f"{j.velocity_limit_si:.6g}",
                }
                if urdf_type != "continuous":
                    lim_attrs["lower"] = f"{j.limits_si[0]:.6g}"
                    lim_attrs["upper"] = f"{j.limits_si[1]:.6g}"
                ET.SubElement(j_el, "limit", lim_attrs)
                ET.SubElement(j_el, "dynamics", {"damping": f"{j.damping:.6g}", "friction": f"{j.frictionloss:.6g}"})
            else:
                j_el = ET.SubElement(robot, "joint", {"name": f"{rec.parent}_to_{rec.name}_fixed", "type": "fixed"})
                ET.SubElement(j_el, "parent", {"link": rec.parent})
                ET.SubElement(j_el, "child", {"link": rec.name})
                ET.SubElement(j_el, "origin", {"xyz": _fmt_vec(rec.pos_m), "rpy": "0 0 0"})

    _indent_xml(robot)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(robot, encoding="unicode") + "\n"


def _emit_usd(spec: EmbodimentSpecV2, links: list[LinkRecord]) -> str:
    """Emit deterministic OpenUSD ASCII (`#usda 1.0`) articulation hierarchy."""
    prim_root = spec.embodiment_id.replace("-", "_")
    lines = [
        "#usda 1.0",
        "(",
        f'    defaultPrim = "{prim_root}"',
        '    doc = "NERV 2.0.0 compiled EmbodimentSpec v2 OpenUSD articulation"',
        "    metersPerUnit = 1",
        '    upAxis = "Z"',
        ")",
        "",
        f'def Xform "{prim_root}" (',
        '    prepend apiSchemas = ["PhysicsArticulationRootAPI"]',
        ")",
        "{",
        '    def Scope "Links"',
        "    {",
    ]
    for rec in links:
        ix, iy, iz = rec.inertia_diag
        px, py, pz = rec.pos_m
        cx, cy, cz = rec.com_local_m
        lines.extend(
            [
                f'        def Xform "{rec.name}" (',
                '            prepend apiSchemas = ["PhysicsRigidBodyAPI", "PhysicsMassAPI"]',
                "        )",
                "        {",
                f"            double3 xformOp:translate = ({px:.6g}, {py:.6g}, {pz:.6g})",
                '            uniform token[] xformOpOrder = ["xformOp:translate"]',
                f"            float physics:mass = {rec.mass_kg:.6g}",
                f"            point3f physics:centerOfMass = ({cx:.6g}, {cy:.6g}, {cz:.6g})",
                f"            float3 physics:diagonalInertia = ({ix:.6g}, {iy:.6g}, {iz:.6g})",
                "        }",
            ]
        )
    lines.append("    }")
    lines.append('    def Scope "Joints"')
    lines.append("    {")
    for rec in links:
        if rec.parent is None or rec.joint is None:
            continue
        j = rec.joint
        j_prim = "PhysicsPrismaticJoint" if j.joint_type == "slide" else "PhysicsRevoluteJoint"
        drive_token = "linear" if j.joint_type == "slide" else "angular"
        ax_idx = int(np.argmax(np.abs(j.axis)))
        ax_letter = ("X", "Y", "Z")[ax_idx]
        lo, hi = j.limits_si
        if j.joint_type == "hinge":
            lo_out, hi_out = math.degrees(lo), math.degrees(hi)
        else:
            lo_out, hi_out = lo, hi
        lines.extend(
            [
                f'        def {j_prim} "{j.name}" (',
                f'            prepend apiSchemas = ["PhysicsDriveAPI:{drive_token}"]',
                "        )",
                "        {",
                f'            rel physics:body0 = </{prim_root}/Links/{rec.parent}>',
                f'            rel physics:body1 = </{prim_root}/Links/{rec.name}>',
                f'            uniform token physics:axis = "{ax_letter}"',
            ]
        )
        if j.joint_type != "continuous":
            lines.append(f"            float physics:lowerLimit = {lo_out:.6g}")
            lines.append(f"            float physics:upperLimit = {hi_out:.6g}")
        lines.extend(
            [
                f"            float drive:{drive_token}:physics:stiffness = {j.kp:.6g}",
                f"            float drive:{drive_token}:physics:damping = {j.kd:.6g}",
                f"            float drive:{drive_token}:physics:maxForce = {j.effort_limit_si:.6g}",
                "        }",
            ]
        )
    lines.append("    }")
    lines.append("}")
    return "\n".join(lines) + "\n"


def _emit_srdf(spec: EmbodimentSpecV2, excludes: list[tuple[str, str]]) -> str:
    """Emit MoveIt-compatible SRDF with semantic planning groups, stow state, and collision matrix."""
    robot = ET.Element("robot", {"name": spec.embodiment_id.replace("-", "_")})

    for grp, entry in spec.dof_partitions.groups.items():
        grp_el = ET.SubElement(robot, "group", {"name": grp.value})
        for jname in entry.joints:
            ET.SubElement(grp_el, "joint", {"name": jname})

    # Whole-body group
    all_grp = ET.SubElement(robot, "group", {"name": "whole_body"})
    for grp in spec.dof_partitions.groups:
        ET.SubElement(all_grp, "group", {"name": grp.value})

    # Named states: stow & default
    for state_name, posture in (
        ("stow", spec.kinematics.stow_posture_rad),
        ("default", spec.kinematics.default_posture_rad),
    ):
        st_el = ET.SubElement(robot, "group_state", {"name": state_name, "group": "whole_body"})
        for jname, qval in sorted(posture.items()):
            ET.SubElement(st_el, "joint", {"name": jname, "value": f"{float(qval):.6g}"})

    # End effectors
    for side, arm in spec.arms.items():
        if side in spec.end_effectors:
            grp_name = DoFGroup.LEFT_GRIPPER.value if side == "left" else DoFGroup.RIGHT_GRIPPER.value
            arm_grp = DoFGroup.LEFT_ARM.value if side == "left" else DoFGroup.RIGHT_ARM.value
            ET.SubElement(
                robot,
                "end_effector",
                {
                    "name": f"{side}_ee",
                    "parent_link": arm.joints[-1].link_name,
                    "group": grp_name,
                    "parent_group": arm_grp,
                },
            )

    for b1, b2 in excludes:
        ET.SubElement(
            robot,
            "disable_collisions",
            {"link1": b1, "link2": b2, "reason": "Adjacent"},
        )

    _indent_xml(robot)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(robot, encoding="unicode") + "\n"


def _emit_joint_map(spec: EmbodimentSpecV2) -> dict[str, Any]:
    declared = spec.all_joints()
    canonical_order = [j.name for _, j in declared]
    joints_dict: dict[str, Any] = {}
    for idx, (grp, j) in enumerate(declared):
        prim_root = spec.embodiment_id.replace("-", "_")
        joints_dict[j.name] = {
            "canonical_index": idx,
            "dof_group": grp.value,
            "joint_type": {"hinge": "revolute", "slide": "prismatic", "continuous": "continuous"}[j.joint_type],
            "axis_local": list(j.axis),
            "limits_si": list(j.limits_si),
            "velocity_limit_si": j.velocity_limit_si,
            "torque_limit_si": j.effort_limit_si,
            "default_pos_si": j.default_pos_si,
            "engines": {
                "nerv_mujoco": {
                    "joint_name": j.name,
                    "actuator_name": f"act_{j.name}",
                    "sign": 1,
                    "zero_offset_si": 0.0,
                    "drive_mode": j.drive_mode.value,
                    "kp": j.kp,
                    "kd": j.kd,
                    "tau_max": j.effort_limit_si,
                    "armature": j.armature,
                    "frictionloss": j.frictionloss,
                },
                "maniskill3_sapien": {
                    "joint_name": j.name,
                    "sign": 1,
                    "zero_offset_si": 0.0,
                    "drive_mode": DriveMode.SAPIEN_PD.value,
                    "kp": j.kp,
                    "kd": j.kd,
                    "tau_max": j.effort_limit_si,
                },
                "omnigibson_physx": {
                    "joint_name": j.name,
                    "prim_path": f"/{prim_root}/Joints/{j.name}",
                    "sign": 1,
                    "zero_offset_si": 0.0,
                    "drive_mode": DriveMode.PHYSX_DRIVE.value,
                    "kp": j.kp,
                    "kd": j.kd,
                    "tau_max": j.effort_limit_si,
                },
            },
        }
    result: dict[str, Any] = {
        "schema_version": 2,
        "embodiment_id": spec.embodiment_id,
        "canonical_order": canonical_order,
        "joint_count": len(canonical_order),
        "joints": joints_dict,
    }
    if spec.upstream_ingest is not None and spec.upstream_ingest.passive_mimic_joints:
        result["passive_mimic_joints"] = dict(spec.upstream_ingest.passive_mimic_joints)
    return result


def _emit_camera_rig(spec: EmbodimentSpecV2) -> dict[str, Any]:
    t_conv = opengl_to_opencv_extrinsics().tolist()
    cam_entries: list[dict[str, Any]] = []
    for cam in spec.cameras:
        w, h = cam.resolution_px
        fy = 0.5 * h / math.tan(math.radians(cam.fovy_deg) * 0.5)
        fx = fy
        cx = (w - 1) * 0.5
        cy = (h - 1) * 0.5
        t_rub = _pose_to_matrix(cam.pos_m, cam.quat_wxyz)
        t_rdf = opengl_to_opencv_extrinsics(t_rub)
        mcap_topics = [
            f"/sensor/camera/{cam.stream_key}/video",
            f"/sensor/camera/{cam.stream_key}/info",
        ]
        if cam.has_hardware_depth:
            mcap_topics.insert(1, f"/sensor/camera/{cam.stream_key}/depth")
        cam_entries.append(
            {
                "sensor_id": cam.sensor_id,
                "stream_key": cam.stream_key,
                "mjcf_camera": cam.mjcf_camera,
                "parent_link": cam.parent_link,
                "is_articulated_mount": cam.is_articulated_mount,
                "optical_frame": cam.optical_frame.value,
                "native_sim_optical_frame": cam.native_sim_optical_frame.value,
                "resolution_px": [w, h],
                "fps": cam.fps,
                "fovy_deg": cam.fovy_deg,
                "intrinsics_px": {
                    "fx": round(fx, 4),
                    "fy": round(fy, 4),
                    "cx": round(cx, 4),
                    "cy": round(cy, 4),
                },
                "T_parent_from_camera_rub": {
                    "pos_m": list(cam.pos_m),
                    "quat_wxyz": list(cam.quat_wxyz),
                    "matrix_4x4": np.round(t_rub, 6).tolist(),
                },
                "T_parent_from_camera_rdf": {
                    "matrix_4x4": np.round(t_rdf, 6).tolist(),
                },
                "has_hardware_depth": cam.has_hardware_depth,
                "sensor_bundle_has_depth": cam.has_hardware_depth,
                "depth_range_m": list(cam.depth_range_m) if cam.depth_range_m is not None else None,
                "mcap_topics": mcap_topics,
            }
        )
    return {
        "schema_version": 2,
        "embodiment_id": spec.embodiment_id,
        "base_frame": spec.conventions.base_frame,
        "native_sim_optical_frame": "opengl_rub",
        "export_optical_frame": "opencv_rdf",
        "T_opencv_rdf_from_opengl_rub": t_conv,
        "cameras": cam_entries,
    }


def compute_reachability_profile(spec: EmbodimentSpecV2, mjcf_path: Path) -> dict[str, Any]:
    """Compute true forward-kinematics workspace bounds & doorway clearance on compiled ``model.xml``."""
    model = mujoco.MjModel.from_xml_path(str(mjcf_path))
    data = mujoco.MjData(model)

    # Identify active arm & torso joint indices for deterministic Monte-Carlo FK sweep
    torso_jnames = [j.name for j in spec.torso.joints]
    arm_jnames = {side: [j.name for j in arm.joints] for side, arm in spec.arms.items()}
    site_ids = {
        side: mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_SITE, arm.ee_site_name)
        for side, arm in spec.arms.items()
    }
    root_id = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, spec.base.root_link_name)

    def _set_joint(jname: str, val: float) -> None:
        jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, jname)
        if jid >= 0:
            data.qpos[model.jnt_qposadr[jid]] = val

    def _reset_default() -> None:
        mujoco.mj_resetData(model, data)
        if spec.base.floating_base:
            data.qpos[2] = spec.base.start_height_m
            data.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]
        for jname, val in spec.kinematics.default_posture_rad.items():
            _set_joint(jname, val)

    rng = np.random.default_rng(20261220)
    n_samples = spec.kinematics.workspace_samples
    z_samples: list[float] = []
    r_samples: list[float] = []
    forward_x_samples: list[float] = []

    # Include boundary configurations (min/mid/max torso + stretched down/up/forward arms) + random samples
    torso_limits = []
    for jname in torso_jnames:
        jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, jname)
        if jid >= 0:
            if model.jnt_limited[jid]:
                lo, hi = float(model.jnt_range[jid, 0]), float(model.jnt_range[jid, 1])
            else:
                lo, hi = -math.pi, math.pi
            torso_limits.append((jname, lo, hi))

    arm_limits: dict[str, list[tuple[str, float, float]]] = {}
    for side, names in arm_jnames.items():
        lims = []
        for jname in names:
            jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, jname)
            if jid >= 0:
                if model.jnt_limited[jid]:
                    lo, hi = float(model.jnt_range[jid, 0]), float(model.jnt_range[jid, 1])
                else:
                    lo, hi = -math.pi, math.pi
                lims.append((jname, lo, hi))
        arm_limits[side] = lims

    for sample_idx in range(n_samples):
        _reset_default()
        if sample_idx == 0:
            # Lowest torso, arms extended downward
            for jname, lo, _hi in torso_limits:
                _set_joint(jname, lo)
        elif sample_idx == 1:
            # Highest torso, arms extended upward
            for jname, _lo, hi in torso_limits:
                _set_joint(jname, hi)
        else:
            for jname, lo, hi in torso_limits:
                _set_joint(jname, float(rng.uniform(lo, hi)))
            for side, lims in arm_limits.items():
                for jname, lo, hi in lims:
                    _set_joint(jname, float(rng.uniform(lo, hi)))
        mujoco.mj_forward(model, data)
        root_xy = data.xpos[root_id][:2]
        for side, sid in site_ids.items():
            if sid < 0:
                continue
            pos = data.site_xpos[sid]
            if float(pos[2]) < 0.02:
                continue
            z_samples.append(float(pos[2]))
            dx = float(pos[0] - root_xy[0])
            dy = float(pos[1] - root_xy[1])
            r_samples.append(math.hypot(dx, dy))
            if dx >= 0.15:
                forward_x_samples.append(float(pos[2]))

    # Compute standing-only Z bounds (with default torso / standing height)
    standing_z_min = float(min(z_samples)) if z_samples else 0.0
    standing_z_max = float(max(z_samples)) if z_samples else 0.0
    r_max = float(max(r_samples)) if r_samples else 0.0
    fwd_z_min = float(min(forward_x_samples)) if forward_x_samples else standing_z_min
    fwd_z_max = float(max(forward_x_samples)) if forward_x_samples else standing_z_max

    effective_z_min = (
        max(0.05, standing_z_min - spec.kinematics.squat_z_drop_m)
        if spec.kinematics.supports_wbc_squat
        else standing_z_min
    )

    # Doorway clearance metrics (honest physical margins; fixed-base cells cannot traverse doorways)
    is_mobile = spec.base.kinematic_class != "fixed_base"
    base_width_m = spec.base.width_m
    effective_width_m = max(base_width_m, spec.clearance_envelope.swept_width_m)
    bath_door_m = 0.72
    std_door_m = 0.80
    bath_margin_side_mm = round(((bath_door_m - effective_width_m) * 0.5) * 1000.0, 2)
    std_margin_side_mm = round(((std_door_m - effective_width_m) * 0.5) * 1000.0, 2)
    clears_bath_door = is_mobile and (bath_margin_side_mm >= 35.0)
    clears_std_door = is_mobile and (std_margin_side_mm >= 35.0)
    narrow_door_warning = clears_bath_door and (bath_margin_side_mm < 80.0)

    # Honest normal-apt T01-T10 task coverage map
    max_arm_payload = max((arm.rated_payload_kg for arm in spec.arms.values()), default=0.0)
    task_map: dict[str, dict[str, Any]] = {}
    standing_pass_count = 0
    total_capable_count = 0
    wbc_squat_count = 0

    for t in NORMAL_APT_TASK_SPECS:
        tid = t["task_id"]
        req_z_lo = t["required_z_min_m"]
        req_z_hi = t["required_z_max_m"]
        needs_narrow = t["requires_0p72m_door"]
        req_payload = t["required_payload_kg"]

        door_ok = (not needs_narrow) or clears_bath_door
        payload_ok = max_arm_payload >= req_payload
        # Note: for T10_toilet_scrub, 0.385 m brush handle extension allows gripping top handle at >= 0.38 m
        standing_z_ok = (standing_z_min <= req_z_lo + 0.03) and (standing_z_max >= req_z_hi - 0.03)
        squat_z_ok = (effective_z_min <= req_z_lo + 0.03) and (standing_z_max >= req_z_hi - 0.03)

        if not is_mobile:
            status = "infeasible_fixed_base"
            reason = (
                "Fixed tabletop/workcell base cannot perform whole-apartment mobile navigation "
                f"(tabletop FK Z [{standing_z_min:.3f}, {standing_z_max:.3f}] m)"
            )
        elif not door_ok:
            status = "infeasible_door_blocked"
            reason = (
                f"Base width {effective_width_m:.3f} m leaves only {bath_margin_side_mm:+.1f} mm/side "
                f"in 0.72 m bathroom door (< 35 mm autonomous margin)"
            )
        elif not payload_ok:
            status = "infeasible_payload"
            reason = f"Arm rated payload {max_arm_payload:.2f} kg < task requirement {req_payload:.2f} kg"
        elif standing_z_ok:
            status = "pass"
            reason = (
                f"Standing/lift FK Z [{standing_z_min:.3f}, {standing_z_max:.3f}] m covers "
                f"[{req_z_lo:.2f}, {req_z_hi:.2f}] m"
            )
            standing_pass_count += 1
            total_capable_count += 1
        elif spec.kinematics.supports_wbc_squat and squat_z_ok:
            status = "requires_wbc_squat"
            reason = (
                f"Standing FK Z_min={standing_z_min:.3f} m > {req_z_lo:.2f} m; "
                f"achievable via WBC squat (Z_min_squat={effective_z_min:.3f} m)"
            )
            wbc_squat_count += 1
            total_capable_count += 1
        else:
            status = "infeasible_reach"
            reason = (
                f"FK Z [{effective_z_min:.3f}, {standing_z_max:.3f}] m cannot cover "
                f"[{req_z_lo:.2f}, {req_z_hi:.2f}] m"
            )

        task_map[tid] = {
            "name": t["name"],
            "status": status,
            "required_z_range_m": [req_z_lo, req_z_hi],
            "requires_0p72m_door": needs_narrow,
            "reason": reason,
        }

    return {
        "schema_version": 2,
        "embodiment_id": spec.embodiment_id,
        "fk_samples": n_samples,
        "workspace_bounds_m": {
            "ee_z_min_m": round(standing_z_min, 4),
            "ee_z_max_m": round(standing_z_max, 4),
            "ee_z_min_with_wbc_squat_m": round(effective_z_min, 4),
            "ee_forward_z_min_m": round(fwd_z_min, 4),
            "ee_forward_z_max_m": round(fwd_z_max, 4),
            "ee_r_max_m": round(r_max, 4),
        },
        "doorway_clearance": {
            "base_width_m": base_width_m,
            "effective_swept_width_m": effective_width_m,
            "stowed_arm_max_width_m": spec.clearance_envelope.stowed_arm_max_width_m,
            "standard_door_0p80m_margin_per_side_mm": std_margin_side_mm,
            "bathroom_door_0p72m_margin_per_side_mm": bath_margin_side_mm,
            "clears_0p80m_standard_door": clears_std_door,
            "clears_0p72m_bathroom_door": clears_bath_door,
            "narrow_door_warning": narrow_door_warning,
            "mobile_capable": is_mobile,
        },
        "normal_apt_summary": {
            "standing_pass_count": standing_pass_count,
            "wbc_squat_pass_count": wbc_squat_count,
            "total_capable_count": total_capable_count,
            "total_tasks": len(NORMAL_APT_TASK_SPECS),
            "coverage_label": (
                f"{standing_pass_count}/{len(NORMAL_APT_TASK_SPECS)} standing + "
                f"{wbc_squat_count} WBC squat"
                if wbc_squat_count > 0
                else f"{standing_pass_count}/{len(NORMAL_APT_TASK_SPECS)}"
            ),
        },
        "normal_apt_tasks": task_map,
    }


def project_body_yaml(spec: EmbodimentSpecV2, compiled_dir_rel: str = "compiled") -> dict[str, Any]:
    """Project an ``EmbodimentSpecV2`` into a NERV ``BodySpec``-compatible ``body.yaml`` dict."""
    sensors = [
        {
            "name": cam.sensor_id,
            "camera": cam.mjcf_camera,
            "description": f"{cam.stream_key} ({cam.resolution_px[0]}x{cam.resolution_px[1]}, "
            f"{'RGB-D' if cam.has_hardware_depth else 'RGB'})",
            "width": cam.resolution_px[0],
            "height": cam.resolution_px[1],
        }
        for cam in spec.cameras
    ]
    if spec.head_sensor_slot.lidar_3d is not None:
        sensors.append(
            {
                "name": spec.head_sensor_slot.lidar_3d.sensor_id,
                "description": f"3D LiDAR ({spec.head_sensor_slot.lidar_3d.channels}-channel)",
            }
        )
    sensors.append({"name": spec.head_sensor_slot.imu.sensor_id, "description": "6-axis IMU"})
    for side in ("left", "right"):
        if side in spec.arms and spec.arms[side].wrist_ft_sensor is not None:
            ft = spec.arms[side].wrist_ft_sensor
            sensors.append(
                {
                    "name": ft.sensor_id,
                    "description": (
                        f"6-axis wrist F/T ({ft.rate_hz:.0f} Hz, "
                        f"{ft.max_force_n:.0f} N / {ft.max_torque_nm:.0f} N*m)"
                    ),
                }
            )

    actions = [
        {
            "name": "move_whole_body",
            "kind": "skill",
            "modes": ["sim"],
            "description": "Execute coordinated whole-body DoF-leased motion via NERV 2.0 kernel arbiter.",
        },
        {
            "name": "stow_arms",
            "kind": "primitive",
            "modes": ["sim"],
            "description": "Move manipulators into verified narrow-doorway stow posture.",
        },
    ]

    return {
        "name": spec.embodiment_id,
        "family": spec.family,
        "label": spec.label,
        "version": spec.version,
        "tagline": spec.tagline or spec.label,
        "tagline_zh": spec.tagline_zh or spec.label_zh or spec.label,
        "description": spec.description or spec.label,
        "description_zh": spec.description_zh or spec.label_zh or spec.label,
        "actions": actions,
        "sensors": sensors,
        "skills": {},
        "actuators": {
            "start_height": spec.base.start_height_m,
            "embodiment_spec_v2": "embodiment.yaml",
            "compiled_bundle_dir": compiled_dir_rel,
            "kinematic_class": spec.base.kinematic_class,
            "always_on_groups": [g.value for g in spec.dof_partitions.always_on_groups],
        },
        "locomotion": {
            "max_linear_x_m_s": spec.base.max_linear_x_m_s,
            "max_linear_y_m_s": spec.base.max_linear_y_m_s,
            "max_angular_z_rad_s": spec.base.max_angular_z_rad_s,
        },
        "buses": {
            "sim": {
                "enabled": True,
                "kind": "kernel",
                "provider": "kernel",
                "verified": True,
                "settings": {
                    "protocol_version": "3.3",
                    "embodiment_id": spec.embodiment_id,
                },
            },
            "real": {
                "enabled": False,
                "kind": "vendor_sdk",
                "provider": "kernel",
                "verified": False,
                "settings": {},
            },
        },
    }


def _stage_per_mesh_assets(
    spec: EmbodimentSpecV2,
    source_yaml_path: Path | str | None,
    out: Path,
    *,
    target_pool: TargetPool,
) -> dict[str, tuple[str, str | None]]:
    """Fail-closed validation and staging of declared ``per_mesh_licenses`` files.

    Rejects missing files, absolute paths, ``..`` traversal, any un-resolved symlink
    segment (directory or leaf), escapes outside ``source_yaml_path.parent``, and
    duplicate target basenames.
    """
    staged: dict[str, tuple[str, str | None]] = {}
    seen_basenames: set[str] = set()
    src_dir: Path | None = None

    if source_yaml_path is not None:
        raw_yaml = Path(source_yaml_path)
        if raw_yaml.is_symlink():
            raise LicenseViolationError(
                [f"source_yaml_path cannot be a symlink: {raw_yaml}"],
                target_pool=target_pool,
            )
        src_dir = raw_yaml.resolve().parent

    for mesh_rec in spec.provenance.per_mesh_licenses:
        if mesh_rec.file_path is None:
            continue
        raw_path_str = mesh_rec.file_path.strip()
        if not raw_path_str:
            raise LicenseViolationError(
                [f"per_mesh_licenses {mesh_rec.mesh_id!r} declared empty file_path"],
                target_pool=target_pool,
            )
        if src_dir is None:
            raise LicenseViolationError(
                [
                    f"per_mesh_licenses {mesh_rec.mesh_id!r} declares file_path={raw_path_str!r} "
                    "but source_yaml_path was not supplied for on-disk staging"
                ],
                target_pool=target_pool,
            )

        rel_raw = Path(raw_path_str)
        if rel_raw.is_absolute():
            raise LicenseViolationError(
                [f"per_mesh_licenses {mesh_rec.mesh_id!r} absolute file_path is forbidden: {raw_path_str!r}"],
                target_pool=target_pool,
            )
        if ".." in rel_raw.parts:
            raise LicenseViolationError(
                [f"per_mesh_licenses {mesh_rec.mesh_id!r} traversal ('..') escapes embodiment dir: {raw_path_str!r}"],
                target_pool=target_pool,
            )

        # Inspect every path segment BEFORE calling .resolve() so symlinks cannot be bypassed
        cur = src_dir
        for part in rel_raw.parts:
            cur = cur / part
            if cur.is_symlink():
                raise LicenseViolationError(
                    [f"per_mesh_licenses {mesh_rec.mesh_id!r} contains forbidden symlink segment: {raw_path_str!r}"],
                    target_pool=target_pool,
                )

        if not cur.exists() or not cur.is_file():
            raise LicenseViolationError(
                [f"per_mesh_licenses {mesh_rec.mesh_id!r} missing declared mesh file: {raw_path_str!r}"],
                target_pool=target_pool,
            )

        resolved = cur.resolve()
        try:
            resolved.relative_to(src_dir)
        except ValueError as exc:
            raise LicenseViolationError(
                [f"per_mesh_licenses {mesh_rec.mesh_id!r} resolved file escapes embodiment dir: {raw_path_str!r}"],
                target_pool=target_pool,
            ) from exc

        if resolved.name in seen_basenames:
            raise LicenseViolationError(
                [f"per_mesh_licenses {mesh_rec.mesh_id!r} duplicate mesh filename collision: {resolved.name!r}"],
                target_pool=target_pool,
            )
        seen_basenames.add(resolved.name)

        meshes_dir = out / "meshes"
        if meshes_dir.is_symlink():
            raise LicenseViolationError(
                [f"Refusing to stage meshes into symlinked output directory: {meshes_dir}"],
                target_pool=target_pool,
            )
        meshes_dir.mkdir(parents=True, exist_ok=True)
        staged_mesh = meshes_dir / resolved.name
        if staged_mesh.is_symlink():
            raise LicenseViolationError(
                [f"Refusing to overwrite symlinked staged mesh: {staged_mesh}"],
                target_pool=target_pool,
            )
        staged_mesh.write_bytes(resolved.read_bytes())
        staged[mesh_rec.mesh_id] = (f"meshes/{resolved.name}", mesh_rec.attach_link)

    return staged


def _resolve_safe_source_file(
    src_dir: Path | None,
    rel_path_str: str,
    label: str,
    *,
    target_pool: TargetPool,
) -> Path:
    """Fail-closed relative path resolution within ``src_dir`` (zero symlinks or escapes)."""
    raw_str = rel_path_str.strip()
    if not raw_str:
        raise LicenseViolationError([f"{label} declared empty path"], target_pool=target_pool)
    if src_dir is None:
        raise LicenseViolationError(
            [f"{label} declares path={raw_str!r} but source_yaml_path was not supplied"],
            target_pool=target_pool,
        )
    rel_raw = Path(raw_str)
    if rel_raw.is_absolute() or ".." in rel_raw.parts:
        raise LicenseViolationError(
            [f"{label} path escapes embodiment directory: {raw_str!r}"],
            target_pool=target_pool,
        )
    cur = src_dir
    for part in rel_raw.parts:
        cur = cur / part
        if cur.is_symlink():
            raise LicenseViolationError(
                [f"{label} contains forbidden symlink segment: {raw_str!r}"],
                target_pool=target_pool,
            )
    if not cur.exists() or not cur.is_file():
        raise LicenseViolationError(
            [f"{label} missing file: {raw_str!r}"],
            target_pool=target_pool,
        )
    resolved = cur.resolve()
    try:
        resolved.relative_to(src_dir)
    except ValueError as exc:
        raise LicenseViolationError(
            [f"{label} resolved file escapes embodiment directory: {raw_str!r}"],
            target_pool=target_pool,
        ) from exc
    return resolved


def _ingest_upstream_mjcf(
    spec: EmbodimentSpecV2,
    mjcf_src: Path,
) -> tuple[str, list[tuple[str, str]]]:
    """Normalize an official upstream vendor MJCF to NERV ray-mask, site, camera, and actuator contracts."""
    root_el = ET.parse(mjcf_src).getroot()
    root_el.attrib["model"] = spec.embodiment_id.replace("-", "_")

    # Strip any top-level <option> overrides (world scene owns solver/timestep/gravity)
    for opt in list(root_el.findall("option")):
        root_el.remove(opt)

    # Ensure <compiler angle="radian" autolimits="true"/>
    comp = root_el.find("compiler")
    if comp is None:
        comp = ET.Element("compiler")
        root_el.insert(0, comp)
    comp.attrib["angle"] = "radian"
    comp.attrib.setdefault("autolimits", "true")

    # Normalize mesh & texture file paths to clean relative `meshes/<name>`
    asset_el = root_el.find("asset")
    if asset_el is not None:
        for tag in ("mesh", "texture"):
            for elem in asset_el.findall(tag):
                fattr = elem.attrib.get("file", "")
                if fattr and not fattr.startswith("meshes/"):
                    elem.attrib["file"] = f"meshes/{Path(fattr).name}"

    # Build lookup of bodies by name and normalize geoms & sites
    bodies_by_name: dict[str, ET.Element] = {}
    existing_sites: set[str] = set()
    existing_cams: set[str] = set()
    worldbody = root_el.find("worldbody")
    if worldbody is None:
        raise ValueError(f"Upstream MJCF missing <worldbody>: {mjcf_src}")

    def _walk_body(body_el: ET.Element) -> None:
        bname = body_el.attrib.get("name", "")
        if bname:
            bodies_by_name[bname] = body_el
        for child in list(body_el):
            if child.tag == "body":
                _walk_body(child)
            elif child.tag == "site":
                child.attrib["group"] = "5"
                sname = child.attrib.get("name", "")
                if sname:
                    existing_sites.add(sname)
            elif child.tag == "camera":
                cname = child.attrib.get("name", "")
                if cname:
                    existing_cams.add(cname)
            elif child.tag == "geom":
                gcls = child.attrib.get("class", "")
                grp = child.attrib.get("group")
                is_visual = (
                    "visual" in gcls.lower()
                    or grp == "2"
                    or (child.attrib.get("contype") == "0" and child.attrib.get("conaffinity") == "0")
                )
                if is_visual:
                    child.attrib["group"] = "2"
                    child.attrib["contype"] = "0"
                    child.attrib["conaffinity"] = "0"
                else:
                    child.attrib["group"] = "3"
                    if "rgba" not in child.attrib:
                        child.attrib["rgba"] = "0.25 0.55 0.85 0.45"
                    else:
                        parts = [float(x) for x in child.attrib["rgba"].split()]
                        if len(parts) == 4 and (parts[3] < 0.35 or parts[3] > 0.65):
                            child.attrib["rgba"] = f"{parts[0]:.4g} {parts[1]:.4g} {parts[2]:.4g} 0.45"
                    if "solref" not in child.attrib:
                        child.attrib["solref"] = "0.01 1"

    for b in worldbody.findall("body"):
        _walk_body(b)

    # Inject required NERV sites if not already authored in upstream MJCF
    def _ensure_site(parent_link: str, site_name: str, pos: tuple[float, float, float]) -> None:
        if site_name in existing_sites:
            return
        parent_el = bodies_by_name.get(parent_link)
        if parent_el is None:
            raise ValueError(
                f"Cannot attach required site {site_name!r}: link {parent_link!r} not found in {mjcf_src}"
            )
        ET.SubElement(
            parent_el,
            "site",
            {
                "name": site_name,
                "pos": _fmt_vec(pos),
                "group": "5",
                "size": "0.012",
                "rgba": "0.95 0.25 0.20 0.85",
            },
        )
        existing_sites.add(site_name)

    _ensure_site(spec.base.root_link_name, "baseframe", (0.0, 0.0, 0.0))
    _ensure_site(spec.head_sensor_slot.imu.parent_link, "imu_site", spec.head_sensor_slot.imu.pos_m)
    if spec.head_sensor_slot.lidar_3d is not None:
        lidar = spec.head_sensor_slot.lidar_3d
        _ensure_site(lidar.parent_link, "lidar_3d_site", lidar.pos_m)
    for side in ("left", "right"):
        if side in spec.arms:
            arm = spec.arms[side]
            tip_link = arm.joints[-1].link_name
            _ensure_site(tip_link, arm.ee_site_name, arm.ee_site_offset_m)
            if arm.wrist_ft_sensor is not None:
                _ensure_site(tip_link, arm.wrist_ft_sensor.site_name, arm.wrist_ft_sensor.pos_m)

    # Inject required cameras if not already authored in upstream MJCF
    for cam in spec.cameras:
        if cam.mjcf_camera in existing_cams:
            continue
        parent_el = bodies_by_name.get(cam.parent_link)
        if parent_el is None:
            raise ValueError(
                f"Cannot attach camera {cam.mjcf_camera!r}: link {cam.parent_link!r} not found in {mjcf_src}"
            )
        ET.SubElement(
            parent_el,
            "camera",
            {
                "name": cam.mjcf_camera,
                "pos": _fmt_vec(cam.pos_m),
                "quat": _fmt_vec(cam.quat_wxyz),
                "fovy": f"{cam.fovy_deg:.4g}",
            },
        )
        existing_cams.add(cam.mjcf_camera)

    # Ensure canonical actuators (`act_<joint_name>`) for every declared DoF
    actuator_el = root_el.find("actuator")
    if actuator_el is None:
        actuator_el = ET.SubElement(root_el, "actuator")
    existing_act_names = {a.attrib.get("name", "") for a in actuator_el}
    for _, j in spec.all_joints():
        act_name = f"act_{j.name}"
        if act_name in existing_act_names:
            continue
        lo, hi = j.limits_si
        if j.drive_mode == DriveMode.VELOCITY_WHEEL:
            ET.SubElement(
                actuator_el,
                "velocity",
                {
                    "name": act_name,
                    "joint": j.name,
                    "kv": f"{max(j.kd, 2.0):.6g}",
                    "ctrlrange": f"{-j.velocity_limit_si:.6g} {j.velocity_limit_si:.6g}",
                    "forcerange": f"{-j.effort_limit_si:.6g} {j.effort_limit_si:.6g}",
                },
            )
        elif j.drive_mode == DriveMode.EXPLICIT:
            ET.SubElement(
                actuator_el,
                "motor",
                {
                    "name": act_name,
                    "joint": j.name,
                    "ctrlrange": f"{-j.effort_limit_si:.6g} {j.effort_limit_si:.6g}",
                    "forcerange": f"{-j.effort_limit_si:.6g} {j.effort_limit_si:.6g}",
                },
            )
        else:
            ET.SubElement(
                actuator_el,
                "position",
                {
                    "name": act_name,
                    "joint": j.name,
                    "kp": f"{j.kp:.6g}",
                    "kv": f"{j.kd:.6g}",
                    "ctrlrange": f"{lo:.6g} {hi:.6g}",
                    "forcerange": f"{-j.effort_limit_si:.6g} {j.effort_limit_si:.6g}",
                },
            )
        existing_act_names.add(act_name)

    # Ensure IMU & optional 6-axis wrist F/T sensors
    cls_name = spec.embodiment_id.replace("-", "_")
    sensor_el = root_el.find("sensor")
    if sensor_el is None:
        sensor_el = ET.SubElement(root_el, "sensor")
    existing_sensors = {s.attrib.get("name", "") for s in sensor_el}
    if f"{cls_name}_imu_gyro" not in existing_sensors:
        ET.SubElement(sensor_el, "gyro", {"name": f"{cls_name}_imu_gyro", "site": "imu_site"})
    if f"{cls_name}_imu_acc" not in existing_sensors:
        ET.SubElement(sensor_el, "accelerometer", {"name": f"{cls_name}_imu_acc", "site": "imu_site"})
    for side in ("left", "right"):
        if side in spec.arms and spec.arms[side].wrist_ft_sensor is not None:
            ft = spec.arms[side].wrist_ft_sensor
            if f"{cls_name}_{side}_wrist_force" not in existing_sensors:
                ET.SubElement(
                    sensor_el,
                    "force",
                    {"name": f"{cls_name}_{side}_wrist_force", "site": ft.site_name},
                )
            if f"{cls_name}_{side}_wrist_torque" not in existing_sensors:
                ET.SubElement(
                    sensor_el,
                    "torque",
                    {"name": f"{cls_name}_{side}_wrist_torque", "site": ft.site_name},
                )

    excludes: list[tuple[str, str]] = []
    contact_el = root_el.find("contact")
    if contact_el is not None:
        for exc in contact_el.findall("exclude"):
            b1 = exc.attrib.get("body1", "")
            b2 = exc.attrib.get("body2", "")
            if b1 and b2:
                excludes.append((b1, b2))
    excludes = sorted({(min(a, b), max(a, b)) for a, b in excludes if a != b})

    _indent_xml(root_el)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root_el, encoding="unicode") + "\n", excludes


def _ingest_upstream_urdf(spec: EmbodimentSpecV2, urdf_src: Path) -> str:
    """Normalize an official upstream vendor URDF so all mesh paths resolve cleanly under `meshes/`."""
    robot = ET.parse(urdf_src).getroot()
    robot.attrib["name"] = spec.embodiment_id.replace("-", "_")
    for mesh_el in robot.findall(".//mesh"):
        fname = mesh_el.attrib.get("filename", "")
        if fname and not fname.startswith("meshes/"):
            mesh_el.attrib["filename"] = f"meshes/{Path(fname).name}"
    _indent_xml(robot)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(robot, encoding="unicode") + "\n"


def compile_embodiment(
    spec_or_path: EmbodimentSpecV2 | Path | str,
    output_dir: Path | str,
    *,
    source_yaml_path: Path | str | None = None,
    license_path: Path | str | None = None,
    target_pool: TargetPool = "commercial_clean",
    emit_body_yaml: bool = False,
    use_real_usd: bool | None = None,
) -> CompiledBundle:
    """Compile an ``EmbodimentSpecV2`` into the deterministic 9-file bundle and audit provenance."""
    if isinstance(spec_or_path, (Path, str)):
        raw_yaml = Path(spec_or_path)
        spec = load_embodiment_spec(raw_yaml)
        src_yaml = raw_yaml.resolve()
        if source_yaml_path is None:
            source_yaml_path = src_yaml
        if license_path is None and (src_yaml.parent / spec.provenance.license_file).is_file():
            license_path = src_yaml.parent / spec.provenance.license_file
    else:
        spec = spec_or_path

    # Pre-compile provenance check via frozen LicenseFirewall
    spec.audit_provenance(target_pool=target_pool, verify_files=False)

    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    # Fail-closed staging of per_mesh_licenses assets BEFORE emitting MJCF so model.xml can bind them
    staged_meshes = _stage_per_mesh_assets(spec, source_yaml_path, out, target_pool=target_pool)

    files: dict[str, Path] = {}
    if spec.upstream_ingest is not None:
        src_dir = Path(source_yaml_path).resolve().parent if source_yaml_path is not None else None
        if not spec.upstream_ingest.mjcf_source or not spec.upstream_ingest.urdf_source:
            raise ValueError(
                f"{spec.embodiment_id}: upstream_ingest requires both mjcf_source and urdf_source"
            )
        mjcf_src = _resolve_safe_source_file(
            src_dir, spec.upstream_ingest.mjcf_source, "upstream_ingest.mjcf_source", target_pool=target_pool
        )
        urdf_src = _resolve_safe_source_file(
            src_dir, spec.upstream_ingest.urdf_source, "upstream_ingest.urdf_source", target_pool=target_pool
        )
        mjcf_xml, excludes = _ingest_upstream_mjcf(spec, mjcf_src)
        urdf_xml = _ingest_upstream_urdf(spec, urdf_src)
        srdf_xml = _emit_srdf(spec, excludes)

        for fname, content in (
            ("model.xml", mjcf_xml),
            ("model.urdf", urdf_xml),
            ("model.srdf", srdf_xml),
        ):
            fpath = out / fname
            fpath.write_text(content, encoding="utf-8")
            files[fname] = fpath

        # Compile genuine OpenUSD (`model.usd`) via mujoco-usd-converter
        usd_path = out / "model.usd"
        export_mjcf_to_openusd(
            files["model.xml"],
            usd_path,
            model_name=spec.embodiment_id.replace("-", "_"),
        )
        files["model.usd"] = usd_path
    else:
        links, sites_by_link, excludes = _build_kinematic_graph(spec)

        # 1-4: Geometry & kinematic models
        mjcf_xml = _emit_mjcf(spec, links, sites_by_link, excludes, staged_meshes=staged_meshes)
        urdf_xml = _emit_urdf(spec, links)
        srdf_xml = _emit_srdf(spec, excludes)

        for fname, content in (
            ("model.xml", mjcf_xml),
            ("model.urdf", urdf_xml),
            ("model.srdf", srdf_xml),
        ):
            fpath = out / fname
            fpath.write_text(content, encoding="utf-8")
            files[fname] = fpath

        usd_path = out / "model.usd"
        if use_real_usd:
            export_mjcf_to_openusd(
                files["model.xml"],
                usd_path,
                model_name=spec.embodiment_id.replace("-", "_"),
            )
        else:
            usd_path.write_text(_emit_usd(spec, links), encoding="utf-8")
        files["model.usd"] = usd_path

    # Verify MJCF compiles cleanly right away and compute real FK reachability profile
    reachability = compute_reachability_profile(spec, files["model.xml"])

    # 5-8: Machine-readable sidecars
    joint_map = _emit_joint_map(spec)
    camera_rig = _emit_camera_rig(spec)
    dof_partitions = spec.dof_partitions.model_dump(mode="json")

    for fname, payload in (
        ("joint_map.json", joint_map),
        ("camera_rig.json", camera_rig),
        ("dof_partitions.json", dof_partitions),
        ("reachability_profile.json", reachability),
    ):
        fpath = out / fname
        fpath.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")
        files[fname] = fpath

    # 9: provenance.json audited with LicenseFirewall over every emitted file & staged mesh
    records: list[ProvenanceAssetRecord] = []
    for fname in BUNDLE_FILENAMES:
        if fname == "provenance.json":
            continue
        fpath = files[fname]
        records.append(
            ProvenanceAssetRecord(
                asset_id=f"{spec.embodiment_id}:{fname}",
                layer="robot",
                source=spec.provenance.upstream_sources[0].name,
                spdx_license=spec.provenance.spdx_license,
                sha256=_sha256_file(fpath),
                file_path=fname,
                upstream_url=spec.provenance.upstream_sources[0].repo,
            )
        )
    for mesh_rec in spec.provenance.per_mesh_licenses:
        staged_entry = staged_meshes.get(mesh_rec.mesh_id)
        staged_rel = staged_entry[0] if staged_entry is not None else None
        records.append(
            ProvenanceAssetRecord(
                asset_id=f"{spec.embodiment_id}:mesh:{mesh_rec.mesh_id}",
                layer="robot",
                source=mesh_rec.source,
                spdx_license=mesh_rec.spdx_license,
                sha256=mesh_rec.sha256,
                file_path=staged_rel,
                upstream_url=mesh_rec.upstream_url,
                notes=mesh_rec.audited_by,
            )
        )

    audit_report = LicenseFirewall.audit_manifest(
        records,
        target_pool=target_pool,
        base_dir=out,
        verify_files=True,
    )

    provenance_doc: dict[str, Any] = {
        "schema_version": 2,
        "embodiment_id": spec.embodiment_id,
        "spdx_license": spec.provenance.spdx_license,
        "license_tier": spec.provenance.license_tier,
        "target_pool": target_pool,
        "firewall_audit": audit_report.model_dump(mode="json"),
        "source_yaml_sha256": _sha256_file(Path(source_yaml_path)) if source_yaml_path and Path(source_yaml_path).is_file() else None,
        "license_file_sha256": _sha256_file(Path(license_path)) if license_path and Path(license_path).is_file() else None,
        "upstream_sources": [u.model_dump(mode="json") for u in spec.provenance.upstream_sources],
        "per_mesh_licenses": [m.model_dump(mode="json") for m in spec.provenance.per_mesh_licenses],
        "records": [r.model_dump(mode="json") for r in records],
    }

    prov_path = out / "provenance.json"
    prov_path.write_text(json.dumps(provenance_doc, indent=2) + "\n", encoding="utf-8")
    files["provenance.json"] = prov_path

    if emit_body_yaml and source_yaml_path is not None:
        src_dir = Path(source_yaml_path).resolve().parent
        rel_compiled = out.relative_to(src_dir).as_posix() if out.is_relative_to(src_dir) else "compiled"
        body_doc = project_body_yaml(spec, compiled_dir_rel=rel_compiled)
        (src_dir / "body.yaml").write_text(
            yaml.safe_dump(body_doc, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )

    return CompiledBundle(
        embodiment_id=spec.embodiment_id,
        output_dir=out,
        files=files,
        reachability_profile=reachability,
        provenance=provenance_doc,
    )


def default_embodiments_root() -> Path:
    """Return the package's bundled commercial-clean ``embodiments/`` directory."""
    return Path(__file__).resolve().parents[2] / "embodiments"


def default_quarantined_embodiments_root() -> Path:
    """Return the package's legally quarantined ``embodiments_quarantined/`` directory (research NC eval only)."""
    return Path(__file__).resolve().parents[2] / "embodiments_quarantined"


def discover_embodiments(
    root: Path | str | None = None,
    *,
    pool: TargetPool = "commercial_clean",
) -> dict[str, dict[str, Any]]:
    """Discover EmbodimentSpec v2 packages filtered by compliance ``pool``.

    - ``pool="commercial_clean"`` (default): scans ONLY ``embodiments/`` (or ``root``) and
      cryptographically filters every candidate through ``LicenseFirewall("commercial_clean")``
      so Tier-3 quarantined or NC-licensed entries can NEVER leak into commercial discovery.
    - ``pool="research_nc_eval_only"``: scans ``embodiments/`` AND ``embodiments_quarantined/``
      (when ``root is None``), tagging quarantined entries with ``quarantined=True``.
    """
    if pool not in ("commercial_clean", "research_nc_eval_only"):
        raise ValueError(f"Unsupported embodiment discovery pool: {pool!r}")

    if root is not None:
        roots = [Path(root).resolve()]
    elif pool == "research_nc_eval_only":
        roots = [default_embodiments_root(), default_quarantined_embodiments_root()]
    else:
        roots = [default_embodiments_root()]

    quarantined_root = default_quarantined_embodiments_root().resolve()
    discovered: dict[str, dict[str, Any]] = {}
    for base in roots:
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            yaml_path = entry / "embodiment.yaml"
            if not entry.is_dir() or not yaml_path.is_file():
                continue
            spec = load_embodiment_spec(yaml_path)
            compiled_dir = entry / "compiled"
            if pool == "commercial_clean":
                if spec.provenance.license_tier != "commercial_clean":
                    continue
                try:
                    spec.audit_provenance(target_pool="commercial_clean", verify_files=False)
                except LicenseViolationError:
                    continue
                # Also fail-closed audit compiled/provenance.json whenever present so poisoned
                # compiled bundles can never slip through commercial_clean discovery.
                prov_path = compiled_dir / "provenance.json"
                if compiled_dir.is_symlink() or prov_path.is_symlink():
                    continue
                if prov_path.is_file():
                    try:
                        prov_doc = json.loads(prov_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if not isinstance(prov_doc, dict):
                        continue
                    if prov_doc.get("license_tier") != "commercial_clean":
                        continue
                    if prov_doc.get("target_pool", "commercial_clean") != "commercial_clean":
                        continue
                    records = prov_doc.get("records")
                    if not isinstance(records, list) or not records:
                        continue
                    try:
                        LicenseFirewall.audit_manifest(
                            records,
                            target_pool="commercial_clean",
                            base_dir=compiled_dir,
                            verify_files=False,
                        )
                    except LicenseViolationError:
                        continue
            bundle_complete = all((compiled_dir / f).is_file() for f in BUNDLE_FILENAMES)
            is_quarantined = (
                spec.provenance.license_tier == "research_nc_eval_only"
                or entry.resolve().is_relative_to(quarantined_root)
            )
            discovered[spec.embodiment_id] = {
                "embodiment_id": spec.embodiment_id,
                "tier": spec.tier,
                "family": spec.family,
                "label": spec.label,
                "spdx_license": spec.provenance.spdx_license,
                "license_tier": spec.provenance.license_tier,
                "quarantined": is_quarantined,
                "dir": entry,
                "embodiment_yaml": yaml_path,
                "body_yaml": entry / "body.yaml" if (entry / "body.yaml").is_file() else None,
                "compiled_dir": compiled_dir,
                "bundle_complete": bundle_complete,
            }
    return discovered
