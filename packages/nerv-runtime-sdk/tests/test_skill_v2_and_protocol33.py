"""Failure-first unit and adversarial tests for SkillPackage v2 and Protocol 3.3 BodyNode."""
from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from nerv_runtime_sdk import (
    PROTOCOL_MAJOR,
    PROTOCOL_MINOR,
    DoFGroup,
    RuntimeManifest,
    SkillIntegrityError,
    SkillLifecycleState,
    SkillPackageManifest,
    SkillReloadRequest,
    SkillReloadResult,
    SkillRuntimeKind,
    SkillSafetyEnvelope,
    check_peer_protocol,
    compute_tree_sha256,
    is_protocol_compatible,
)
from nerv_runtime_sdk.control import StopFlag
from nerv_runtime_sdk.node import BodyNode, build_app


def _build_skill_dir(tmp_path, *, skill_id: str = "pick_mug", version: str = "1.0.0"):
    pkg_dir = tmp_path / skill_id / version
    art_dir = pkg_dir / "artifacts"
    art_dir.mkdir(parents=True)
    (pkg_dir / "SKILL.md").write_text("# Pick Mug\nOperational card.\n", encoding="utf-8")
    (art_dir / "policy.onnx").write_bytes(b"ONNX-MOCK-WEIGHTS-V1")
    tree = compute_tree_sha256(pkg_dir)
    manifest = SkillPackageManifest(
        skill_id=skill_id,
        version=version,
        display_name="Pick Mug",
        summary="Grasp a mug on a kitchen counter.",
        runtime_kind=SkillRuntimeKind.EXPLOY_ONNX,
        entrypoint="artifacts/policy.onnx",
        control_rate_hz=50.0,
        required_dof_groups=[DoFGroup.RIGHT_GRIPPER, DoFGroup.RIGHT_ARM],
        embodiment_compat=["pal-tiago-pro", "rainbow-rby1"],
        preconditions=["mug_visible_in_head_cam"],
        postconditions=["mug_lifted_5cm"],
        safety_envelope=SkillSafetyEnvelope(max_duration_s=30.0, deadman_ttl_ms=400.0),
        provenance_spdx="Apache-2.0",
        sha256_tree=tree,
    )
    (pkg_dir / "skill.json").write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    return pkg_dir, manifest


def test_skill_v2_runtime_kinds_and_sha256_tree_verification(tmp_path):
    assert {k.value for k in SkillRuntimeKind} == {
        "parametric",
        "ibvs",
        "onnx_rl",
        "exploy_onnx",
        "lerobot_vla",
        "wam",
        "composite_bt",
    }

    pkg_dir, manifest = _build_skill_dir(tmp_path)
    # Canonical DoF ordering synced onto safety_envelope.
    assert manifest.required_dof_groups == (DoFGroup.RIGHT_ARM, DoFGroup.RIGHT_GRIPPER)
    assert manifest.safety_envelope.required_dof_groups == (DoFGroup.RIGHT_ARM, DoFGroup.RIGHT_GRIPPER)

    verified = manifest.verify_tree(pkg_dir, strict_no_extra_files=True)
    assert set(verified) == {"SKILL.md", "artifacts/policy.onnx"}

    # Adversarial 1: Unexpected extra file caught under strict mode.
    extra = pkg_dir / "artifacts" / "rogue.bin"
    extra.write_bytes(b"untracked")
    with pytest.raises(SkillIntegrityError, match="Unexpected unverified file"):
        manifest.verify_tree(pkg_dir, strict_no_extra_files=True)
    extra.unlink()

    # Adversarial 2: 1-byte tamper in ONNX weights rejected!
    (pkg_dir / "artifacts" / "policy.onnx").write_bytes(b"ONNX-MOCK-WEIGHTS-V2")
    with pytest.raises(SkillIntegrityError, match="SHA-256 mismatch"):
        manifest.verify_tree(pkg_dir)

    # Adversarial 3: Missing file rejected!
    (pkg_dir / "artifacts" / "policy.onnx").unlink()
    with pytest.raises(SkillIntegrityError, match="Missing skill artifact"):
        manifest.verify_tree(pkg_dir)

    # Adversarial 4: Leaf symlink inside skill package rejected!
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret")
    (pkg_dir / "artifacts" / "policy.onnx").symlink_to(outside)
    with pytest.raises(SkillIntegrityError, match="Symlink forbidden"):
        manifest.verify_tree(pkg_dir)

    # Adversarial 5: Intermediate symlink directory rejected even when strict_no_extra_files=False!
    sym_pkg = tmp_path / "sym_dir_pkg"
    sym_pkg.mkdir()
    real_art = tmp_path / "real_art"
    real_art.mkdir()
    (sym_pkg / "SKILL.md").write_text("# Pick Mug\nOperational card.\n", encoding="utf-8")
    (real_art / "policy.onnx").write_bytes(b"ONNX-MOCK-WEIGHTS-V1")
    (sym_pkg / "artifacts").symlink_to(real_art)
    with pytest.raises(SkillIntegrityError, match="Symlink forbidden"):
        manifest.verify_tree(sym_pkg, strict_no_extra_files=False)


def test_skill_manifest_adversarial_schema_rejections():
    fake_sha = "a" * 64
    base = dict(
        skill_id="bad_skill",
        version="1.0.0",
        display_name="Bad",
        summary="Test",
        runtime_kind=SkillRuntimeKind.ONNX_RL,
        entrypoint="artifacts/policy.onnx",
        required_dof_groups=[DoFGroup.LEFT_ARM],
        embodiment_compat=["pal-tiago-pro"],
        safety_envelope=SkillSafetyEnvelope(),
        provenance_spdx="MIT",
        sha256_tree={"SKILL.md": fake_sha},
    )

    # Unsafe pickle format forbidden.
    with pytest.raises(ValidationError, match="pickle"):
        SkillPackageManifest(**{**base, "entrypoint": "artifacts/model.pt"})
    with pytest.raises(ValidationError, match="pickle"):
        SkillPackageManifest(**{**base, "sha256_tree": {"artifacts/model.pkl": fake_sha}})

    # Path traversal forbidden.
    with pytest.raises(ValidationError, match="escapes package root"):
        SkillPackageManifest(**{**base, "sha256_tree": {"../escape.onnx": fake_sha}})

    # Real mode without qualification_sha256 forbidden.
    with pytest.raises(ValidationError, match="qualification_sha256"):
        SkillPackageManifest(
            **{**base, "safety_envelope": SkillSafetyEnvelope(verified_modes=["sim", "real"])}
        )

    # Mismatched safety_envelope DoF groups forbidden.
    with pytest.raises(ValidationError, match="must match"):
        SkillPackageManifest(
            **{
                **base,
                "safety_envelope": SkillSafetyEnvelope(required_dof_groups=[DoFGroup.RIGHT_ARM]),
            }
        )


def test_protocol_33_and_32_peer_compatibility():
    assert (PROTOCOL_MAJOR, PROTOCOL_MINOR) == (3, 3)
    for minor in (1, 2, 3):
        assert is_protocol_compatible(3, minor) is True
        check_peer_protocol(3, minor)
        RuntimeManifest(id=f"peer-3-{minor}", version="1.0.0", protocol_major=3, protocol_minor=minor).check_protocol()

    assert is_protocol_compatible(2, 3) is False
    assert is_protocol_compatible(4, 0) is False
    assert is_protocol_compatible(3, -1) is False
    assert is_protocol_compatible(True, 3) is False
    with pytest.raises(ValueError, match="major"):
        check_peer_protocol(2, 3)
    with pytest.raises(ValueError, match="minor"):
        check_peer_protocol(3, 99)


def _make_dummy_impl(*, accept_p33_setpoint: bool = True, actions_box: list[dict] | None = None):
    recorded_setpoints: list[dict] = []
    actions_list = actions_box if actions_box is not None else [
        {"name": "stream_velocity", "kind": "primitive", "description": "s", "parameters": {}}
    ]

    if accept_p33_setpoint:
        def _setpoint(*, execution_id="", seq=0, ttl_ms=0.0, target=None, latest_frame_seq=None, dof_groups=None, lease_id=None):
            recorded_setpoints.append(
                {
                    "execution_id": execution_id,
                    "seq": seq,
                    "ttl_ms": ttl_ms,
                    "target": dict(target or {}),
                    "dof_groups": dof_groups,
                    "lease_id": lease_id,
                }
            )
            return {"ok": True}
    else:
        # Strict Protocol 3.2 implementation without dof_groups/lease_id kwargs.
        def _setpoint(*, execution_id="", seq=0, ttl_ms=0.0, target=None, latest_frame_seq=None):
            recorded_setpoints.append(
                {"execution_id": execution_id, "seq": seq, "ttl_ms": ttl_ms, "target": dict(target or {})}
            )
            return {"ok": True}

    impl = SimpleNamespace(
        name="fixture-p33",
        family="mobile_manipulator",
        version="2.0.0",
        held=False,
        actions=lambda: list(actions_list),
        observe=lambda: ({}, []),
        invoke=lambda name, **kw: {"ok": True},
        setpoint=_setpoint,
        status=lambda: {"held": False, "stop_evidence": {"stop_confirmed": True}},
        stream_jpeg=lambda: None,
        sensor_names=lambda: [],
        config_options=lambda: [],
        set_option=lambda k, v: {"ok": True},
        hold=lambda reason="operator": {"ok": True, "held": True},
        release=lambda: {"ok": True, "held": False},
        execution_status=lambda: {"running": False},
        close=lambda: None,
    )
    return impl, recorded_setpoints, actions_list


def test_body_node_protocol_33_setpoint_dof_groups_and_32_compat():
    # 1. Protocol 3.3 impl receives canonicalized dof_groups and lease_id.
    impl33, calls33, _ = _make_dummy_impl(accept_p33_setpoint=True)
    node33 = BodyNode(impl33, guidance="test", stop=StopFlag(), armed=True, require_control=False)
    with TestClient(build_app(node33, [])) as client:
        health = client.get("/health").json()
        assert health["protocol_major"] == 3 and health["protocol_minor"] == 3
        assert health["capabilities_revision"] == 0
        assert health["manifest_revision"] == 0

        # Protocol 3.2 style setpoint (no dof_groups/lease_id) still works identically.
        r32 = client.post(
            "/executions/setpoint",
            json={"execution_id": "e1", "seq": 1, "ttl_ms": 200, "target": {"vx": 0.1}},
        )
        assert r32.status_code == 200 and r32.json()["ok"] is True
        assert "dof_groups" not in r32.json() and "lease_id" not in r32.json()

        # Protocol 3.3 setpoint with unsorted dof_groups & lease_id.
        r33 = client.post(
            "/executions/setpoint",
            json={
                "execution_id": "e1",
                "seq": 2,
                "ttl_ms": 200,
                "target": {"vx": 0.2},
                "dof_groups": ["right_arm", "base"],
                "lease_id": "lease-abc-1",
            },
        )
        assert r33.status_code == 200
        body = r33.json()
        assert body["dof_groups"] == ["base", "right_arm"]
        assert body["lease_id"] == "lease-abc-1"
        assert calls33[-1]["dof_groups"] == ["base", "right_arm"]
        assert calls33[-1]["lease_id"] == "lease-abc-1"

        # Invalid dof_groups or empty lease_id fail cleanly with 400.
        bad_dof = client.post(
            "/executions/setpoint",
            json={"execution_id": "e1", "seq": 3, "ttl_ms": 200, "target": {}, "dof_groups": ["nonexistent"]},
        )
        assert bad_dof.status_code == 400
        bad_lease = client.post(
            "/executions/setpoint",
            json={"execution_id": "e1", "seq": 4, "ttl_ms": 200, "target": {}, "lease_id": "   "},
        )
        assert bad_lease.status_code == 400

    # 2. Legacy Protocol 3.2 impl ignores extra kwargs cleanly without TypeError.
    impl32, calls32, _ = _make_dummy_impl(accept_p33_setpoint=False)
    node32 = BodyNode(impl32, guidance="legacy", stop=StopFlag(), armed=True, require_control=False)
    with TestClient(build_app(node32, [])) as client:
        resp = client.post(
            "/executions/setpoint",
            json={
                "execution_id": "e2",
                "seq": 1,
                "ttl_ms": 200,
                "target": {"vx": 0.1},
                "dof_groups": ["base"],
                "lease_id": "lease-legacy",
            },
        )
        assert resp.status_code == 200
        assert calls32[-1]["seq"] == 1


def test_body_node_skills_reload_501_400_and_atomic_revision_bump(tmp_path):
    # Case A: No reload callback registered -> 501 Not Implemented.
    impl_no_cb, _, _ = _make_dummy_impl()
    node_no_cb = BodyNode(impl_no_cb, guidance="no-cb", stop=StopFlag(), armed=False)
    with TestClient(build_app(node_no_cb, [])) as client:
        res = client.post("/skills/reload", json={"package_dir": str(tmp_path)})
        assert res.status_code == 501
        assert res.json()["capabilities_revision"] == 0

    # Case B: Callback registered -> invalid request / tampered SHA-256 -> 400; valid -> 200 + atomic bump.
    pkg_dir, manifest = _build_skill_dir(tmp_path)
    impl, _, actions_list = _make_dummy_impl()
    callback_calls: list[SkillReloadRequest] = []

    def _on_reload(req: SkillReloadRequest) -> SkillReloadResult:
        callback_calls.append(req)
        if req.reason == "reject_me":
            return SkillReloadResult(
                ok=False,
                capabilities_revision=node.capabilities_revision,
                manifest_revision=node.manifest_revision,
                rejected_skills={"pick_mug": "policy rejected"},
                state=SkillLifecycleState.FAILED,
                message="rejected by runtime",
            )
        actions_list.append(
            {"name": req.manifest.skill_id, "kind": "skill", "description": req.manifest.summary, "parameters": {}}
        )
        return SkillReloadResult(
            ok=True,
            capabilities_revision=node.capabilities_revision,
            manifest_revision=node.manifest_revision,
            loaded_skills=[req.manifest.skill_id],
            state=SkillLifecycleState.ACTIVE,
            message="reloaded",
        )

    node = BodyNode(
        impl,
        guidance="with-reload",
        stop=StopFlag(),
        armed=False,
        on_skills_reload=_on_reload,
    )
    with TestClient(build_app(node, [])) as client:
        # Invalid empty payload -> 400, revision unchanged.
        r_bad = client.post("/skills/reload", json={})
        assert r_bad.status_code == 400
        assert node.capabilities_revision == 0

        # Non-existent package_dir -> 400, revision unchanged.
        r_missing = client.post("/skills/reload", json={"package_dir": str(tmp_path / "does_not_exist")})
        assert r_missing.status_code == 400
        assert node.capabilities_revision == 0

        # Unmanifested (empty) package_dir -> fail closed 400, 0 callback calls, revision unchanged!
        empty_dir = tmp_path / "empty_skill_dir"
        empty_dir.mkdir()
        r_empty = client.post("/skills/reload", json={"package_dir": str(empty_dir), "verify_sha256": True})
        assert r_empty.status_code == 400
        assert "missing skill.json or skill.yaml" in r_empty.json()["message"]
        assert len(callback_calls) == 0
        assert node.capabilities_revision == 0

        # Symlinked package_dir -> fail closed 400, 0 callback calls, revision unchanged!
        sym_dir = tmp_path / "symlink_pkg_dir"
        sym_dir.symlink_to(pkg_dir)
        r_sym = client.post("/skills/reload", json={"package_dir": str(sym_dir)})
        assert r_sym.status_code == 400
        assert len(callback_calls) == 0
        assert node.capabilities_revision == 0

        # Callback rejection -> 400, revision unchanged.
        r_rej = client.post("/skills/reload", json={"package_dir": str(pkg_dir), "reason": "reject_me"})
        assert r_rej.status_code == 400
        assert node.capabilities_revision == 0

        # Valid reload -> 200, capabilities_revision & manifest_revision atomically bumped to 1!
        r_ok = client.post("/skills/reload", json={"package_dir": str(pkg_dir)})
        assert r_ok.status_code == 200
        data = r_ok.json()
        assert data["ok"] is True
        assert data["capabilities_revision"] == 1
        assert data["manifest_revision"] == 1
        assert data["loaded_skills"] == ["pick_mug"]
        assert node._kinds["pick_mug"] == "skill"
        assert client.get("/health").json()["capabilities_revision"] == 1

        # Tamper artifact on disk -> 400 BEFORE callback runs, revision stays 1!
        prev_calls = len(callback_calls)
        (pkg_dir / "artifacts" / "policy.onnx").write_bytes(b"TAMPERED-WEIGHTS")
        r_tamper = client.post(
            "/skills/reload",
            json={"package_dir": str(pkg_dir), "manifest": json.loads(manifest.model_dump_json())},
        )
        assert r_tamper.status_code == 400
        assert "integrity" in r_tamper.json()["message"].lower()
        assert len(callback_calls) == prev_calls
        assert node.capabilities_revision == 1


def test_sdk_import_stays_hardware_and_tensor_free():
    code = "\n".join(
        [
            "import sys, nerv_runtime_sdk",
            "assert nerv_runtime_sdk.PROTOCOL_MAJOR == 3 and nerv_runtime_sdk.PROTOCOL_MINOR == 3",
            "for mod in ('mujoco', 'torch', 'lerobot', 'rclpy', 'cv2'):",
            "    assert mod not in sys.modules, f'unexpected import: {mod}'",
        ]
    )
    res = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr
