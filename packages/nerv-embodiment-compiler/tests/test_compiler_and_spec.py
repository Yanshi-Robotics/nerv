"""Unit and adversarial tests for EmbodimentSpecV2 schema and one-source-multi-target compiler."""
from __future__ import annotations

import copy
import hashlib
import json
import shutil
import xml.etree.ElementTree as ET

import numpy as np
import pytest
import yaml

from nerv.platform.registry.schema import BodySpec
from nerv_embodiment_compiler import (
    BUNDLE_FILENAMES,
    EmbodimentSpecV2,
    compile_embodiment,
    default_embodiments_root,
    discover_embodiments,
    gate_2b_official_upstream_cad_and_sha,
    gate_2c_openusd_pxr_stage_integrity,
    gate_5b_urdf_mjcf_fk_and_inertia_parity,
    gate_6_self_collision_free_stow,
    inspect_openusd_stage,
    load_embodiment_spec,
    project_body_yaml,
)
from nerv_runtime_sdk.dof import DoFPartitionSpec, opengl_to_opencv_extrinsics
from nerv_runtime_sdk.license_firewall import LicenseViolationError


def _load_tiago_raw() -> dict:
    path = default_embodiments_root() / "pal-tiago-pro" / "embodiment.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_compiler_is_deterministic_and_emits_exact_9_file_bundle(tmp_path):
    src_yaml = default_embodiments_root() / "pal-tiago-pro" / "embodiment.yaml"
    out_a = tmp_path / "run_a"
    out_b = tmp_path / "run_b"

    bundle_a = compile_embodiment(src_yaml, out_a)
    bundle_b = compile_embodiment(src_yaml, out_b)

    assert set(bundle_a.files.keys()) == set(BUNDLE_FILENAMES)
    assert set(bundle_b.files.keys()) == set(BUNDLE_FILENAMES)
    assert len(bundle_a.files) == 9
    for fname in BUNDLE_FILENAMES:
        assert (out_a / fname).read_bytes() == (out_b / fname).read_bytes(), f"Non-deterministic output: {fname}"

    # Verify XML/USD/JSON contracts on emitted files
    ET.parse(out_a / "model.xml")
    ET.parse(out_a / "model.urdf")
    ET.parse(out_a / "model.srdf")
    usd_bytes = (out_a / "model.usd").read_bytes()
    assert usd_bytes[:8] == b"PXR-USDC"
    usd_info = inspect_openusd_stage(out_a / "model.usd")
    assert usd_info["ok"] is True
    assert usd_info["mesh_prim_count"] >= 5
    assert usd_info["empty_mesh_prims"] == 0
    assert len(usd_info["articulation_root_prims"]) >= 1

    dof_doc = json.loads((out_a / "dof_partitions.json").read_text(encoding="utf-8"))
    DoFPartitionSpec.model_validate(dof_doc)

    cam_rig = json.loads((out_a / "camera_rig.json").read_text(encoding="utf-8"))
    np.testing.assert_allclose(
        np.asarray(cam_rig["T_opencv_rdf_from_opengl_rub"]),
        opengl_to_opencv_extrinsics(),
    )
    assert cam_rig["cameras"][0]["has_hardware_depth"] is True
    assert any(t.endswith("/depth") for t in cam_rig["cameras"][0]["mcap_topics"])


def test_spec_rejects_flu_handedness_inversion():
    raw = _load_tiago_raw()
    raw["torso"]["arm_mount_left_pos_m"] = [0.04, -0.19, 0.36]
    with pytest.raises(ValueError, match="FLU handedness"):
        EmbodimentSpecV2.model_validate(raw)


def test_spec_rejects_modality_dishonesty_depth_range_without_hardware_depth():
    raw = _load_tiago_raw()
    raw["cameras"][0]["has_hardware_depth"] = False
    raw["cameras"][0]["depth_range_m"] = [0.2, 5.0]
    with pytest.raises(ValueError, match="depth_range_m"):
        EmbodimentSpecV2.model_validate(raw)


def test_camera_rig_omits_depth_topic_when_has_hardware_depth_false(tmp_path):
    raw = _load_tiago_raw()
    raw["cameras"][0]["has_hardware_depth"] = False
    raw["cameras"][0]["depth_range_m"] = None
    spec = EmbodimentSpecV2.model_validate(raw)
    src_yaml = default_embodiments_root() / "pal-tiago-pro" / "embodiment.yaml"
    bundle = compile_embodiment(spec, tmp_path / "rgb_only", source_yaml_path=src_yaml)
    cam_rig = json.loads((bundle.output_dir / "camera_rig.json").read_text(encoding="utf-8"))
    head_cam = next(c for c in cam_rig["cameras"] if c["sensor_id"] == "camera:head")
    assert head_cam["has_hardware_depth"] is False
    assert head_cam["sensor_bundle_has_depth"] is False
    assert not any(t.endswith("/depth") for t in head_cam["mcap_topics"])


def test_spec_rejects_mismatched_dof_partition_joints():
    raw = _load_tiago_raw()
    raw["dof_partitions"]["groups"]["head"]["joints"] = ["head_pan"]
    with pytest.raises(ValueError, match="do not match slot joints"):
        EmbodimentSpecV2.model_validate(raw)


def test_spec_rejects_torso_payload_overrun():
    raw = _load_tiago_raw()
    raw["torso"]["max_payload_kg"] = 2.0
    with pytest.raises(ValueError, match="exceeds torso.max_payload_kg"):
        EmbodimentSpecV2.model_validate(raw)


def test_compiler_license_firewall_blocks_nc_and_quarantined_sources(tmp_path):
    raw_nc = _load_tiago_raw()
    raw_nc["provenance"]["spdx_license"] = "CC-BY-NC-4.0"
    raw_nc["provenance"]["upstream_sources"][0]["spdx_license"] = "CC-BY-NC-4.0"
    spec_nc = EmbodimentSpecV2.model_validate(raw_nc)
    with pytest.raises(LicenseViolationError) as exc_nc:
        compile_embodiment(spec_nc, tmp_path / "nc_out")
    assert exc_nc.value.exit_code == 42

    raw_q = copy.deepcopy(_load_tiago_raw())
    raw_q["provenance"]["upstream_sources"][0]["name"] = "agibot-g1"
    spec_q = EmbodimentSpecV2.model_validate(raw_q)
    with pytest.raises(LicenseViolationError) as exc_q:
        compile_embodiment(spec_q, tmp_path / "q_out")
    assert exc_q.value.exit_code == 42


def test_extends_inheritance_and_body_yaml_projection():
    dex3_path = default_embodiments_root() / "humanoid-unitree-g1-dex3" / "embodiment.yaml"
    spec = load_embodiment_spec(dex3_path)
    assert spec.embodiment_id == "humanoid-unitree-g1-dex3"
    assert spec.end_effectors["left"].kind == "dexterous_hand"
    assert len(spec.end_effectors["left"].joints) == 7
    assert spec.end_effectors["left"].tactile_taxels == 33
    assert len(spec.all_joints()) == 43

    projected = project_body_yaml(spec)
    body = BodySpec(**projected)
    assert body.name == "humanoid-unitree-g1-dex3"
    assert body.buses["sim"].provider == "kernel"


def test_discover_embodiments_lists_tier0_mature_fleet_without_xlerobot():
    fleet = discover_embodiments()
    expected = {
        "pal-tiago-pro",
        "rainbow-rby1",
        "humanoid-unitree-g1-wbc",
        "humanoid-unitree-g1-dex3",
    }
    assert expected <= set(fleet.keys())
    assert not any("xlerobot" in k.lower() for k in fleet)
    for emb_id in expected:
        assert fleet[emb_id]["bundle_complete"] is True
        assert fleet[emb_id]["body_yaml"] is not None


def test_compiler_fails_closed_on_missing_symlink_and_traversal_per_mesh_licenses(tmp_path):
    """Adversarial security tests for per_mesh_licenses staging (fail-closed on missing/symlink/traversal)."""
    src_tiago = default_embodiments_root() / "pal-tiago-pro"
    embs_root = tmp_path / "embs"
    embs_root.mkdir()

    def _fresh_copy(name: str):
        dst = embs_root / name
        shutil.copytree(src_tiago, dst)
        return dst

    # 1. Missing declared mesh file must fail closed (never silently downgrade file_path=None)
    missing_dir = _fresh_copy("case_missing")
    first_mesh_rel = load_embodiment_spec(missing_dir / "embodiment.yaml").provenance.per_mesh_licenses[0].file_path
    assert first_mesh_rel is not None
    (missing_dir / first_mesh_rel).unlink()
    with pytest.raises(LicenseViolationError) as exc_missing:
        compile_embodiment(missing_dir / "embodiment.yaml", tmp_path / "out_missing")
    assert exc_missing.value.exit_code == 42

    # 2a. Symlinked leaf mesh pointing outside embodiment dir must fail closed BEFORE .resolve()
    outside_mesh = tmp_path / "outside.obj"
    outside_bytes = b"v 0 0 0\nv 0.1 0 0\nv 0 0.1 0\nf 1 2 3\n"
    outside_mesh.write_bytes(outside_bytes)
    outside_sha = hashlib.sha256(outside_bytes).hexdigest()

    sym_leaf_dir = _fresh_copy("case_sym_leaf")
    leaf_path = sym_leaf_dir / first_mesh_rel
    leaf_path.unlink()
    leaf_path.symlink_to(outside_mesh)
    raw = yaml.safe_load((sym_leaf_dir / "embodiment.yaml").read_text(encoding="utf-8"))
    raw["provenance"]["per_mesh_licenses"][0]["sha256"] = outside_sha
    (sym_leaf_dir / "embodiment.yaml").write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    out_sym_leaf = tmp_path / "out_sym_leaf"
    with pytest.raises(LicenseViolationError) as exc_sym_leaf:
        compile_embodiment(sym_leaf_dir / "embodiment.yaml", out_sym_leaf)
    assert exc_sym_leaf.value.exit_code == 42
    assert not (out_sym_leaf / "meshes" / "outside.obj").exists()

    # 2b. Symlinked intermediate meshes/ directory must fail closed
    ext_meshes_dir = tmp_path / "external_meshes"
    shutil.copytree(src_tiago / "meshes", ext_meshes_dir)
    sym_dir = _fresh_copy("case_sym_dir")
    shutil.rmtree(sym_dir / "meshes")
    (sym_dir / "meshes").symlink_to(ext_meshes_dir)
    with pytest.raises(LicenseViolationError) as exc_sym_dir:
        compile_embodiment(sym_dir / "embodiment.yaml", tmp_path / "out_sym_dir")
    assert exc_sym_dir.value.exit_code == 42

    # 3a. '../' path traversal outside embodiment directory must fail closed
    secret_mesh = embs_root / "secret.obj"
    secret_mesh.write_bytes(outside_bytes)
    trav_dir = _fresh_copy("case_traversal")
    raw_t = yaml.safe_load((trav_dir / "embodiment.yaml").read_text(encoding="utf-8"))
    raw_t["provenance"]["per_mesh_licenses"][0]["file_path"] = "../secret.obj"
    raw_t["provenance"]["per_mesh_licenses"][0]["sha256"] = outside_sha
    (trav_dir / "embodiment.yaml").write_text(yaml.safe_dump(raw_t, sort_keys=False), encoding="utf-8")
    out_trav = tmp_path / "out_trav"
    with pytest.raises(LicenseViolationError) as exc_trav:
        compile_embodiment(trav_dir / "embodiment.yaml", out_trav)
    assert exc_trav.value.exit_code == 42
    assert not (out_trav / "meshes" / "secret.obj").exists()

    # 3b. Absolute file_path must fail closed
    abs_dir = _fresh_copy("case_abs")
    raw_a = yaml.safe_load((abs_dir / "embodiment.yaml").read_text(encoding="utf-8"))
    raw_a["provenance"]["per_mesh_licenses"][0]["file_path"] = str(outside_mesh)
    raw_a["provenance"]["per_mesh_licenses"][0]["sha256"] = outside_sha
    (abs_dir / "embodiment.yaml").write_text(yaml.safe_dump(raw_a, sort_keys=False), encoding="utf-8")
    with pytest.raises(LicenseViolationError) as exc_abs:
        compile_embodiment(abs_dir / "embodiment.yaml", tmp_path / "out_abs")
    assert exc_abs.value.exit_code == 42

    # 4. In-memory spec declaring file_path without source_yaml_path must fail closed
    in_mem_spec = EmbodimentSpecV2.model_validate(_load_tiago_raw())
    with pytest.raises(LicenseViolationError) as exc_no_src:
        compile_embodiment(in_mem_spec, tmp_path / "out_no_src")
    assert exc_no_src.value.exit_code == 42


def test_load_embodiment_spec_hardens_extends_against_symlink_escape_and_cycles(tmp_path):
    """Adversarial hardening for load_embodiment_spec() extends resolution."""
    embs_root = tmp_path / "embs"
    embs_root.mkdir()
    outside_yaml = tmp_path / "outside.yaml"
    outside_yaml.write_text(
        (default_embodiments_root() / "humanoid-unitree-g1-wbc" / "embodiment.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    # 1. Path escape above embodiments root (../../outside.yaml)
    esc_dir = embs_root / "escape-child"
    esc_dir.mkdir()
    (esc_dir / "embodiment.yaml").write_text("extends: ../../outside.yaml\nembodiment_id: escape-child\n", encoding="utf-8")
    with pytest.raises(ValueError, match="escapes allowed embodiments root"):
        load_embodiment_spec(esc_dir / "embodiment.yaml")

    # 2. Absolute extends path
    abs_dir = embs_root / "abs-child"
    abs_dir.mkdir()
    (abs_dir / "embodiment.yaml").write_text(f"extends: {outside_yaml}\nembodiment_id: abs-child\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Absolute extends path"):
        load_embodiment_spec(abs_dir / "embodiment.yaml")

    # 3. Symlinked parent YAML inside embodiments root
    sym_parent_dir = embs_root / "sym-parent"
    sym_parent_dir.mkdir()
    (sym_parent_dir / "embodiment.yaml").symlink_to(outside_yaml)
    sym_child_dir = embs_root / "sym-child"
    sym_child_dir.mkdir()
    (sym_child_dir / "embodiment.yaml").write_text("extends: ../sym-parent/embodiment.yaml\n", encoding="utf-8")
    with pytest.raises(ValueError, match="forbidden symlink"):
        load_embodiment_spec(sym_child_dir / "embodiment.yaml")

    # 4. Cyclic extends (A -> B -> A)
    cyc_a = embs_root / "cyc-a"
    cyc_b = embs_root / "cyc-b"
    cyc_a.mkdir()
    cyc_b.mkdir()
    (cyc_a / "embodiment.yaml").write_text("extends: ../cyc-b/embodiment.yaml\n", encoding="utf-8")
    (cyc_b / "embodiment.yaml").write_text("extends: ../cyc-a/embodiment.yaml\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Cyclic embodiment extends"):
        load_embodiment_spec(cyc_a / "embodiment.yaml")


@pytest.mark.parametrize(
    ("emb_id", "min_mesh_count"),
    [
        ("pal-tiago-pro", 35),
        ("rainbow-rby1", 40),
        ("humanoid-unitree-g1-wbc", 30),
        ("humanoid-unitree-g1-dex3", 45),
    ],
)
def test_compiled_tier0_models_wire_audited_official_cad_meshes(emb_id: str, min_mesh_count: int):
    """Compiled MJCF must bind official vendor CAD meshes in <asset> and visual <geom> with zero proxies."""
    compiled_dir = default_embodiments_root() / emb_id / "compiled"
    root = ET.parse(compiled_dir / "model.xml").getroot()
    declared_meshes = {el.attrib["name"]: el.attrib["file"] for el in root.findall("./asset/mesh")}
    assert len(declared_meshes) >= min_mesh_count
    for mesh_name, rel_file in declared_meshes.items():
        assert rel_file.startswith("meshes/") and rel_file.lower().endswith((".stl", ".obj"))
        assert (compiled_dir / rel_file).is_file()
        bound_geoms = [g for g in root.findall(".//geom") if g.attrib.get("mesh") == mesh_name]
        assert bound_geoms, f"Declared mesh {mesh_name!r} is not bound to any geom in {emb_id}/model.xml"


def test_gate2b_rejects_placeholder_sha_and_visual_capsule_proxy(tmp_path):
    """Adversarial G2b test: placeholder commit strings and visual capsule proxies MUST fail."""
    src = default_embodiments_root() / "pal-tiago-pro"
    dst = tmp_path / "adv_g2b"
    shutil.copytree(src, dst)

    # Case 1: placeholder commit string fails G2b
    raw = yaml.safe_load((dst / "embodiment.yaml").read_text(encoding="utf-8"))
    raw["provenance"]["upstream_sources"][0]["commit"] = "official-main"
    spec_bad_sha = EmbodimentSpecV2.model_validate(raw)
    res_sha = gate_2b_official_upstream_cad_and_sha(spec_bad_sha, dst / "compiled")
    assert res_sha.passed is False
    assert any("40-char lowercase hex" in msg for msg in res_sha.failures)

    # Case 2: injecting a visual capsule proxy into model.xml fails G2b
    spec_ok = load_embodiment_spec(src / "embodiment.yaml")
    xml_path = dst / "compiled" / "model.xml"
    xml_txt = xml_path.read_text(encoding="utf-8")
    xml_txt = xml_txt.replace(
        '<geom name="',
        '<geom name="proxy_capsule_cheat" class="pal_tiago_pro_visual" type="capsule" size="0.05 0.2" />\n      <geom name="',
        1,
    )
    xml_path.write_text(xml_txt, encoding="utf-8")
    res_proxy = gate_2b_official_upstream_cad_and_sha(spec_ok, dst / "compiled")
    assert res_proxy.passed is False
    assert any("capsule" in msg.lower() for msg in res_proxy.failures)


def test_gate2c_rejects_empty_xform_only_usd(tmp_path):
    """Adversarial G2c test: an empty Xform-only ASCII USDA placeholder MUST fail."""
    src = default_embodiments_root() / "pal-tiago-pro"
    dst = tmp_path / "adv_g2c"
    shutil.copytree(src, dst)
    spec = load_embodiment_spec(dst / "embodiment.yaml")
    (dst / "compiled" / "model.usd").write_text(
        '#usda 1.0\n(\n  upAxis = "Z"\n  metersPerUnit = 1.0\n)\n'
        'def Xform "pal_tiago_pro" (prepend apiSchemas = ["PhysicsArticulationRootAPI"]) {}\n',
        encoding="utf-8",
    )
    res = gate_2c_openusd_pxr_stage_integrity(spec, dst / "compiled")
    assert res.passed is False
    assert res.metrics["mesh_prim_count"] == 0
    assert any("UsdGeom.Mesh" in msg for msg in res.failures)


def test_gate5b_rejects_fk_drift_and_mass_drift(tmp_path):
    """Adversarial G5b test: >0.5 mm FK drift or >1% mass drift between model.urdf and model.xml MUST fail."""
    src = default_embodiments_root() / "rainbow-rby1"
    dst = tmp_path / "adv_g5b"
    shutil.copytree(src, dst)
    spec = load_embodiment_spec(dst / "embodiment.yaml")

    # Tamper URDF mass and joint origin xyz by +5 mm
    urdf_path = dst / "compiled" / "model.urdf"
    urdf_root = ET.parse(urdf_path).getroot()
    first_mass = urdf_root.find(".//link/inertial/mass")
    assert first_mass is not None
    first_mass.attrib["value"] = str(float(first_mass.attrib["value"]) * 1.50)
    for j_el in urdf_root.findall("joint"):
        if j_el.attrib.get("name") == "right_arm_0":
            orig = j_el.find("origin")
            assert orig is not None
            xyz = [float(x) for x in orig.attrib["xyz"].split()]
            xyz[0] += 0.005  # +5 mm drift (> 0.5 mm threshold!)
            orig.attrib["xyz"] = " ".join(f"{v:.6g}" for v in xyz)
            break
    urdf_path.write_text(ET.tostring(urdf_root, encoding="unicode"), encoding="utf-8")

    res = gate_5b_urdf_mjcf_fk_and_inertia_parity(spec, dst / "compiled")
    assert res.passed is False
    assert res.metrics["max_ee_fk_err_mm"] > 0.5
    assert res.metrics["total_mass_rel_err_pct"] > 1.0


def test_gate6_rejects_illegitimate_cross_limb_exclude_and_default_pose_collision(tmp_path):
    """Adversarial G6 test: distant cross-limb excludes and default-pose penetrations MUST fail closed."""
    src = default_embodiments_root() / "humanoid-unitree-g1-dex3"
    dst = tmp_path / "adv_g6"
    shutil.copytree(src, dst)
    spec = load_embodiment_spec(dst / "embodiment.yaml")

    # Case 1: Injecting an illegitimate cross-limb <exclude> (hand <-> hip, graph dist >= 4) must fail G6
    xml_path = dst / "compiled" / "model.xml"
    xml_root = ET.parse(xml_path).getroot()
    contact_el = xml_root.find("contact")
    if contact_el is None:
        contact_el = ET.SubElement(xml_root, "contact")
    ET.SubElement(
        contact_el,
        "exclude",
        {"body1": "left_hip_roll_link", "body2": "left_hand_thumb_2_link"},
    )
    xml_path.write_text(ET.tostring(xml_root, encoding="unicode"), encoding="utf-8")
    res_exc = gate_6_self_collision_free_stow(spec, dst / "compiled")
    assert res_exc.passed is False
    assert res_exc.metrics["illegitimate_exclude_count"] >= 1
    assert any("Illegitimate distant cross-limb" in msg for msg in res_exc.failures)

    # Case 2: Colliding default_posture_rad (thumbs stabbing thighs) must fail G6 even if stow is clean
    dst2 = tmp_path / "adv_g6_pose"
    shutil.copytree(src, dst2)
    raw = yaml.safe_load((dst2 / "embodiment.yaml").read_text(encoding="utf-8"))
    raw["kinematics"]["default_posture_rad"].update(
        {
            "left_shoulder_pitch_joint": 0.25,
            "left_shoulder_roll_joint": 0.06,
            "left_elbow_joint": 1.15,
            "right_shoulder_pitch_joint": 0.25,
            "right_shoulder_roll_joint": -0.06,
            "right_elbow_joint": 1.15,
        }
    )
    spec_bad_pose = EmbodimentSpecV2.model_validate(raw)
    res_pose = gate_6_self_collision_free_stow(spec_bad_pose, dst2 / "compiled")
    assert res_pose.passed is False
    assert res_pose.metrics["default_self_collision_count"] > 0
    assert any("default posture" in msg for msg in res_pose.failures)
