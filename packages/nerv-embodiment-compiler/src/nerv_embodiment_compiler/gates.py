"""All 7 automated Embodiment Qualification Gates (G1..G7) for NERV 2.0.0."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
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

    # 2. URDF parity
    urdf_root = ET.parse(urdf_path).getroot()
    urdf_joints = [
        j.attrib["name"] for j in urdf_root.findall("joint") if j.attrib.get("type") != "fixed"
    ]
    jmap = json.loads(jmap_path.read_text(encoding="utf-8"))
    canonical = jmap["canonical_order"]
    if set(urdf_joints) != set(canonical):
        failures.append(
            f"URDF joints mismatch joint_map canonical_order: "
            f"missing={sorted(set(canonical) - set(urdf_joints))}, "
            f"extra={sorted(set(urdf_joints) - set(canonical))}"
        )

    # 3. OpenUSD ASCII sanity
    usd_text = usd_path.read_text(encoding="utf-8")
    if not usd_text.startswith("#usda 1.0") or "PhysicsArticulationRootAPI" not in usd_text:
        failures.append("model.usd missing #usda 1.0 header or PhysicsArticulationRootAPI")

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
    for _, j in spec.all_joints():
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

        # Gravity hold test for vertical prismatic lift joints under zero actuator command
        if j.joint_type == "slide" and abs(j.axis[2]) > 0.9:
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


def gate_6_self_collision_free_stow(
    spec: EmbodimentSpecV2,
    compiled_dir: Path,
) -> GateResult:
    failures: list[str] = []
    metrics: dict[str, Any] = {}

    model = mujoco.MjModel.from_xml_path(str(compiled_dir / "model.xml"))
    data = mujoco.MjData(model)
    mujoco.mj_resetData(model, data)
    if spec.base.floating_base:
        data.qpos[2] = spec.base.start_height_m
        data.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]

    for jname, qval in spec.kinematics.stow_posture_rad.items():
        jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, jname)
        if jid >= 0:
            data.qpos[model.jnt_qposadr[jid]] = qval
    mujoco.mj_forward(model, data)

    self_penetrations: list[str] = []
    for c_idx in range(data.ncon):
        c = data.contact[c_idx]
        if c.dist < -0.001:
            g1 = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_GEOM, c.geom1) or str(c.geom1)
            g2 = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_GEOM, c.geom2) or str(c.geom2)
            self_penetrations.append(f"{g1}<->{g2} ({c.dist * 1000:.2f} mm)")

    # Measure lateral Y extent across all collision geoms in stow posture
    y_min = 0.0
    y_max = 0.0
    for g in range(model.ngeom):
        if int(model.geom_group[g]) != 3:
            continue
        gy = float(data.geom_xpos[g, 1])
        r_bound = float(model.geom_rbound[g])
        gtype = int(model.geom_type[g])
        if gtype == int(mujoco.mjtGeom.mjGEOM_BOX):
            half_y = float(model.geom_size[g, 1])
        elif gtype in (int(mujoco.mjtGeom.mjGEOM_CAPSULE), int(mujoco.mjtGeom.mjGEOM_SPHERE)):
            half_y = float(model.geom_size[g, 0])
        elif gtype == int(mujoco.mjtGeom.mjGEOM_CYLINDER):
            # Wheel axis along Y: thickness along Y is geom_size[1]
            half_y = float(model.geom_size[g, 1])
        else:
            half_y = r_bound
        y_min = min(y_min, gy - half_y)
        y_max = max(y_max, gy + half_y)

    stowed_width_m = round(y_max - y_min, 4)
    metrics["self_collision_count"] = len(self_penetrations)
    metrics["stowed_lateral_width_m"] = stowed_width_m
    metrics["allowed_stowed_width_m"] = spec.clearance_envelope.stowed_arm_max_width_m

    if self_penetrations:
        failures.append(f"Self-collisions detected in stow posture: {self_penetrations[:5]}")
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
    """Execute all 7 onboarding gates (G1..G7) against an embodiment directory and compiled bundle."""
    emb_dir = Path(embodiment_dir).resolve()
    comp_dir = Path(compiled_dir).resolve() if compiled_dir is not None else (emb_dir / "compiled")
    spec = load_embodiment_spec(emb_dir / "embodiment.yaml")

    results = [
        gate_1_spdx_provenance(spec, emb_dir, comp_dir, target_pool=target_pool),
        gate_2_mujoco_compile_and_static_hygiene(spec, comp_dir),
        gate_3_physics_drop_and_joint_sweep(spec, comp_dir),
        gate_4_inertia_and_friction_bounds(spec, comp_dir),
        gate_5_doorway_and_reachability_honesty(spec, comp_dir),
        gate_6_self_collision_free_stow(spec, comp_dir),
        gate_7_existing_bodies_zero_regression(Path(repo_root) if repo_root else None),
    ]
    gates = {r.gate_id: r for r in results}
    return QualificationReport(
        embodiment_id=spec.embodiment_id,
        ok=all(r.passed for r in results),
        gates=gates,
    )
