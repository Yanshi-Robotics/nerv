"""End-to-end 10-Gate onboarding qualification tests for all 4 Tier-0 commercial fleet embodiments."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

import pytest
import yaml

from nerv.platform.registry.schema import BodySpec
from nerv_embodiment_compiler import (
    BUNDLE_FILENAMES,
    default_embodiments_root,
    gate_1_spdx_provenance,
    load_embodiment_spec,
    run_all_gates,
)
from nerv_runtime_sdk.dof import DoFGroup

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    "emb_id",
    [
        "pal-tiago-pro",
        "rainbow-rby1",
        "humanoid-unitree-g1-wbc",
        "humanoid-unitree-g1-dex3",
    ],
)
def test_tier0_embodiment_passes_all_10_onboarding_gates(emb_id: str):
    emb_dir = default_embodiments_root() / emb_id
    assert (emb_dir / "embodiment.yaml").is_file()
    assert (emb_dir / "body.yaml").is_file()
    assert (emb_dir / "LICENSE").is_file()
    for fname in BUNDLE_FILENAMES:
        assert (emb_dir / "compiled" / fname).is_file(), f"Missing {fname} for {emb_id}"

    # Verify projected body.yaml loads cleanly into NERV BodySpec
    body_doc = yaml.safe_load((emb_dir / "body.yaml").read_text(encoding="utf-8"))
    body = BodySpec(**body_doc)
    assert body.name == emb_id

    report = run_all_gates(emb_dir, repo_root=REPO_ROOT)
    assert len(report.gates) == 10
    for gid, gr in report.gates.items():
        assert gr.passed, f"{emb_id} failed {gid}: {gr.failures}"
    assert report.ok is True
    assert report.gates["G2b_official_upstream_cad_and_sha"].metrics["visual_capsule_proxy_count"] == 0
    assert report.gates["G2c_openusd_pxr_stage_integrity"].metrics["mesh_prim_count"] >= 5
    assert report.gates["G5b_urdf_mjcf_fk_and_inertia_parity"].metrics["max_ee_fk_err_mm"] <= 0.5


def test_pal_tiago_pro_tier0_physical_contracts():
    emb_dir = default_embodiments_root() / "pal-tiago-pro"
    spec = load_embodiment_spec(emb_dir / "embodiment.yaml")
    reach = json.loads((emb_dir / "compiled" / "reachability_profile.json").read_text(encoding="utf-8"))
    cams = json.loads((emb_dir / "compiled" / "camera_rig.json").read_text(encoding="utf-8"))

    assert spec.base.kinematic_class == "holonomic_omni"
    assert len(spec.base.wheel_joints) == 4
    assert spec.base.width_m == pytest.approx(0.497)
    assert spec.torso.lift_stroke_m == pytest.approx(0.35)
    assert reach["doorway_clearance"]["bathroom_door_0p72m_margin_per_side_mm"] == pytest.approx(111.5)
    assert reach["doorway_clearance"]["clears_0p72m_bathroom_door"] is True
    assert reach["normal_apt_summary"]["standing_pass_count"] == 10
    assert reach["normal_apt_summary"]["total_tasks"] == 10
    assert any(c["sensor_id"] == "camera:head" and c["has_hardware_depth"] for c in cams["cameras"])


def test_rainbow_rby1_tier0_physical_contracts_and_per_mesh_spdx():
    emb_dir = default_embodiments_root() / "rainbow-rby1"
    spec = load_embodiment_spec(emb_dir / "embodiment.yaml")
    reach = json.loads((emb_dir / "compiled" / "reachability_profile.json").read_text(encoding="utf-8"))
    prov = json.loads((emb_dir / "compiled" / "provenance.json").read_text(encoding="utf-8"))

    assert spec.base.width_m == pytest.approx(0.60)
    assert len(spec.torso.joints) == 6
    assert reach["doorway_clearance"]["bathroom_door_0p72m_margin_per_side_mm"] == pytest.approx(60.0)
    assert reach["doorway_clearance"]["clears_0p72m_bathroom_door"] is True
    assert reach["normal_apt_summary"]["standing_pass_count"] == 10
    assert len(prov["per_mesh_licenses"]) >= 40
    assert all(m["spdx_license"] == "Apache-2.0" for m in prov["per_mesh_licenses"])
    assert prov["firewall_audit"]["verified_hashes"] == 8 + len(prov["per_mesh_licenses"])
    for m in prov["per_mesh_licenses"]:
        assert (emb_dir / "compiled" / m["file_path"]).is_file()


def test_unitree_g1_wbc_and_dex3_always_on_legs_and_clearance():
    for emb_id, expected_joints in (("humanoid-unitree-g1-wbc", 29), ("humanoid-unitree-g1-dex3", 43)):
        emb_dir = default_embodiments_root() / emb_id
        spec = load_embodiment_spec(emb_dir / "embodiment.yaml")
        reach = json.loads((emb_dir / "compiled" / "reachability_profile.json").read_text(encoding="utf-8"))

        assert spec.provenance.spdx_license == "BSD-3-Clause"
        assert spec.dof_partitions.always_on_groups == [DoFGroup.LEGS_WBC]
        assert spec.dof_partitions.groups[DoFGroup.LEGS_WBC].always_on is True
        assert len(spec.all_joints()) == expected_joints
        assert reach["doorway_clearance"]["bathroom_door_0p72m_margin_per_side_mm"] == pytest.approx(137.0)
        assert reach["doorway_clearance"]["clears_0p72m_bathroom_door"] is True
        assert reach["normal_apt_summary"]["total_capable_count"] == 10


def test_gate1_detects_tampered_compiled_bundle_file(tmp_path):
    src = default_embodiments_root() / "pal-tiago-pro"
    dst = tmp_path / "pal-tiago-pro"
    shutil.copytree(src, dst)
    # Tamper model.usd after compilation
    (dst / "compiled" / "model.usd").write_text("#usda 1.0\n# tampered\n", encoding="utf-8")
    spec = load_embodiment_spec(dst / "embodiment.yaml")
    res = gate_1_spdx_provenance(spec, dst, dst / "compiled")
    assert res.passed is False
    assert any("SHA-256 tamper" in msg for msg in res.failures)
