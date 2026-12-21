"""All 10 automated Embodiment Qualification Gates (G1..G7 + G2b/G2c/G5b) for NERV 2.0.0."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import tempfile
from typing import Any
import xml.etree.ElementTree as ET

import mujoco
import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from nerv_runtime_sdk.dof import DoFPartitionSpec
from nerv_runtime_sdk.license_firewall import (
    LicenseFirewall,
    LicenseViolationError,
    TargetPool,
)

from .compiler import BUNDLE_FILENAMES, compute_reachability_profile
from .spec import EmbodimentSpecV2, load_embodiment_spec
from .usd_export import inspect_openusd_stage

_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_BANNED_UPSTREAM_RE = re.compile(
    r"userguide-galaxea\s*/\s*robot_descriptions|(?<![a-z0-9])ur20(?![a-z0-9])|(?<![a-z0-9])ur8[-_]?long(?![a-z0-9])",
    re.IGNORECASE,
)

LEGACY_SIX_BODIES: frozenset[str] = frozenset(
    {
        "arm-lerobot-so101",
        "drone-kite1",
        "humanoid-unitree-g1",
        "mobile-lekiwi",
        "mobile-manipulator-lekiwi",
        "quadruped-unitree-go2",
    }
)
G1_BODY_YAML_SHA256 = "5bc0f5f750f30b6646176e4037496e79b3b045069ac376159f4edfbaf72d324b"


class GateResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gate_id: str
    passed: bool
    metrics: dict[str, Any] = Field(default_factory=dict)
    failures: list[str] = Field(default_factory=list)


class QualificationReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    embodiment_id: str
    ok: bool
    gates: dict[str, GateResult]


def _single_robot_root(model: mujoco.MjModel) -> tuple[int, list[str]]:
    """Verify exact single actuated body tree invariant (matching mujoco_node.robot_root)."""
    roots: set[int] = set()
    for a in range(model.nu):
        trn = int(model.actuator_trntype[a])
        if trn in (int(mujoco.mjtTrn.mjTRN_JOINT), int(mujoco.mjtTrn.mjTRN_JOINTINPARENT)):
            jid = int(model.actuator_trnid[a, 0])
            roots.add(int(model.body_rootid[model.jnt_bodyid[jid]]))
    if len(roots) != 1:
        return -1, [f"Expected exactly 1 actuated body tree, found {len(roots)}"]
    root_id = next(iter(roots))
    free = [
        j
        for j in range(model.njnt)
        if model.jnt_type[j] == mujoco.mjtJoint.mjJNT_FREE
        and model.body_rootid[model.jnt_bodyid[j]] == root_id
    ]
    if len(free) > 1:
        return root_id, [f"Controlled body tree has {len(free)} free joints (max 1)"]
    return root_id, []


def _compose_on_arena(
    model_xml_path: Path,
    *,
    corridor_width_m: float | None = None,
) -> mujoco.MjModel:
    """Wrap a standalone compiled robot MJCF in a flat floor arena (optionally with narrow doorway walls)."""
    extra_walls = ""
    if corridor_width_m is not None:
        half_gap = corridor_width_m * 0.5
        wall_t = 0.06
        wall_y = half_gap + wall_t * 0.5
        extra_walls = (
            f'    <geom name="door_jamb_left" type="box" pos="0 {wall_y:.6f} 1.05" '
            f'size="0.15 {wall_t * 0.5:.6f} 1.05" group="0" contype="1" conaffinity="1" rgba="0.7 0.7 0.7 1"/>\n'
            f'    <geom name="door_jamb_right" type="box" pos="0 {-wall_y:.6f} 1.05" '
            f'size="0.15 {wall_t * 0.5:.6f} 1.05" group="0" contype="1" conaffinity="1" rgba="0.7 0.7 0.7 1"/>\n'
        )
    wrapper = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<mujoco model="qualify_arena">\n'
        '  <option timestep="0.002" integrator="implicitfast" gravity="0 0 -9.81"/>\n'
        f'  <include file="{model_xml_path.name}"/>\n'
        "  <worldbody>\n"
        '    <geom name="arena_floor" type="plane" pos="0 0 0" size="10 10 0.1" '
        'group="0" friction="1.0 0.005 0.0005" solref="0.01 1"/>\n'
        f"{extra_walls}"
        "  </worldbody>\n"
        "</mujoco>\n"
    )
    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".xml",
        dir=str(model_xml_path.parent),
        encoding="utf-8",
        delete=True,
    ) as tmp:
        tmp.write(wrapper)
        tmp.flush()
        return mujoco.MjModel.from_xml_path(tmp.name)


def gate_1_spdx_provenance(
    spec: EmbodimentSpecV2,
    embodiment_dir: Path,
    compiled_dir: Path,
    *,
    target_pool: TargetPool = "commercial_clean",
) -> GateResult:
    failures: list[str] = []
    metrics: dict[str, Any] = {}

    # Symlink ban across entire embodiment directory
    for p in embodiment_dir.rglob("*"):
        if p.is_symlink():
            failures.append(f"Symlink forbidden in embodiment directory: {p.relative_to(embodiment_dir)}")

    license_file = embodiment_dir / spec.provenance.license_file
    if not license_file.is_file():
        failures.append(f"Missing LICENSE file: {spec.provenance.license_file}")

    missing = [f for f in BUNDLE_FILENAMES if not (compiled_dir / f).is_file()]
    if missing:
        failures.append(f"Incomplete 9-file bundle; missing: {missing}")
        return GateResult(gate_id="G1_spdx_provenance", passed=False, metrics=metrics, failures=failures)

    prov_path = compiled_dir / "provenance.json"
    prov = json.loads(prov_path.read_text(encoding="utf-8"))
    records = prov.get("records", [])
    metrics["record_count"] = len(records)
    metrics["per_mesh_license_count"] = len(prov.get("per_mesh_licenses", []))
    metrics["spdx_license"] = prov.get("spdx_license")

    try:
        report = LicenseFirewall.audit_manifest(
            records,
            target_pool=target_pool,
            base_dir=compiled_dir,
            verify_files=True,
        )
        metrics["verified_hashes"] = report.verified_hashes
    except LicenseViolationError as exc:
        metrics["exit_code"] = exc.exit_code
        failures.extend(exc.violations)

    # Ensure every non-provenance bundle file is covered by provenance records
    recorded_files = {r.get("file_path") for r in records if r.get("file_path")}
    expected_files = set(BUNDLE_FILENAMES) - {"provenance.json"}
    unrecorded = sorted(expected_files - recorded_files)
    if unrecorded:
        failures.append(f"Bundle files omitted from provenance.json: {unrecorded}")

    return GateResult(
        gate_id="G1_spdx_provenance",
        passed=len(failures) == 0,
        metrics=metrics,
        failures=failures,
    )


def gate_2_mujoco_compile_and_static_hygiene(
    spec: EmbodimentSpecV2,
    compiled_dir: Path,
) -> GateResult:
    failures: list[str] = []
    metrics: dict[str, Any] = {}

    mjcf_path = compiled_dir / "model.xml"
    urdf_path = compiled_dir / "model.urdf"
    usd_path = compiled_dir / "model.usd"
    srdf_path = compiled_dir / "model.srdf"
    dof_path = compiled_dir / "dof_partitions.json"
    jmap_path = compiled_dir / "joint_map.json"
    cam_path = compiled_dir / "camera_rig.json"

    # 1. MJCF compilation & zero <option> clobber
    mjcf_tree = ET.parse(mjcf_path).getroot()
    if mjcf_tree.find("option") is not None:
        failures.append("model.xml must not emit global <option> overrides")

    try:
        model = mujoco.MjModel.from_xml_path(str(mjcf_path))
    except Exception as exc:
        return GateResult(
            gate_id="G2_mujoco_compile_and_static_hygiene",
            passed=False,
            metrics=metrics,
            failures=[f"MuJoCo failed to compile model.xml: {exc}"],
        )

    metrics["nq"] = int(model.nq)
    metrics["nv"] = int(model.nv)
    metrics["nu"] = int(model.nu)
    metrics["ngeom"] = int(model.ngeom)
    metrics["ncam"] = int(model.ncam)

    _, root_errs = _single_robot_root(model)
    failures.extend(root_errs)

    # Geom group isolation: visual=2 (contype=0,conaffinity=0), collision=3 (alpha >= 0.35), zero in 0/1/4
    for g in range(model.ngeom):
        grp = int(model.geom_group[g])
        gname = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_GEOM, g) or f"geom_{g}"
        if grp == 2:
            if int(model.geom_contype[g]) != 0 or int(model.geom_conaffinity[g]) != 0:
                failures.append(f"Visual geom {gname!r} (group 2) must have contype=0 and conaffinity=0")
        elif grp == 3:
            alpha = float(model.geom_rgba[g, 3])
            if alpha < 0.35 or alpha > 0.65:
                failures.append(f"Collision geom {gname!r} (group 3) alpha={alpha:.2f} outside [0.35, 0.65]")
        else:
            failures.append(f"Robot geom {gname!r} assigned to forbidden group {grp} (only 2 or 3 allowed)")

    # Sites must all live in group 5
    for s in range(model.nsite):
        sgrp = int(model.site_group[s])
        sname = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_SITE, s) or f"site_{s}"
        if sgrp != 5:
            failures.append(f"Site {sname!r} must be in group 5, found {sgrp}")

    # 2. URDF parity (handling optional passive <mimic> joints cleanly)
    urdf_root = ET.parse(urdf_path).getroot()
    jmap = json.loads(jmap_path.read_text(encoding="utf-8"))
    canonical = jmap["canonical_order"]
    declared_passive = set(jmap.get("passive_mimic_joints", {}).keys())
    urdf_actuated_joints: list[str] = []
    urdf_passive_joints: list[str] = []
    for j_el in urdf_root.findall("joint"):
        if j_el.attrib.get("type") == "fixed":
            continue
        jname = j_el.attrib["name"]
        if j_el.find("mimic") is not None or jname in declared_passive:
            urdf_passive_joints.append(jname)
        else:
            urdf_actuated_joints.append(jname)
    if set(urdf_actuated_joints) != set(canonical):
        failures.append(
            f"URDF joints mismatch joint_map canonical_order: "
            f"missing={sorted(set(canonical) - set(urdf_actuated_joints))}, "
            f"extra={sorted(set(urdf_actuated_joints) - set(canonical))}"
        )
    for pj in urdf_passive_joints:
        if mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, pj) < 0:
            failures.append(f"URDF passive mimic joint {pj!r} missing from compiled model.xml")

    # 3. OpenUSD format sanity (accepts genuine PXR-USDC binary crate or #usda 1.0 ASCII)
    usd_raw = usd_path.read_bytes()
    if usd_raw[:8] == b"PXR-USDC":
        metrics["usd_format"] = "usdc"
    elif usd_raw.startswith(b"#usda 1.0"):
        metrics["usd_format"] = "usda"
        if b"PhysicsArticulationRootAPI" not in usd_raw:
            failures.append("model.usd ASCII stage missing PhysicsArticulationRootAPI")
    else:
        metrics["usd_format"] = "invalid"
        failures.append("model.usd missing valid OpenUSD header (PXR-USDC or #usda 1.0)")

    # 4. SRDF sanity
    srdf_root = ET.parse(srdf_path).getroot()
    srdf_states = {st.attrib.get("name") for st in srdf_root.findall("group_state")}
    if "stow" not in srdf_states:
        failures.append("model.srdf missing required 'stow' group_state")

    # 5. Frozen DoFPartitionSpec validation
    try:
        DoFPartitionSpec.model_validate(json.loads(dof_path.read_text(encoding="utf-8")))
    except Exception as exc:
        failures.append(f"dof_partitions.json failed frozen DoFPartitionSpec validation: {exc}")

    # 6. Camera rig parity & modality honesty
    cam_rig = json.loads(cam_path.read_text(encoding="utf-8"))
    for cam in cam_rig.get("cameras", []):
        cid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_CAMERA, cam["mjcf_camera"])
        if cid < 0:
            failures.append(f"Camera {cam['mjcf_camera']!r} missing from compiled model.xml")
        if not cam["has_hardware_depth"] and any(t.endswith("/depth") for t in cam.get("mcap_topics", [])):
            failures.append(f"Camera {cam['sensor_id']!r} leaks depth MCAP topic with has_hardware_depth=False")

    return GateResult(
        gate_id="G2_mujoco_compile_and_static_hygiene",
        passed=len(failures) == 0,
        metrics=metrics,
        failures=failures,
    )


def gate_2b_official_upstream_cad_and_sha(
    spec: EmbodimentSpecV2,
    compiled_dir: Path,
    *,
    target_pool: TargetPool = "commercial_clean",
) -> GateResult:
    """Enforce real 40-hex upstream commit SHAs, verified SPDX/URLs, and genuine CAD meshes (zero visual proxies)."""
    failures: list[str] = []
    metrics: dict[str, Any] = {}

    # 1. Verify every upstream source pins a genuine 40-char lowercase hex Git SHA and clean URL/SPDX
    pinned_shas: list[str] = []
    for src in spec.provenance.upstream_sources:
        if not _SHA40_RE.fullmatch(src.commit):
            failures.append(
                f"Upstream source {src.name!r} uses placeholder/invalid commit {src.commit!r} "
                "(must be real 40-char lowercase hex Git commit SHA)"
            )
        else:
            pinned_shas.append(src.commit)
        if not src.repo.startswith("https://"):
            failures.append(f"Upstream source {src.name!r} repo must be an HTTPS URL: {src.repo!r}")
        if _BANNED_UPSTREAM_RE.search(f"{src.name} {src.repo}"):
            failures.append(f"Upstream source {src.name!r} ({src.repo}) matches banned repository/robot rule")
        if target_pool == "commercial_clean" and src.spdx_license not in LicenseFirewall.ALLOWLIST:
            failures.append(
                f"Upstream source {src.name!r} license {src.spdx_license!r} not in commercial_clean SPDX allowlist"
            )
    metrics["upstream_source_count"] = len(spec.provenance.upstream_sources)
    metrics["valid_sha40_count"] = len(pinned_shas)

    # 2. Verify compiled model.xml uses real official CAD meshes with zero capsule/box visual proxies
    mjcf_path = compiled_dir / "model.xml"
    try:
        model = mujoco.MjModel.from_xml_path(str(mjcf_path))
    except Exception as exc:
        return GateResult(
            gate_id="G2b_official_upstream_cad_and_sha",
            passed=False,
            metrics=metrics,
            failures=[f"Failed to load model.xml for CAD audit: {exc}"],
        )

    metrics["nmesh"] = int(model.nmesh)
    metrics["nmeshvert_total"] = int(model.nmeshvert)
    if int(model.nmesh) < 5:
        failures.append(f"Compiled model.xml has only {model.nmesh} meshes (< 5 official CAD meshes required)")

    visual_mesh_geoms = 0
    visual_capsule_geoms: list[str] = []
    visual_primitive_geoms: list[str] = []
    used_visual_mesh_ids: set[int] = set()
    for g in range(model.ngeom):
        if int(model.geom_group[g]) != 2:
            continue
        gname = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_GEOM, g) or f"geom_{g}"
        gtype = int(model.geom_type[g])
        if gtype == int(mujoco.mjtGeom.mjGEOM_MESH):
            visual_mesh_geoms += 1
            mid = int(model.geom_dataid[g])
            if mid >= 0:
                used_visual_mesh_ids.add(mid)
        elif gtype == int(mujoco.mjtGeom.mjGEOM_CAPSULE):
            visual_capsule_geoms.append(gname)
        else:
            visual_primitive_geoms.append(gname)

    visual_vertices = sum(int(model.mesh_vertnum[mid]) for mid in used_visual_mesh_ids)
    metrics["visual_mesh_geom_count"] = visual_mesh_geoms
    metrics["visual_mesh_unique_count"] = len(used_visual_mesh_ids)
    metrics["visual_mesh_vertices"] = visual_vertices
    metrics["visual_capsule_proxy_count"] = len(visual_capsule_geoms)
    metrics["visual_primitive_proxy_count"] = len(visual_primitive_geoms)

    if visual_mesh_geoms < 5:
        failures.append(f"Visual mesh geom count {visual_mesh_geoms} < 5")
    if visual_vertices < 2000:
        failures.append(f"Total visual CAD vertices {visual_vertices} < 2000 (insufficient CAD detail)")
    if visual_capsule_geoms:
        failures.append(f"Forbidden visual capsule proxies found: {visual_capsule_geoms[:6]}")
    if visual_primitive_geoms:
        failures.append(
            f"Forbidden primitive visual proxies masquerading as robot housings: {visual_primitive_geoms[:6]}"
        )

    # 3. Verify every <mesh file="..."> in model.xml exists on disk and is hashed in provenance.json
    mjcf_root = ET.parse(mjcf_path).getroot()
    prov_path = compiled_dir / "provenance.json"
    recorded_by_rel: dict[str, str] = {}
    if prov_path.is_file():
        prov = json.loads(prov_path.read_text(encoding="utf-8"))
        for rec in prov.get("records", []):
            fp = rec.get("file_path")
            sha = rec.get("sha256")
            if fp and sha:
                recorded_by_rel[str(fp)] = str(sha).lower()

    declared_mesh_files = 0
    for mesh_el in mjcf_root.findall("./asset/mesh"):
        rel = mesh_el.attrib.get("file", "")
        if not rel:
            continue
        declared_mesh_files += 1
        mfp = compiled_dir / rel
        if not mfp.is_file():
            failures.append(f"Missing mesh file referenced in model.xml: {rel}")
            continue
        if rel not in recorded_by_rel:
            failures.append(f"Mesh file {rel!r} referenced in model.xml is missing from provenance.json")
        else:
            actual_sha = hashlib.sha256(mfp.read_bytes()).hexdigest().lower()
            if actual_sha != recorded_by_rel[rel]:
                failures.append(f"Mesh file {rel!r} SHA-256 mismatch against provenance.json")
    metrics["declared_mesh_files"] = declared_mesh_files

    return GateResult(
        gate_id="G2b_official_upstream_cad_and_sha",
        passed=len(failures) == 0,
        metrics=metrics,
        failures=failures,
    )


def gate_2c_openusd_pxr_stage_integrity(
    spec: EmbodimentSpecV2,
    compiled_dir: Path,
) -> GateResult:
    """Open compiled ``model.usd`` via real ``pxr.Usd.Stage.Open`` and validate Mesh prims + ArticulationRootAPI."""
    failures: list[str] = []
    usd_path = compiled_dir / "model.usd"
    info = inspect_openusd_stage(usd_path)
    metrics: dict[str, Any] = {
        "file_format": info.get("file_format"),
        "up_axis": info.get("up_axis"),
        "meters_per_unit": info.get("meters_per_unit"),
        "prim_count": info.get("prim_count", 0),
        "mesh_prim_count": info.get("mesh_prim_count", 0),
        "empty_mesh_prims": info.get("empty_mesh_prims", 0),
        "total_mesh_points": info.get("total_mesh_points", 0),
        "articulation_root_count": len(info.get("articulation_root_prims", [])),
        "rigid_body_count": info.get("rigid_body_count", 0),
        "joint_count": info.get("joint_count", 0),
    }
    if not info.get("ok"):
        failures.extend(info.get("errors") or ["pxr.Usd.Stage.Open failed"])
    else:
        min_meshes = 5 if (spec.upstream_ingest is None or spec.upstream_ingest.require_official_cad) else 1
        if int(metrics["mesh_prim_count"]) < min_meshes:
            failures.append(
                f"OpenUSD stage has {metrics['mesh_prim_count']} UsdGeom.Mesh prims (< {min_meshes} required)"
            )
        if int(metrics["empty_mesh_prims"]) > 0:
            failures.append(f"OpenUSD stage contains {metrics['empty_mesh_prims']} empty Mesh prim(s)")
        if int(metrics["total_mesh_points"]) < 2000:
            failures.append(
                f"OpenUSD stage has only {metrics['total_mesh_points']} mesh points (< 2000 required for CAD)"
            )
        if int(metrics["articulation_root_count"]) < 1:
            failures.append("OpenUSD stage missing UsdPhysics.ArticulationRootAPI")
        if int(metrics["rigid_body_count"]) < 1:
            failures.append("OpenUSD stage missing UsdPhysics.RigidBodyAPI prims")
        if str(metrics["up_axis"]).upper() != "Z":
            failures.append(f"OpenUSD stage upAxis must be Z, got {metrics['up_axis']!r}")

    return GateResult(
        gate_id="G2c_openusd_pxr_stage_integrity",
        passed=len(failures) == 0,
        metrics=metrics,
        failures=failures,
    )


def gate_3_physics_drop_and_joint_sweep(
    spec: EmbodimentSpecV2,
    compiled_dir: Path,
) -> GateResult:
    failures: list[str] = []
    metrics: dict[str, Any] = {}

    model = _compose_on_arena(compiled_dir / "model.xml")
    data = mujoco.MjData(model)

    # Apply default posture to initial state and actuator commands
    mujoco.mj_resetData(model, data)
    if spec.base.floating_base:
        data.qpos[2] = spec.base.start_height_m
        data.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]

    for jname, qval in spec.kinematics.default_posture_rad.items():
        jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, jname)
        if jid >= 0:
            data.qpos[model.jnt_qposadr[jid]] = qval
        aid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_ACTUATOR, f"act_{jname}")
        if aid >= 0:
            data.ctrl[aid] = qval

    # Settle for 250 steps (0.5 s)
    for step in range(250):
        mujoco.mj_step(model, data)
        if not (np.all(np.isfinite(data.qpos)) and np.all(np.isfinite(data.qvel))):
            failures.append(f"Physics NaN/Inf detected during drop settle at step {step}")
            break

    max_lin_vel = float(np.max(np.abs(data.qvel[:3]))) if spec.base.floating_base else 0.0
    root_z = float(data.qpos[2]) if spec.base.floating_base else 0.0
    metrics["settle_steps"] = 250
    metrics["final_root_z_m"] = round(root_z, 4)
    metrics["final_root_max_lin_vel_m_s"] = round(max_lin_vel, 4)
    if max_lin_vel > 0.50:
        failures.append(f"Unstable settling velocity: {max_lin_vel:.3f} m/s > 0.50 m/s")
    if spec.base.floating_base and root_z < -0.05:
        failures.append(f"Robot fell through ground plane: root_z={root_z:.4f} m")

    # Joint sweep across limits + gravity-hold test on prismatic torso lift
    swept = 0
    lift_drift_m = 0.0
    for group_name, j in spec.all_joints():
        if j.joint_type == "continuous":
            continue
        jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, j.name)
        if jid < 0:
            failures.append(f"Joint {j.name!r} missing during sweep")
            continue
        lo, hi = j.limits_si
        qadr = model.jnt_qposadr[jid]
        for q_test in (lo, 0.5 * (lo + hi), hi):
            data.qpos[qadr] = q_test
            mujoco.mj_forward(model, data)
            if not np.all(np.isfinite(data.xpos)):
                failures.append(f"Non-finite FK during joint sweep of {j.name!r} at {q_test:.3f}")
                break
        swept += 1

        # Gravity hold test for vertical prismatic torso lift joints under zero actuator command
        if group_name == "torso" and j.joint_type == "slide" and abs(j.axis[2]) > 0.9:
            mujoco.mj_resetData(model, data)
            if spec.base.floating_base:
                data.qpos[2] = spec.base.start_height_m
                data.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]
            for s_name, s_val in spec.kinematics.stow_posture_rad.items():
                sjid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, s_name)
                if sjid >= 0:
                    data.qpos[model.jnt_qposadr[sjid]] = s_val
                said = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_ACTUATOR, f"act_{s_name}")
                if said >= 0:
                    data.ctrl[said] = s_val
            mid = 0.5 * (lo + hi)
            data.qpos[qadr] = mid
            # Disable lift actuator force so pure mechanical brake / frictionloss holds gravity
            aid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_ACTUATOR, f"act_{j.name}")
            saved_gain = None
            saved_bias = None
            if aid >= 0:
                saved_gain = model.actuator_gainprm[aid, 0]
                saved_bias = model.actuator_biasprm[aid, 1]
                model.actuator_gainprm[aid, 0] = 0.0
                model.actuator_biasprm[aid, 1] = 0.0
                data.ctrl[aid] = 0.0
            for _ in range(125):
                mujoco.mj_step(model, data)
            drift = abs(float(data.qpos[qadr]) - mid)
            lift_drift_m = max(lift_drift_m, drift)
            if saved_gain is not None and saved_bias is not None and aid >= 0:
                model.actuator_gainprm[aid, 0] = saved_gain
                model.actuator_biasprm[aid, 1] = saved_bias
            stroke = max(hi - lo, 1e-3)
            if drift > 0.05 * stroke:
                failures.append(
                    f"Lift joint {j.name!r} failed motor-off gravity hold: drift={drift:.4f} m (> 5% of {stroke:.3f} m)"
                )

    metrics["swept_joint_count"] = swept
    metrics["max_lift_gravity_drift_m"] = round(lift_drift_m, 5)
    return GateResult(
        gate_id="G3_physics_drop_and_joint_sweep",
        passed=len(failures) == 0,
        metrics=metrics,
        failures=failures,
    )


def gate_4_inertia_and_friction_bounds(
    spec: EmbodimentSpecV2,
    compiled_dir: Path,
) -> GateResult:
    failures: list[str] = []
    metrics: dict[str, Any] = {}

    model = mujoco.MjModel.from_xml_path(str(compiled_dir / "model.xml"))
    total_mass = float(np.sum(model.body_mass[1:]))
    est_mass = spec.clearance_envelope.estimated_total_mass_kg
    mass_rel_err = abs(total_mass - est_mass) / max(est_mass, 1e-6)
    metrics["compiled_mass_kg"] = round(total_mass, 3)
    metrics["estimated_mass_kg"] = round(est_mass, 3)
    metrics["mass_rel_error"] = round(mass_rel_err, 4)

    if mass_rel_err > 0.15:
        failures.append(
            f"Compiled total mass {total_mass:.2f} kg differs by {mass_rel_err * 100:.1f}% "
            f"from estimated {est_mass:.2f} kg (> 15%)"
        )

    for b in range(1, model.nbody):
        bname = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_BODY, b) or f"body_{b}"
        m = float(model.body_mass[b])
        if m <= 0.0 or not math.isfinite(m):
            failures.append(f"Body {bname!r} has non-positive mass: {m}")
        i0, i1, i2 = (float(v) for v in model.body_inertia[b])
        if min(i0, i1, i2) <= 0.0:
            failures.append(f"Body {bname!r} has non-positive principal inertia: {(i0, i1, i2)}")
        if (i0 + i1 < i2 - 1e-8) or (i1 + i2 < i0 - 1e-8) or (i2 + i0 < i1 - 1e-8):
            failures.append(f"Body {bname!r} violates inertia triangle inequality: {(i0, i1, i2)}")

    # Root chassis inertia plausibility (catches bogus 0.001 kg*m^2 inertia on heavy chassis)
    root_id = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, spec.base.root_link_name)
    if root_id > 0:
        bx, by, bz = spec.base.length_m, spec.base.width_m, spec.base.height_m
        bm = spec.base.mass_kg
        i_ref = np.array(
            [bm * (by * by + bz * bz) / 12.0, bm * (bx * bx + bz * bz) / 12.0, bm * (bx * bx + by * by) / 12.0]
        )
        i_actual = np.asarray(model.body_inertia[root_id], dtype=np.float64)
        ratio_min = float(np.min(i_actual / np.maximum(i_ref, 1e-6)))
        ratio_max = float(np.max(i_actual / np.maximum(i_ref, 1e-6)))
        metrics["root_inertia_ratio_range"] = [round(ratio_min, 3), round(ratio_max, 3)]
        if ratio_min < 0.15 or ratio_max > 2.5:
            failures.append(f"Root chassis inertia ratio [{ratio_min:.3f}, {ratio_max:.3f}] outside [0.15, 2.5]")

    # Collision friction & solref checks
    for g in range(model.ngeom):
        if int(model.geom_group[g]) != 3:
            continue
        gname = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_GEOM, g) or f"geom_{g}"
        mu = float(model.geom_friction[g, 0])
        solref_tc = float(model.geom_solref[g, 0])
        if solref_tc < 0.004:
            failures.append(f"Collision geom {gname!r} solref timeconst {solref_tc} < 2*dt (0.004)")
        if "tire" in gname and mu < 0.5:
            failures.append(f"Wheel geom {gname!r} friction {mu} < 0.5")
        if ("gripper" in gname or "dex3" in gname or "finger" in gname) and mu < 0.9:
            failures.append(f"Gripper geom {gname!r} friction {mu} < 0.9")

    return GateResult(
        gate_id="G4_inertia_and_friction_bounds",
        passed=len(failures) == 0,
        metrics=metrics,
        failures=failures,
    )


def gate_5_doorway_and_reachability_honesty(
    spec: EmbodimentSpecV2,
    compiled_dir: Path,
) -> GateResult:
    failures: list[str] = []
    metrics: dict[str, Any] = {}

    stored = json.loads((compiled_dir / "reachability_profile.json").read_text(encoding="utf-8"))
    live = compute_reachability_profile(spec, compiled_dir / "model.xml")

    for k in ("ee_z_min_m", "ee_z_max_m", "ee_r_max_m"):
        diff = abs(stored["workspace_bounds_m"][k] - live["workspace_bounds_m"][k])
        if diff > 0.005:
            failures.append(
                f"Reachability profile drift on {k}: stored={stored['workspace_bounds_m'][k]}, "
                f"live={live['workspace_bounds_m'][k]}"
            )

    dc = live["doorway_clearance"]
    stored_dc = stored.get("doorway_clearance", {})
    for bool_key in ("clears_0p72m_bathroom_door", "clears_0p80m_standard_door"):
        if stored_dc.get(bool_key) != dc[bool_key]:
            failures.append(
                f"Doorway clearance honesty mismatch on {bool_key}: "
                f"stored={stored_dc.get(bool_key)}, live={dc[bool_key]}"
            )
    for num_key in (
        "bathroom_door_0p72m_margin_per_side_mm",
        "standard_door_0p80m_margin_per_side_mm",
    ):
        stored_val = stored_dc.get(num_key)
        if not isinstance(stored_val, (int, float)) or isinstance(stored_val, bool) or abs(float(stored_val) - float(dc[num_key])) > 0.1:
            failures.append(
                f"Doorway clearance margin mismatch on {num_key}: "
                f"stored={stored_val}, live={dc[num_key]}"
            )
    for ext_bool_key in ("mobile_capable", "narrow_door_warning"):
        if spec.tier != "tier0" or ext_bool_key in stored_dc:
            if stored_dc.get(ext_bool_key) != dc[ext_bool_key]:
                failures.append(
                    f"Doorway clearance honesty mismatch on {ext_bool_key}: "
                    f"stored={stored_dc.get(ext_bool_key)}, live={dc[ext_bool_key]}"
                )

    live_summary = live["normal_apt_summary"]
    stored_summary = stored.get("normal_apt_summary", {})
    for sum_key in (
        "coverage_label",
        "standing_pass_count",
        "wbc_squat_pass_count",
        "total_capable_count",
        "total_tasks",
    ):
        if stored_summary.get(sum_key) != live_summary[sum_key]:
            failures.append(
                f"Reachability normal_apt_summary mismatch on {sum_key}: "
                f"stored={stored_summary.get(sum_key)!r}, live={live_summary[sum_key]!r}"
            )

    live_tasks = live.get("normal_apt_tasks", {})
    stored_tasks = stored.get("normal_apt_tasks", {})
    for tid, live_t in live_tasks.items():
        stored_status = stored_tasks.get(tid, {}).get("status") if isinstance(stored_tasks.get(tid), dict) else None
        if stored_status != live_t["status"]:
            failures.append(
                f"Reachability task status mismatch on {tid}: "
                f"stored={stored_status!r}, live={live_t['status']!r}"
            )

    metrics["bathroom_door_margin_per_side_mm"] = dc["bathroom_door_0p72m_margin_per_side_mm"]
    metrics["clears_0p72m_bathroom_door"] = dc["clears_0p72m_bathroom_door"]
    metrics["normal_apt_coverage"] = live["normal_apt_summary"]["coverage_label"]

    # Physical 0.72 m doorway corridor contact check in stow posture
    corridor_model = _compose_on_arena(compiled_dir / "model.xml", corridor_width_m=0.72)
    corridor_data = mujoco.MjData(corridor_model)
    mujoco.mj_resetData(corridor_model, corridor_data)
    if spec.base.floating_base:
        corridor_data.qpos[2] = spec.base.start_height_m
        corridor_data.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]
    for jname, qval in spec.kinematics.stow_posture_rad.items():
        jid = mujoco.mj_name2id(corridor_model, mujoco.mjtObj.mjOBJ_JOINT, jname)
        if jid >= 0:
            corridor_data.qpos[corridor_model.jnt_qposadr[jid]] = qval
    mujoco.mj_forward(corridor_model, corridor_data)

    jamb_ids = {
        mujoco.mj_name2id(corridor_model, mujoco.mjtObj.mjOBJ_GEOM, "door_jamb_left"),
        mujoco.mj_name2id(corridor_model, mujoco.mjtObj.mjOBJ_GEOM, "door_jamb_right"),
    }
    wall_collisions = 0
    for c_idx in range(corridor_data.ncon):
        c = corridor_data.contact[c_idx]
        if (c.geom1 in jamb_ids or c.geom2 in jamb_ids) and c.dist < -0.001:
            wall_collisions += 1

    metrics["doorway_0p72m_wall_collisions"] = wall_collisions
    if dc["clears_0p72m_bathroom_door"] and wall_collisions > 0:
        failures.append(
            f"Embodiment claims clears_0p72m_bathroom_door=True but had {wall_collisions} wall collision(s) in 0.72 m jamb test"
        )

    return GateResult(
        gate_id="G5_doorway_and_reachability_honesty",
        passed=len(failures) == 0,
        metrics=metrics,
        failures=failures,
    )


def _rpy_to_rotmat(roll: float, pitch: float, yaw: float) -> np.ndarray:
    """URDF intrinsic ZYX / extrinsic XYZ rotation matrix Rz(yaw) @ Ry(pitch) @ Rx(roll)."""
    cr, sr = math.cos(roll), math.sin(roll)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cy, sy = math.cos(yaw), math.sin(yaw)
    return np.array(
        [
            [cy * cp, cy * sp * sr - sy * cr, cy * sp * cr + sy * sr],
            [sy * cp, sy * sp * sr + cy * cr, sy * sp * cr - cy * sr],
            [-sp, cp * sr, cp * cr],
        ],
        dtype=np.float64,
    )


def _axis_angle_to_rotmat(axis: np.ndarray, theta: float) -> np.ndarray:
    norm = float(np.linalg.norm(axis))
    if norm <= 1e-12:
        return np.eye(3, dtype=np.float64)
    x, y, z = axis / norm
    c, s = math.cos(theta), math.sin(theta)
    oc = 1.0 - c
    return np.array(
        [
            [c + x * x * oc, x * y * oc - z * s, x * z * oc + y * s],
            [y * x * oc + z * s, c + y * y * oc, y * z * oc - x * s],
            [z * x * oc - y * s, z * y * oc + x * s, c + z * z * oc],
        ],
        dtype=np.float64,
    )


def _parse_urdf_kinematics(urdf_path: Path) -> tuple[
    str,
    dict[str, float],
    dict[str, list[dict[str, Any]]],
    dict[str, tuple[str, float, float]],
]:
    """Parse full SE(3) URDF link masses, joint graph (with xyz/rpy), and mimic joint rules."""
    root = ET.parse(urdf_path).getroot()
    link_masses: dict[str, float] = {}
    for link_el in root.findall("link"):
        lname = link_el.attrib["name"]
        m_val = 0.0
        inert = link_el.find("inertial")
        if inert is not None:
            mass_el = inert.find("mass")
            if mass_el is not None:
                m_val = float(mass_el.attrib.get("value", "0"))
        link_masses[lname] = m_val

    children: dict[str, list[dict[str, Any]]] = {}
    all_children: set[str] = set()
    mimic_map: dict[str, tuple[str, float, float]] = {}

    for j_el in root.findall("joint"):
        jname = j_el.attrib["name"]
        jtype = j_el.attrib["type"]
        parent_el = j_el.find("parent")
        child_el = j_el.find("child")
        if parent_el is None or child_el is None:
            continue
        parent = parent_el.attrib["link"]
        child = child_el.attrib["link"]
        origin_el = j_el.find("origin")
        xyz = (
            np.asarray([float(v) for v in origin_el.attrib["xyz"].split()], dtype=np.float64)
            if origin_el is not None and "xyz" in origin_el.attrib
            else np.zeros(3, dtype=np.float64)
        )
        rpy = (
            [float(v) for v in origin_el.attrib["rpy"].split()]
            if origin_el is not None and "rpy" in origin_el.attrib
            else [0.0, 0.0, 0.0]
        )
        axis_el = j_el.find("axis")
        axis = (
            np.asarray([float(v) for v in axis_el.attrib["xyz"].split()], dtype=np.float64)
            if axis_el is not None and "xyz" in axis_el.attrib
            else np.array([1.0, 0.0, 0.0], dtype=np.float64)
        )
        mimic_el = j_el.find("mimic")
        if mimic_el is not None:
            mimic_map[jname] = (
                mimic_el.attrib["joint"],
                float(mimic_el.attrib.get("multiplier", "1.0")),
                float(mimic_el.attrib.get("offset", "0.0")),
            )

        t_origin = np.eye(4, dtype=np.float64)
        t_origin[:3, :3] = _rpy_to_rotmat(rpy[0], rpy[1], rpy[2])
        t_origin[:3, 3] = xyz

        children.setdefault(parent, []).append(
            {
                "name": jname,
                "type": jtype,
                "child": child,
                "t_origin": t_origin,
                "axis": axis,
            }
        )
        all_children.add(child)

    root_links = [lname for lname in link_masses if lname not in all_children]
    if len(root_links) != 1:
        raise ValueError(f"Expected exactly 1 URDF root link in {urdf_path}, found {root_links}")
    return root_links[0], link_masses, children, mimic_map


def _eval_urdf_fk(
    root_link: str,
    children: dict[str, list[dict[str, Any]]],
    q_by_joint: dict[str, float],
    root_pos: np.ndarray,
    root_rot: np.ndarray,
) -> dict[str, np.ndarray]:
    t0 = np.eye(4, dtype=np.float64)
    t0[:3, :3] = root_rot
    t0[:3, 3] = root_pos
    poses: dict[str, np.ndarray] = {root_link: t0}
    stack = [root_link]
    while stack:
        parent = stack.pop()
        t_parent = poses[parent]
        for j in children.get(parent, []):
            t_local = j["t_origin"].copy()
            q = q_by_joint.get(j["name"], 0.0)
            jtype = j["type"]
            if jtype in ("revolute", "continuous"):
                t_motion = np.eye(4, dtype=np.float64)
                t_motion[:3, :3] = _axis_angle_to_rotmat(j["axis"], q)
                t_local = t_local @ t_motion
            elif jtype == "prismatic":
                ax = j["axis"]
                nrm = float(np.linalg.norm(ax))
                t_motion = np.eye(4, dtype=np.float64)
                if nrm > 1e-12:
                    t_motion[:3, 3] = (ax / nrm) * q
                t_local = t_local @ t_motion
            poses[j["child"]] = t_parent @ t_local
            stack.append(j["child"])
    return poses


def gate_5b_urdf_mjcf_fk_and_inertia_parity(
    spec: EmbodimentSpecV2,
    compiled_dir: Path,
    *,
    num_samples: int = 20,
) -> GateResult:
    """Compare compiled ``model.xml`` vs ``model.urdf`` FK (20 random configs, <=0.5 mm) & mass parity (<=1%)."""
    failures: list[str] = []
    metrics: dict[str, Any] = {"fk_samples": num_samples}

    mjcf_path = compiled_dir / "model.xml"
    urdf_path = compiled_dir / "model.urdf"
    try:
        model = mujoco.MjModel.from_xml_path(str(mjcf_path))
        data = mujoco.MjData(model)
        root_link, link_masses, children, mimic_map = _parse_urdf_kinematics(urdf_path)
    except Exception as exc:
        return GateResult(
            gate_id="G5b_urdf_mjcf_fk_and_inertia_parity",
            passed=False,
            metrics=metrics,
            failures=[f"Failed to parse model.xml/model.urdf for parity check: {exc}"],
        )

    # Also incorporate passive mimic mappings from joint_map.json if any
    jmap = json.loads((compiled_dir / "joint_map.json").read_text(encoding="utf-8"))
    for pj_name, pj_info in jmap.get("passive_mimic_joints", {}).items():
        if pj_name not in mimic_map and isinstance(pj_info, dict) and "driver" in pj_info:
            mimic_map[pj_name] = (
                str(pj_info["driver"]),
                float(pj_info.get("multiplier", 1.0)),
                float(pj_info.get("offset", 0.0)),
            )

    # 1. Total mass and per-body mass parity (<= 1.0%)
    urdf_total_mass = float(sum(link_masses.values()))
    mjcf_total_mass = float(np.sum(model.body_mass[1:]))
    total_mass_rel_err = abs(mjcf_total_mass - urdf_total_mass) / max(urdf_total_mass, 1e-6)
    metrics["urdf_total_mass_kg"] = round(urdf_total_mass, 5)
    metrics["mjcf_total_mass_kg"] = round(mjcf_total_mass, 5)
    metrics["total_mass_rel_err_pct"] = round(total_mass_rel_err * 100.0, 4)
    if total_mass_rel_err > 0.01:
        failures.append(
            f"Total mass drift between MJCF ({mjcf_total_mass:.4f} kg) and URDF ({urdf_total_mass:.4f} kg): "
            f"{total_mass_rel_err * 100.0:.2f}% > 1.0%"
        )

    # Map every URDF link to the nearest ancestor present as a MuJoCo body (handles fixed-link merging cleanly)
    mjcf_bodies = {
        mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_BODY, b): b
        for b in range(1, model.nbody)
        if mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_BODY, b)
    }
    urdf_owner_mass: dict[str, float] = {}

    def _accum_mass(lname: str, current_owner: str | None) -> None:
        owner = lname if lname in mjcf_bodies else current_owner
        if owner is not None:
            urdf_owner_mass[owner] = urdf_owner_mass.get(owner, 0.0) + link_masses.get(lname, 0.0)
        for j in children.get(lname, []):
            _accum_mass(j["child"], owner)

    _accum_mass(root_link, root_link if root_link in mjcf_bodies else None)

    max_link_mass_rel_err = 0.0
    worst_mass_link = ""
    for bname, urdf_m in urdf_owner_mass.items():
        if bname not in mjcf_bodies:
            continue
        mj_m = float(model.body_mass[mjcf_bodies[bname]])
        if max(urdf_m, mj_m) < 1e-3:
            continue
        rel = abs(mj_m - urdf_m) / max(urdf_m, 1e-6)
        if rel > max_link_mass_rel_err:
            max_link_mass_rel_err = rel
            worst_mass_link = bname
        if rel > 0.01:
            failures.append(
                f"Per-link mass mismatch on {bname!r}: MJCF={mj_m:.4f} kg vs URDF={urdf_m:.4f} kg "
                f"({rel * 100.0:.2f}% > 1.0%)"
            )
    metrics["max_link_mass_rel_err_pct"] = round(max_link_mass_rel_err * 100.0, 4)
    metrics["worst_mass_link"] = worst_mass_link

    # 2. Sample 20 random valid joint configs and verify EE & link FK parity (<= 0.5 mm)
    rng = np.random.default_rng(20261221)
    root_bid = mjcf_bodies.get(root_link)
    if root_bid is None:
        failures.append(f"URDF root link {root_link!r} not found as MuJoCo body")
        return GateResult(
            gate_id="G5b_urdf_mjcf_fk_and_inertia_parity",
            passed=False,
            metrics=metrics,
            failures=failures,
        )

    max_ee_err_mm = 0.0
    max_link_err_mm = 0.0
    worst_ee_label = ""
    worst_link_label = ""

    for _ in range(num_samples):
        mujoco.mj_resetData(model, data)
        if spec.base.floating_base:
            data.qpos[2] = spec.base.start_height_m
            data.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]

        q_map: dict[str, float] = {}
        for _, j in spec.all_joints():
            lo, hi = j.limits_si if j.joint_type != "continuous" else (-math.pi, math.pi)
            qv = float(rng.uniform(lo, hi))
            q_map[j.name] = qv
            jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, j.name)
            if jid >= 0:
                data.qpos[model.jnt_qposadr[jid]] = qv

        # Resolve passive mimic joints (up to 3 hops for chained mimics)
        for _hop in range(3):
            for m_jnt, (drv, mult, off) in mimic_map.items():
                if drv in q_map:
                    mv = mult * q_map[drv] + off
                    q_map[m_jnt] = mv
                    jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, m_jnt)
                    if jid >= 0:
                        data.qpos[model.jnt_qposadr[jid]] = mv

        mujoco.mj_forward(model, data)
        root_pos = np.asarray(data.xpos[root_bid], dtype=np.float64)
        root_rot = np.asarray(data.xmat[root_bid], dtype=np.float64).reshape(3, 3)
        urdf_poses = _eval_urdf_fk(root_link, children, q_map, root_pos, root_rot)

        # End-effector tip link & EE site parity
        for side, arm in spec.arms.items():
            tip = arm.joints[-1].link_name
            tip_bid = mjcf_bodies.get(tip)
            if tip_bid is not None and tip in urdf_poses:
                err_mm = float(np.linalg.norm(data.xpos[tip_bid] - urdf_poses[tip][:3, 3])) * 1000.0
                if err_mm > max_ee_err_mm:
                    max_ee_err_mm = err_mm
                    worst_ee_label = f"{side}:{tip}"
            sid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_SITE, arm.ee_site_name)
            if sid >= 0 and tip in urdf_poses:
                if arm.ee_site_name in urdf_poses:
                    urdf_ee_pos = urdf_poses[arm.ee_site_name][:3, 3]
                else:
                    off = np.asarray(arm.ee_site_offset_m, dtype=np.float64)
                    urdf_ee_pos = urdf_poses[tip][:3, :3] @ off + urdf_poses[tip][:3, 3]
                err_mm = float(np.linalg.norm(data.site_xpos[sid] - urdf_ee_pos)) * 1000.0
                if err_mm > max_ee_err_mm:
                    max_ee_err_mm = err_mm
                    worst_ee_label = f"{side}:{arm.ee_site_name}"

        # All shared named bodies parity
        for bname, bid in mjcf_bodies.items():
            if bname in urdf_poses:
                err_mm = float(np.linalg.norm(data.xpos[bid] - urdf_poses[bname][:3, 3])) * 1000.0
                if err_mm > max_link_err_mm:
                    max_link_err_mm = err_mm
                    worst_link_label = bname

    metrics["max_ee_fk_err_mm"] = round(max_ee_err_mm, 5)
    metrics["worst_ee_frame"] = worst_ee_label
    metrics["max_link_fk_err_mm"] = round(max_link_err_mm, 5)
    metrics["worst_link_frame"] = worst_link_label

    if max_ee_err_mm > 0.5:
        failures.append(
            f"MJCF-vs-URDF end-effector FK parity drift {max_ee_err_mm:.4f} mm > 0.5 mm (worst={worst_ee_label})"
        )
    if max_link_err_mm > 0.5:
        failures.append(
            f"MJCF-vs-URDF link FK parity drift {max_link_err_mm:.4f} mm > 0.5 mm (worst={worst_link_label})"
        )

    return GateResult(
        gate_id="G5b_urdf_mjcf_fk_and_inertia_parity",
        passed=len(failures) == 0,
        metrics=metrics,
        failures=failures,
    )


def _body_graph_distances(model: mujoco.MjModel) -> dict[int, dict[int, int]]:
    """Compute shortest kinematic-tree hop distances between all non-world bodies."""
    adj: dict[int, set[int]] = {b: set() for b in range(1, model.nbody)}
    for b in range(1, model.nbody):
        p = int(model.body_parentid[b])
        if p >= 1:
            adj[b].add(p)
            adj[p].add(b)
    dists: dict[int, dict[int, int]] = {}
    for src in range(1, model.nbody):
        queue: list[tuple[int, int]] = [(src, 0)]
        seen = {src: 0}
        idx = 0
        while idx < len(queue):
            u, d = queue[idx]
            idx += 1
            for v in adj[u]:
                if v not in seen:
                    seen[v] = d + 1
                    queue.append((v, d + 1))
        dists[src] = seen
    return dists


def _end_effector_subtrees(model: mujoco.MjModel, spec: EmbodimentSpecV2) -> dict[str, set[int]]:
    """Collect the topological body IDs belonging to each declared end-effector subtree."""
    children_map: dict[int, list[int]] = {}
    for b in range(1, model.nbody):
        p = int(model.body_parentid[b])
        children_map.setdefault(p, []).append(b)

    def _descendants(root_bid: int, *, include_root: bool) -> set[int]:
        out: set[int] = {root_bid} if include_root else set()
        stack = list(children_map.get(root_bid, []))
        while stack:
            cur = stack.pop()
            if cur not in out:
                out.add(cur)
                stack.extend(children_map.get(cur, []))
        return out

    subtrees: dict[str, set[int]] = {}
    for side, ee in spec.end_effectors.items():
        arm_tip_bid = -1
        if side in spec.arms and spec.arms[side].joints:
            arm_tip_bid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, spec.arms[side].joints[-1].link_name)
        ee_child_bids = [
            mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, j.link_name)
            for j in ee.joints
        ]
        ee_child_bids = [b for b in ee_child_bids if b >= 1]
        if not ee_child_bids:
            continue
        parent_bid = int(model.body_parentid[ee_child_bids[0]])
        if arm_tip_bid >= 1 and parent_bid == arm_tip_bid:
            subtrees[side] = _descendants(arm_tip_bid, include_root=False)
        elif parent_bid >= 1:
            subtrees[side] = _descendants(parent_bid, include_root=True)
        else:
            bodies: set[int] = set()
            for cb in ee_child_bids:
                bodies |= _descendants(cb, include_root=True)
            subtrees[side] = bodies
    return subtrees


def _apply_posture_with_mimics(
    model: mujoco.MjModel,
    data: mujoco.MjData,
    spec: EmbodimentSpecV2,
    posture_rad: dict[str, float],
    passive_mimic_joints: dict[str, Any],
) -> None:
    mujoco.mj_resetData(model, data)
    if spec.base.floating_base:
        data.qpos[2] = spec.base.start_height_m
        data.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]

    q_applied: dict[str, float] = {}
    for jname, qval in posture_rad.items():
        jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, jname)
        if jid >= 0:
            data.qpos[model.jnt_qposadr[jid]] = float(qval)
            q_applied[jname] = float(qval)

    for _hop in range(3):
        for pj_name, pj_info in passive_mimic_joints.items():
            if isinstance(pj_info, dict) and "driver" in pj_info:
                drv = str(pj_info["driver"])
                if drv in q_applied:
                    val = float(pj_info.get("multiplier", 1.0)) * q_applied[drv] + float(pj_info.get("offset", 0.0))
                    q_applied[pj_name] = val
                    jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, pj_name)
                    if jid >= 0:
                        data.qpos[model.jnt_qposadr[jid]] = val
    mujoco.mj_forward(model, data)


def _collect_self_penetrations(model: mujoco.MjModel, data: mujoco.MjData) -> list[str]:
    hits: list[str] = []
    for c_idx in range(data.ncon):
        c = data.contact[c_idx]
        if c.dist < -0.001:
            g1 = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_GEOM, c.geom1) or str(c.geom1)
            g2 = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_GEOM, c.geom2) or str(c.geom2)
            hits.append(f"{g1}<->{g2} ({c.dist * 1000:.2f} mm)")
    return hits


def gate_6_self_collision_free_stow(
    spec: EmbodimentSpecV2,
    compiled_dir: Path,
) -> GateResult:
    failures: list[str] = []
    metrics: dict[str, Any] = {}

    mjcf_path = compiled_dir / "model.xml"
    model = mujoco.MjModel.from_xml_path(str(mjcf_path))
    data = mujoco.MjData(model)

    passive_mimic_joints: dict[str, Any] = {}
    jmap_path = compiled_dir / "joint_map.json"
    if jmap_path.is_file():
        passive_mimic_joints = json.loads(jmap_path.read_text(encoding="utf-8")).get("passive_mimic_joints", {})

    # 1. Audit <contact><exclude> tags: reject distant cross-limb excludes (graph dist >= 4 outside same EE subtree)
    body_dists = _body_graph_distances(model)
    ee_subtrees = _end_effector_subtrees(model, spec)
    mjcf_root = ET.parse(mjcf_path).getroot()
    illegitimate_excludes: list[str] = []
    total_excludes = 0
    for exc in mjcf_root.findall("./contact/exclude"):
        total_excludes += 1
        n1 = exc.attrib.get("body1", "")
        n2 = exc.attrib.get("body2", "")
        b1 = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, n1)
        b2 = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, n2)
        if b1 < 1 or b2 < 1:
            continue
        hops = body_dists.get(b1, {}).get(b2, 999)
        same_ee = any(b1 in sub and b2 in sub for sub in ee_subtrees.values())
        if hops >= 4 and not same_ee:
            illegitimate_excludes.append(f"{n1}<->{n2} (hops={hops})")

    metrics["total_contact_excludes"] = total_excludes
    metrics["illegitimate_exclude_count"] = len(illegitimate_excludes)
    if illegitimate_excludes:
        metrics["illegitimate_excludes"] = illegitimate_excludes[:10]
        failures.append(
            f"Illegitimate distant cross-limb <contact><exclude> pair(s) (graph dist >= 4 outside EE internals): "
            f"{illegitimate_excludes[:5]}"
        )

    # 2. Check default posture for zero self-collisions
    _apply_posture_with_mimics(model, data, spec, spec.kinematics.default_posture_rad, passive_mimic_joints)
    default_penetrations = _collect_self_penetrations(model, data)

    # 3. Check stow posture for zero self-collisions & measure stowed lateral Y width
    _apply_posture_with_mimics(model, data, spec, spec.kinematics.stow_posture_rad, passive_mimic_joints)
    stow_penetrations = _collect_self_penetrations(model, data)

    # Measure lateral Y extent across all collision geoms in stow posture
    y_min = 0.0
    y_max = 0.0
    for g in range(model.ngeom):
        if int(model.geom_group[g]) != 3:
            continue
        gy = float(data.geom_xpos[g, 1])
        r_bound = float(model.geom_rbound[g])
        gtype = int(model.geom_type[g])
        if gtype == int(mujoco.mjtGeom.mjGEOM_MESH):
            mid = int(model.geom_dataid[g])
            if mid >= 0 and int(model.mesh_vertnum[mid]) > 0:
                vadr = int(model.mesh_vertadr[mid])
                vnum = int(model.mesh_vertnum[mid])
                verts = model.mesh_vert[vadr : vadr + vnum]
                rot = data.geom_xmat[g].reshape(3, 3)
                wy = verts @ rot[1] + gy
                y_min = min(y_min, float(np.min(wy)))
                y_max = max(y_max, float(np.max(wy)))
                continue
            half_y = r_bound
        elif gtype == int(mujoco.mjtGeom.mjGEOM_BOX):
            rot = data.geom_xmat[g].reshape(3, 3)
            half_y = float(np.sum(np.abs(rot[1]) * model.geom_size[g]))
        elif gtype in (int(mujoco.mjtGeom.mjGEOM_CAPSULE), int(mujoco.mjtGeom.mjGEOM_SPHERE)):
            half_y = float(model.geom_size[g, 0])
            if gtype == int(mujoco.mjtGeom.mjGEOM_CAPSULE):
                rot = data.geom_xmat[g].reshape(3, 3)
                half_y += abs(float(rot[1, 2])) * float(model.geom_size[g, 1])
        elif gtype == int(mujoco.mjtGeom.mjGEOM_CYLINDER):
            rot = data.geom_xmat[g].reshape(3, 3)
            rad = float(model.geom_size[g, 0])
            hl = float(model.geom_size[g, 1])
            ny = float(rot[1, 2])
            half_y = abs(ny) * hl + math.sqrt(max(0.0, 1.0 - ny * ny)) * rad
        else:
            half_y = r_bound
        y_min = min(y_min, gy - half_y)
        y_max = max(y_max, gy + half_y)

    stowed_width_m = round(y_max - y_min, 4)
    metrics["default_self_collision_count"] = len(default_penetrations)
    metrics["stow_self_collision_count"] = len(stow_penetrations)
    metrics["self_collision_count"] = len(default_penetrations) + len(stow_penetrations)
    metrics["stowed_lateral_width_m"] = stowed_width_m
    metrics["allowed_stowed_width_m"] = spec.clearance_envelope.stowed_arm_max_width_m

    if default_penetrations:
        failures.append(f"Self-collisions detected in default posture: {default_penetrations[:5]}")
    if stow_penetrations:
        failures.append(f"Self-collisions detected in stow posture: {stow_penetrations[:5]}")
    if stowed_width_m > max(spec.clearance_envelope.stowed_arm_max_width_m, spec.base.width_m) + 0.02:
        failures.append(
            f"Stowed width {stowed_width_m:.3f} m exceeds envelope "
            f"{max(spec.clearance_envelope.stowed_arm_max_width_m, spec.base.width_m):.3f} m"
        )

    return GateResult(
        gate_id="G6_self_collision_free_stow",
        passed=len(failures) == 0,
        metrics=metrics,
        failures=failures,
    )


def gate_7_existing_bodies_zero_regression(repo_root: Path | None = None) -> GateResult:
    failures: list[str] = []
    metrics: dict[str, Any] = {}

    if repo_root is None:
        # Walk up from this module to repo root containing bodies/
        cand = Path(__file__).resolve()
        for parent in cand.parents:
            if (parent / "bodies").is_dir() and (parent / "src" / "nerv").is_dir():
                repo_root = parent
                break

    if repo_root is None or not (repo_root / "bodies").is_dir():
        return GateResult(
            gate_id="G7_existing_bodies_zero_regression",
            passed=False,
            metrics=metrics,
            failures=["Unable to locate NERV repository root with legacy bodies/"],
        )

    body_dirs = {p.name for p in (repo_root / "bodies").iterdir() if (p / "body.yaml").is_file()}
    metrics["legacy_bodies_found"] = sorted(body_dirs)
    if body_dirs != LEGACY_SIX_BODIES:
        failures.append(
            f"Legacy bodies/ modified: expected exact {sorted(LEGACY_SIX_BODIES)}, found {sorted(body_dirs)}"
        )

    g1_yaml = repo_root / "bodies" / "humanoid-unitree-g1" / "body.yaml"
    if not g1_yaml.is_file():
        failures.append("Missing locked bodies/humanoid-unitree-g1/body.yaml")
    else:
        actual_sha = hashlib.sha256(g1_yaml.read_bytes()).hexdigest()
        metrics["g1_body_yaml_sha256"] = actual_sha
        if actual_sha != G1_BODY_YAML_SHA256:
            failures.append(
                f"Locked bodies/humanoid-unitree-g1/body.yaml SHA-256 drift: {actual_sha}"
            )

    return GateResult(
        gate_id="G7_existing_bodies_zero_regression",
        passed=len(failures) == 0,
        metrics=metrics,
        failures=failures,
    )


def run_all_gates(
    embodiment_dir: Path | str,
    *,
    compiled_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    target_pool: TargetPool = "commercial_clean",
) -> QualificationReport:
    """Execute all 10 onboarding gates (G1..G7 + G2b/G2c/G5b) against an embodiment directory and compiled bundle."""
    emb_dir = Path(embodiment_dir).resolve()
    comp_dir = Path(compiled_dir).resolve() if compiled_dir is not None else (emb_dir / "compiled")
    spec = load_embodiment_spec(emb_dir / "embodiment.yaml")

    results = [
        gate_1_spdx_provenance(spec, emb_dir, comp_dir, target_pool=target_pool),
        gate_2_mujoco_compile_and_static_hygiene(spec, comp_dir),
        gate_2b_official_upstream_cad_and_sha(spec, comp_dir, target_pool=target_pool),
        gate_2c_openusd_pxr_stage_integrity(spec, comp_dir),
        gate_3_physics_drop_and_joint_sweep(spec, comp_dir),
        gate_4_inertia_and_friction_bounds(spec, comp_dir),
        gate_5_doorway_and_reachability_honesty(spec, comp_dir),
        gate_5b_urdf_mjcf_fk_and_inertia_parity(spec, comp_dir),
        gate_6_self_collision_free_stow(spec, comp_dir),
        gate_7_existing_bodies_zero_regression(Path(repo_root) if repo_root else None),
    ]
    gates = {r.gate_id: r for r in results}
    return QualificationReport(
        embodiment_id=spec.embodiment_id,
        ok=all(r.passed for r in results),
        gates=gates,
    )
