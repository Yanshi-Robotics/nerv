"""Failure-first adversarial tests for LicenseFirewall (exit 42) and check_v2_program_state.py."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from nerv_runtime_sdk.license_firewall import (
    COMMERCIAL_SPDX_ALLOWLIST,
    LICENSE_VIOLATION_EXIT_CODE,
    QUARANTINED_NC_SOURCES,
    LicenseFirewall,
    LicenseViolationError,
    ProvenanceAssetRecord,
    verify_provenance_cli,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
STATE_SCRIPT = REPO_ROOT / "scripts" / "check_v2_program_state.py"
PROGRAM_STATE = (
    Path.home() / ".nerv" / "dev-v2" / "worktrees" / "nerv-main" / "docs" / "v2.0-program" / "STATE.json"
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_license_firewall_allowlist_and_clean_on_disk_verification(tmp_path):
    assert COMMERCIAL_SPDX_ALLOWLIST == frozenset(
        {"CC0-1.0", "CC-BY-4.0", "CC-BY-3.0", "Apache-2.0", "MIT", "BSD-2-Clause", "BSD-3-Clause"}
    )
    assert QUARANTINED_NC_SOURCES >= {
        "behavior-1k",
        "replicacad",
        "robocasa365_v1",
        "agibot-g1",
        "agibot-world",
        "galaxea-open-world",
        "unitree-g1-inspire",
        "dex-urdf-inspire",
    }

    records = []
    clean_sources = [
        ("polyhaven", "CC0-1.0"),
        ("robocasa365_clean_v1", "CC-BY-4.0"),
        ("objaverse_audited", "CC-BY-3.0"),
        ("pal-tiago-pro", "Apache-2.0"),
        ("i2rt-yam", "MIT"),
        ("robotiq-2f85", "BSD-2-Clause"),
        ("humanoid-unitree-g1", "BSD-3-Clause"),
    ]
    for idx, (source, spdx) in enumerate(clean_sources):
        asset_file = tmp_path / f"asset_{idx}.obj"
        payload = f"mesh-{source}-{idx}".encode()
        asset_file.write_bytes(payload)
        records.append(
            ProvenanceAssetRecord(
                asset_id=f"{source}_mesh_{idx}",
                layer="prop",
                source=source,
                spdx_license=spdx,
                sha256=_sha256_bytes(payload),
                file_path=asset_file.name,
            )
        )

    report = LicenseFirewall.audit_manifest(records, target_pool="commercial_clean", base_dir=tmp_path)
    assert report.ok is True
    assert report.checked_count == 7
    assert report.verified_hashes == 7


@pytest.mark.parametrize("nc_source", sorted(QUARANTINED_NC_SOURCES))
def test_license_firewall_blocks_every_quarantined_nc_source_even_with_spoofed_spdx(nc_source):
    rec = ProvenanceAssetRecord(
        asset_id="spoofed_asset",
        layer="scene",
        source=nc_source,
        spdx_license="CC-BY-4.0",  # Adversarial license spoofing!
        sha256="a" * 64,
    )
    with pytest.raises(LicenseViolationError) as exc_info:
        LicenseFirewall.audit_manifest([rec], target_pool="commercial_clean")
    assert exc_info.value.EXIT_CODE == 42
    assert exc_info.value.exit_code == LICENSE_VIOLATION_EXIT_CODE

    # Allowed inside quarantined research_nc_eval_only pool when hash format is valid.
    eval_report = LicenseFirewall.audit_manifest([rec], target_pool="research_nc_eval_only")
    assert eval_report.ok is True


@pytest.mark.parametrize("bad_spdx", ["CC-BY-NC-4.0", "CC-BY-NC-SA-4.0", "CC-BY-ND-4.0", "GPL-3.0", "Proprietary"])
def test_license_firewall_rejects_disallowed_spdx_with_exit_code_42(bad_spdx):
    rec = ProvenanceAssetRecord(
        asset_id="mesh_01",
        source="custom_vendor",
        spdx_license=bad_spdx,
        sha256="b" * 64,
    )
    with pytest.raises(LicenseViolationError) as exc_info:
        LicenseFirewall.audit_manifest([rec], target_pool="commercial_clean")
    assert exc_info.value.EXIT_CODE == 42


def test_license_firewall_tampered_sha256_rejected_in_both_pools_and_cli_exit_42(tmp_path):
    mesh = tmp_path / "sofa.obj"
    mesh.write_bytes(b"original-sofa-mesh")
    good_sha = _sha256_bytes(b"original-sofa-mesh")

    clean_manifest = tmp_path / "clean_manifest.json"
    clean_manifest.write_text(
        json.dumps(
            {
                "records": [
                    {
                        "asset_id": "sofa_01",
                        "layer": "prop",
                        "source": "polyhaven",
                        "spdx_license": "CC0-1.0",
                        "sha256": good_sha,
                        "file_path": "sofa.obj",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # Clean CLI invocation -> exit 0.
    assert verify_provenance_cli(["--manifest", str(clean_manifest)]) == 0
    proc_ok = subprocess.run(
        [sys.executable, "-B", "-m", "nerv_runtime_sdk.license_firewall", "--manifest", str(clean_manifest)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr

    # Tamper 1 byte -> rejected in BOTH commercial_clean and research_nc_eval_only, CLI exits 42!
    mesh.write_bytes(b"tampered-sofa-mesh")
    for pool in ("commercial_clean", "research_nc_eval_only"):
        assert verify_provenance_cli(["--manifest", str(clean_manifest), "--target-pool", pool]) == 42

    proc_tamper = subprocess.run(
        [sys.executable, "-B", "-m", "nerv_runtime_sdk.license_firewall", "--manifest", str(clean_manifest)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc_tamper.returncode == 42

    # NC source in CLI -> exits 42!
    nc_manifest = tmp_path / "nc_manifest.json"
    nc_manifest.write_text(
        json.dumps(
            [
                {
                    "asset_id": "chair_nc",
                    "source": "replicacad",
                    "spdx_license": "CC-BY-NC-4.0",
                    "sha256": "c" * 64,
                }
            ]
        ),
        encoding="utf-8",
    )
    proc_nc = subprocess.run(
        [sys.executable, "-B", "-m", "nerv_runtime_sdk.license_firewall", "--manifest", str(nc_manifest)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc_nc.returncode == 42


def test_license_firewall_blocks_path_traversal_and_symlinks_with_exit_42(tmp_path):
    base = tmp_path / "assets_root"
    base.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"outside-secret")
    outside_sha = _sha256_bytes(b"outside-secret")

    # Adversarial 1: Relative '../' path traversal escaping base_dir -> exit 42!
    traversal_rec = ProvenanceAssetRecord(
        asset_id="escape_rel",
        source="polyhaven",
        spdx_license="CC0-1.0",
        sha256=outside_sha,
        file_path="../secret.txt",
    )
    with pytest.raises(LicenseViolationError) as exc_rel:
        LicenseFirewall.audit_manifest([traversal_rec], target_pool="commercial_clean", base_dir=base)
    assert exc_rel.value.EXIT_CODE == 42

    # Adversarial 2: Absolute path outside base_dir -> exit 42!
    abs_rec = ProvenanceAssetRecord(
        asset_id="escape_abs",
        source="polyhaven",
        spdx_license="CC0-1.0",
        sha256=outside_sha,
        file_path=str(outside),
    )
    with pytest.raises(LicenseViolationError) as exc_abs:
        LicenseFirewall.audit_manifest([abs_rec], target_pool="commercial_clean", base_dir=base)
    assert exc_abs.value.EXIT_CODE == 42

    # Adversarial 3: Leaf symlink inside base_dir -> exit 42!
    real_mesh = base / "real.obj"
    real_mesh.write_bytes(b"mesh-bytes")
    real_sha = _sha256_bytes(b"mesh-bytes")
    leaf_link = base / "leaf_link.obj"
    leaf_link.symlink_to(real_mesh)
    leaf_rec = ProvenanceAssetRecord(
        asset_id="leaf_symlink",
        source="polyhaven",
        spdx_license="CC0-1.0",
        sha256=real_sha,
        file_path="leaf_link.obj",
    )
    with pytest.raises(LicenseViolationError) as exc_leaf:
        LicenseFirewall.audit_manifest([leaf_rec], target_pool="commercial_clean", base_dir=base)
    assert exc_leaf.value.EXIT_CODE == 42

    # Adversarial 4: Intermediate symlink directory inside base_dir -> exit 42!
    real_sub = base / "real_sub"
    real_sub.mkdir()
    nested = real_sub / "part.obj"
    nested.write_bytes(b"part-bytes")
    link_sub = base / "link_sub"
    link_sub.symlink_to(real_sub)
    inter_rec = ProvenanceAssetRecord(
        asset_id="inter_symlink",
        source="polyhaven",
        spdx_license="CC0-1.0",
        sha256=_sha256_bytes(b"part-bytes"),
        file_path="link_sub/part.obj",
    )
    with pytest.raises(LicenseViolationError) as exc_inter:
        LicenseFirewall.audit_manifest([inter_rec], target_pool="commercial_clean", base_dir=base)
    assert exc_inter.value.EXIT_CODE == 42

    # Verify CLI also exits 42 on traversal and symlink manifests.
    cli_manifest = base / "bad_paths.json"
    cli_manifest.write_text(json.dumps([traversal_rec.model_dump()]), encoding="utf-8")
    assert verify_provenance_cli(["--manifest", str(cli_manifest), "--base-dir", str(base)]) == 42
    cli_sym = base / "sym_paths.json"
    cli_sym.write_text(json.dumps([inter_rec.model_dump()]), encoding="utf-8")
    assert verify_provenance_cli(["--manifest", str(cli_sym), "--base-dir", str(base)]) == 42


def test_check_v2_program_state_passes_real_worktree_and_catches_all_tampering(tmp_path):
    # 1. Real worktree passes against program STATE.json (if STATE.json present on host).
    if PROGRAM_STATE.is_file():
        real_run = subprocess.run(
            [
                sys.executable,
                "-B",
                str(STATE_SCRIPT),
                "--state",
                str(PROGRAM_STATE),
                "--repo-root",
                str(REPO_ROOT),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert real_run.returncode == 0, real_run.stderr

    # 2. Construct synthetic repo with 14 G1 locked files + 1 frozen contract + clean platform.
    mock_repo = tmp_path / "mock_repo"
    (mock_repo / "src" / "nerv" / "platform").mkdir(parents=True)
    (mock_repo / "src" / "nerv" / "platform" / "clean.py").write_text(
        "# mujoco comment is ignored\nVALUE = 'generic_transport'\n",
        encoding="utf-8",
    )
    locked_keys = [
        "body/balance.py",
        "body/families/humanoid.py",
        "body/stopping.py",
        "body/bus_zmq.py",
        "runtime/builtin.py",
        "world/mujoco_node.py",
        "world/composition.py",
        "world/bus_server.py",
        "world/clearance.py",
        "body/sensor_state.py",
        "world/camera_metadata.py",
        "world/robot_camera_mounts.py",
        "world/own_camera_geometry.py",
        "bodies/humanoid-unitree-g1/body.yaml",
    ]
    baseline = {}
    for key in locked_keys:
        target = mock_repo / key if key.startswith("bodies/") else mock_repo / "src" / "nerv" / key
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = f"locked-{key}\n".encode()
        target.write_bytes(payload)
        baseline[key] = _sha256_bytes(payload)

    contract_rel = "packages/nerv-runtime-sdk/src/nerv_runtime_sdk/dof.py"
    contract_file = mock_repo / contract_rel
    contract_file.parent.mkdir(parents=True, exist_ok=True)
    contract_file.write_bytes(b"DOF_LOCK_ORDER = ()\n")
    state_file = tmp_path / "STATE.json"
    state_file.write_text(
        json.dumps(
            {
                "g1_locked_files_baseline_sha256": baseline,
                "frozen_contracts_sha256": {contract_rel: _sha256_bytes(b"DOF_LOCK_ORDER = ()\n")},
            }
        ),
        encoding="utf-8",
    )

    def _run_validator():
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(STATE_SCRIPT),
                "--state",
                str(state_file),
                "--repo-root",
                str(mock_repo),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )

    assert _run_validator().returncode == 0

    # Adversarial A: Tamper 1 G1 locked file -> non-zero exit.
    g1_yaml = mock_repo / "bodies/humanoid-unitree-g1/body.yaml"
    orig_yaml = g1_yaml.read_bytes()
    g1_yaml.write_bytes(orig_yaml + b"# tampered\n")
    res_g1 = _run_validator()
    assert res_g1.returncode != 0 and "body.yaml" in res_g1.stderr
    g1_yaml.write_bytes(orig_yaml)

    # Adversarial B: Tamper frozen contract -> non-zero exit.
    contract_file.write_bytes(b"DOF_LOCK_ORDER = ('mutated',)\n")
    res_frozen = _run_validator()
    assert res_frozen.returncode != 0 and "Frozen contract SHA-256 mismatch" in res_frozen.stderr
    contract_file.write_bytes(b"DOF_LOCK_ORDER = ()\n")

    # Adversarial C: Forbidden keyword leakage in src/nerv/platform/ (including snake_case & version suffixes) -> non-zero exit.
    (mock_repo / "src" / "nerv" / "platform" / "yaml_ok.py").write_text(
        "import yaml\nCONFIG_FILE = 'body.yaml'\n",
        encoding="utf-8",
    )
    assert _run_validator().returncode == 0

    adversarial_leaks = [
        "def mujoco_sim(): return 1\n",
        "ROBOT = 'tiago_pro'\n",
        "def g1_locomotion_policy(): return 1\n",
        "def xlerobot_serial_hal(): return 1\n",
        "ROBOT = 'franka_fr3_duo'\n",
        "PACK = 'robocasa365_clean_v1'\n",
        "SIM = 'maniskill3'\n",
        "def real2sim_pipeline(): return 1\n",
        "SCENE = 'normal_apt'\n",
        "FMT = 'mcap'\n",
        "CAM = 'orbbec'\n",
        "CAM = 'realsense'\n",
    ]
    leak = mock_repo / "src" / "nerv" / "platform" / "leak.py"
    for snippet in adversarial_leaks:
        leak.write_text(snippet, encoding="utf-8")
        res_leak = _run_validator()
        assert res_leak.returncode != 0, f"Bypassed cleanliness gate: {snippet!r}"
    leak.unlink()

    # launcher.py narrow MUJOCO_GL env-var allowlist passes, but injecting mujoco_sim still fails.
    launcher = mock_repo / "src" / "nerv" / "platform" / "launcher.py"
    launcher.write_text('SAFE = ("MUJOCO_GL", "MUJOCO_EGL_DEVICE_ID")\n', encoding="utf-8")
    assert _run_validator().returncode == 0
    launcher.write_text('SAFE = ("MUJOCO_GL", "mujoco_sim")\n', encoding="utf-8")
    assert _run_validator().returncode != 0
    launcher.unlink()

    # Adversarial D: __pycache__ / .venv / .ruff_cache / node_modules pollution -> non-zero exit.
    for bad_dir in ("__pycache__", ".venv", ".ruff_cache", "node_modules"):
        polluted = mock_repo / bad_dir
        polluted.mkdir()
        res_polluted = _run_validator()
        assert res_polluted.returncode != 0 and bad_dir in res_polluted.stderr
        polluted.rmdir()

    assert _run_validator().returncode == 0
