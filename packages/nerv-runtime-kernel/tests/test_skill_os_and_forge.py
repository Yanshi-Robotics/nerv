"""Failure-first and adversarial tests for TrustStore v2/v3, SkillDispatcher, SkillForge F0-F4 & T01-T10."""
from __future__ import annotations

import json
from pathlib import Path
import threading

from fastapi.testclient import TestClient
import pytest

from nerv_runtime_sdk.contracts import EnvironmentBinding, RobotProfile
from nerv_runtime_sdk.control import StopFlag
from nerv_runtime_sdk.dof import (
    CanonicalActionPacket,
    DoFGroup,
    DoFGroupEntry,
    DoFPartitionSpec,
    GroupCommand,
    LeasePriority,
)
from nerv_runtime_sdk.node import BodyNode, build_app
from nerv_runtime_sdk.skill_v2 import (
    SkillIntegrityError,
    SkillLifecycleState,
    SkillPackageManifest,
    SkillRuntimeKind,
    SkillSafetyEnvelope,
    compute_tree_sha256,
)

from nerv_runtime_kernel import (
    SIGNATURE_FILENAME,
    STORE_VERSION_V2,
    STORE_VERSION_V3,
    ArbiterConfig,
    DoFLeaseManager,
    ForgeSkillSpec,
    KernelProvider,
    KernelTrustStore,
    OfflineSkillForge,
    RolloutEvalResult,
    SafetyShield,
    SafetyShieldConfig,
    SkillDispatcher,
    SkillExecutionOutcome,
    TrustDowngradeError,
    TrustKeyError,
    TrustKeyRevokedError,
    TrustSignatureError,
    TrustVerificationError,
    WholeBodyArbiter,
    generate_ed25519_keypair,
    sign_skill_manifest,
)


def _make_tiago_partition() -> DoFPartitionSpec:
    return DoFPartitionSpec(
        embodiment_id="pal-tiago-pro",
        kinematic_class="diff_drive",
        groups={
            DoFGroup.BASE: DoFGroupEntry(
                joints=["base_left_wheel", "base_right_wheel"],
                control_modes=["base_twist_2d", "joint_vel"],
                non_holonomic=True,
            ),
            DoFGroup.TORSO: DoFGroupEntry(joints=["torso_lift_z"], control_modes=["torso_z", "joint_pos"]),
            DoFGroup.LEFT_ARM: DoFGroupEntry(joints=["left_arm_1"], control_modes=["joint_pos"]),
            DoFGroup.RIGHT_ARM: DoFGroupEntry(joints=["right_arm_1"], control_modes=["joint_pos"]),
            DoFGroup.HEAD: DoFGroupEntry(joints=["head_pan"], control_modes=["joint_pos"]),
        },
    )


def _write_skill_package(
    pkg_dir: Path,
    *,
    skill_id: str = "demo_pick",
    version: str = "1.0.0",
    runtime_kind: SkillRuntimeKind = SkillRuntimeKind.PARAMETRIC,
    dof_groups: tuple[DoFGroup, ...] = (DoFGroup.LEFT_ARM,),
    spdx: str = "Apache-2.0",
    payload_bytes: bytes = b'{"policy":"demo"}\n',
) -> SkillPackageManifest:
    pkg_dir.mkdir(parents=True, exist_ok=True)
    entry_rel = "policy/params.json"
    (pkg_dir / "policy").mkdir(exist_ok=True)
    (pkg_dir / entry_rel).write_bytes(payload_bytes)
    tree = compute_tree_sha256(pkg_dir, exclude=("skill.json", "skill.yaml", SIGNATURE_FILENAME))
    manifest = SkillPackageManifest(
        skill_id=skill_id,
        version=version,
        display_name=f"Skill {skill_id}",
        summary=f"Deterministic skill {skill_id}",
        runtime_kind=runtime_kind,
        entrypoint=entry_rel,
        required_dof_groups=dof_groups,
        embodiment_compat=["pal-tiago-pro", "rainbow-rby1"],
        safety_envelope=SkillSafetyEnvelope(required_dof_groups=dof_groups),
        provenance_spdx=spdx,
        sha256_tree=tree,
    )
    (pkg_dir / "skill.json").write_text(json.dumps(manifest.model_dump(mode="json"), indent=2), encoding="utf-8")
    return manifest


def test_trust_store_v2_default_and_v3_ed25519_tamper_revocation_downgrade_and_symlinks(tmp_path: Path):
    pkg = tmp_path / "pkg_v1"
    m_v1 = _write_skill_package(pkg, skill_id="pick_cup", version="1.2.0")

    # 1. Default TrustStore strictly defaults to v2 (fail-closed manual operator hash pin).
    store_v2 = KernelTrustStore()
    assert store_v2.store_version == STORE_VERSION_V2
    with pytest.raises(TrustVerificationError, match="not approved"):
        store_v2.verify_package(m_v1, pkg)

    pin = store_v2.approve_v2_manifest(m_v1, operator_id="ops_alice")
    rec_v2 = store_v2.verify_package(m_v1, pkg)
    assert rec_v2.ok is True and rec_v2.store_version == 2 and rec_v2.operator_id == "ops_alice"

    # Revoking v2 pin fails closed immediately.
    store_v2.revoke_v2_pin("pick_cup", pin)
    with pytest.raises(TrustKeyRevokedError):
        store_v2.verify_package(m_v1, pkg)

    # 2. Opt-in TrustStore v3 with real Ed25519 signature verification.
    priv, pub = generate_ed25519_keypair()
    other_priv, _other_pub = generate_ed25519_keypair()
    store_v3 = KernelTrustStore(store_version=STORE_VERSION_V3)
    store_v3.add_trusted_public_key("release-key-1", pub)

    # Unsigned v2-only package rejected as downgrade attack on v3 store.
    with pytest.raises(TrustDowngradeError):
        store_v3.verify_package(m_v1, pkg)

    # Valid Ed25519 signature passes cleanly.
    sig = sign_skill_manifest(m_v1, priv, key_id="release-key-1", package_dir=pkg)
    (pkg / SIGNATURE_FILENAME).write_text(sig.model_dump_json(indent=2), encoding="utf-8")
    rec_v3 = store_v3.verify_package(m_v1, pkg)
    assert rec_v3.ok is True and rec_v3.store_version == 3 and rec_v3.key_id == "release-key-1"

    # Persistence round-trip preserves v3 keys and high-water semver.
    ts_file = tmp_path / "trust_store.json"
    store_v3.save(ts_file)
    reloaded_v3 = KernelTrustStore.load(ts_file)
    assert reloaded_v3.store_version == 3

    # Downgrade attack 1: forged store_version=2 signature payload rejected.
    bad_ver_sig = sig.model_dump(mode="json")
    bad_ver_sig["store_version"] = 2
    with pytest.raises(TrustDowngradeError):
        reloaded_v3.verify_package(m_v1, pkg, signature=bad_ver_sig)

    # Downgrade attack 2: older semver 1.1.0 signed by valid key rejected after 1.2.0 was trusted!
    pkg_old = tmp_path / "pkg_old"
    m_old = _write_skill_package(pkg_old, skill_id="pick_cup", version="1.1.0")
    sig_old = sign_skill_manifest(m_old, priv, key_id="release-key-1", package_dir=pkg_old)
    with pytest.raises(TrustDowngradeError, match="Semantic version downgrade"):
        reloaded_v3.verify_package(m_old, pkg_old, signature=sig_old)

    # Unknown key rejected.
    sig_unknown = sign_skill_manifest(m_v1, other_priv, key_id="rogue-key", package_dir=pkg)
    with pytest.raises(TrustKeyError, match="Unknown Ed25519"):
        reloaded_v3.verify_package(m_v1, pkg, signature=sig_unknown)

    # Tampered signature rejected.
    tampered_sig = sig.model_copy(update={"signature_b64": "A" * 86 + "=="})
    with pytest.raises(TrustSignatureError):
        reloaded_v3.verify_package(m_v1, pkg, signature=tampered_sig)

    # Tampered on-disk artifact rejected by SHA-256 tree check.
    (pkg / "policy" / "params.json").write_bytes(b'{"policy":"TAMPERED"}\n')
    with pytest.raises(SkillIntegrityError, match="SHA-256 mismatch"):
        reloaded_v3.verify_package(m_v1, pkg)
    (pkg / "policy" / "params.json").write_bytes(b'{"policy":"demo"}\n')

    # Symlink inside package rejected.
    secret_file = tmp_path / "outside.txt"
    secret_file.write_text("secret", encoding="utf-8")
    (pkg / "evil_link.txt").symlink_to(secret_file)
    with pytest.raises(SkillIntegrityError, match="Symlink"):
        reloaded_v3.verify_package(m_v1, pkg)
    (pkg / "evil_link.txt").unlink()

    # Revoked key rejected permanently (and cannot be re-added).
    reloaded_v3.revoke_public_key("release-key-1", reason="compromised")
    with pytest.raises(TrustKeyRevokedError):
        reloaded_v3.verify_package(m_v1, pkg)
    with pytest.raises(TrustKeyRevokedError):
        reloaded_v3.add_trusted_public_key("release-key-1", pub)


def test_skill_dispatcher_all_7_runtime_kinds_disjoint_concurrency_rollback_and_body_node_reload(tmp_path: Path):
    part = _make_tiago_partition()
    lm = DoFLeaseManager(partition_spec=part)
    arbiter = WholeBodyArbiter(part, lm, config=ArbiterConfig(blend_duration_s=0.0))
    shield = SafetyShield(SafetyShieldConfig(deadman_ttl_ms=500.0))
    priv, pub = generate_ed25519_keypair()
    tstore = KernelTrustStore(store_version=STORE_VERSION_V3)
    tstore.add_trusted_public_key("k1", pub)
    disp = SkillDispatcher(lm, arbiter, shield, trust_store=tstore, embodiment_id="pal-tiago-pro")

    # 1. All 7 SkillRuntimeKinds registered and executable.
    assert set(disp.supported_runtime_kinds) == set(SkillRuntimeKind)
    for idx, kind in enumerate(SkillRuntimeKind):
        sid = f"skill_{kind.value}"
        pdir = tmp_path / sid
        m = _write_skill_package(pdir, skill_id=sid, version="1.0.0", runtime_kind=kind, dof_groups=(DoFGroup.HEAD,))
        disp.register_skill(m)
        rec = disp.dispatch(sid, {"steps": []} if kind == SkillRuntimeKind.COMPOSITE_BT else {}, control_generation=idx + 1)
        assert rec.ok is True and rec.runtime_kind == kind

    # 2. Concurrent multi-skill dispatch across 5 disjoint DoFGroups overlaps genuinely in parallel!
    bar = threading.Barrier(5)
    active_overlap = {"count": 0, "peak": 0}
    lock = threading.Lock()
    disjoint_groups = (DoFGroup.BASE, DoFGroup.TORSO, DoFGroup.LEFT_ARM, DoFGroup.RIGHT_ARM, DoFGroup.HEAD)

    def _parallel_exec(manifest, _args, ctx):
        with lock:
            active_overlap["count"] += 1
            active_overlap["peak"] = max(active_overlap["peak"], active_overlap["count"])
        bar.wait(timeout=3.0)
        ts = ctx.clock_ns()
        grp = manifest.required_dof_groups[0]
        mode = "base_twist_2d" if grp == DoFGroup.BASE else ("torso_z" if grp == DoFGroup.TORSO else "joint_pos")
        vals = [0.2, 0.0, 0.0] if mode == "base_twist_2d" else [0.1]
        pkt = CanonicalActionPacket(
            timestamp_ns=ts,
            control_generation=ctx.control_generation,
            source_id=f"skill:{manifest.skill_id}",
            ttl_ms=400.0,
            group_commands={
                grp: GroupCommand(
                    lease_id=ctx.lease.lease_id,
                    control_generation=ctx.control_generation,
                    lease_epoch=ctx.lease.lease_epoch,
                    dof_group=grp,
                    timestamp_ns=ts,
                    mode=mode,
                    values=vals,
                )
            },
        )
        cmd = ctx.emit_action(pkt, None, None)
        with lock:
            active_overlap["count"] -= 1
        return SkillExecutionOutcome(ok=cmd.safety_filtered, commands_emitted=1)

    for g in disjoint_groups:
        sid = f"conc_{g.value}"
        m = _write_skill_package(tmp_path / sid, skill_id=sid, dof_groups=(g,))
        disp.register_skill(m, executor=_parallel_exec)

    receipts: dict[str, object] = {}

    def _worker(sid: str) -> None:
        receipts[sid] = disp.dispatch(sid, {}, control_generation=10)

    threads = [threading.Thread(target=_worker, args=(f"conc_{g.value}",)) for g in disjoint_groups]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert active_overlap["peak"] == 5, f"Expected 5 disjoint skills running concurrently, got {active_overlap}"
    assert all(r.ok for r in receipts.values())  # type: ignore[union-attr]
    assert lm.snapshot_active_leases() == {}

    # 3. Failing skill atomically rolls back to safe hold and releases its lease.
    m_crash = _write_skill_package(tmp_path / "crash_skill", skill_id="crash_skill", dof_groups=(DoFGroup.LEFT_ARM,))

    def _boom(_m, _a, _c):
        raise RuntimeError("injected controller failure")

    disp.register_skill(m_crash, executor=_boom)
    rec_fail = disp.dispatch("crash_skill", {}, control_generation=11)
    assert rec_fail.ok is False
    assert rec_fail.state == SkillLifecycleState.FAILED
    assert rec_fail.rolled_back_to_hold is True
    assert rec_fail.last_command is not None and rec_fail.last_command.hold_active is True
    assert lm.snapshot_active_leases() == {}

    # 3b. Atomic preemption of an active lower-priority skill on overlapping DoFGroup rolls back to safe hold.
    entered = threading.Event()
    m_low = _write_skill_package(tmp_path / "low_arm", skill_id="low_arm", dof_groups=(DoFGroup.LEFT_ARM,))
    m_high = _write_skill_package(tmp_path / "high_arm", skill_id="high_arm", dof_groups=(DoFGroup.LEFT_ARM,))

    def _long_low(_m, _a, ctx):
        entered.set()
        ctx.cancel_event.wait(timeout=3.0)
        return SkillExecutionOutcome(ok=not ctx.is_cancelled, message="preempted" if ctx.is_cancelled else "finished")

    disp.register_skill(m_low, executor=_long_low)
    disp.register_skill(m_high)
    low_box: list[object] = []

    def _run_low() -> None:
        low_box.append(disp.dispatch("low_arm", {}, control_generation=12, priority=LeasePriority.USER_SKILL))

    t_low = threading.Thread(target=_run_low, daemon=True)
    t_low.start()
    assert entered.wait(timeout=2.0)
    rec_high = disp.dispatch(
        "high_arm",
        {},
        control_generation=12,
        priority=LeasePriority.HUMAN_TELEOP,
        preempt_conflict_policy="preempt_lower",
    )
    t_low.join(timeout=3.0)
    assert rec_high.ok is True
    assert len(low_box) == 1
    rec_low = low_box[0]
    assert rec_low.ok is False and rec_low.preempted is True and rec_low.rolled_back_to_hold is True  # type: ignore[union-attr]
    assert rec_low.last_command is not None and rec_low.last_command.hold_active is True  # type: ignore[union-attr]
    assert lm.snapshot_active_leases() == {}

    # 4. Atomic hot-reload wired to Protocol 3.3 BodyNode POST /skills/reload!
    provider = KernelProvider()
    profile = RobotProfile(
        id="pal-tiago-pro",
        family="mobile_manipulator",
        configuration={"dof_partitions": part.model_dump(mode="json")},
    )
    binding = EnvironmentBinding(
        id="bind-skill-os",
        profile_id="pal-tiago-pro",
        mode="sim",
        provider="kernel",
        configuration={"trust_store_version": 3},
    )
    runtime = provider.create(profile, binding)
    runtime.trust_store.add_trusted_public_key("prod-key", pub)
    node = BodyNode(runtime, guidance="Skill OS reload test", stop=StopFlag(), armed=False, bus_kind="kernel")

    pkg_v1 = tmp_path / "reload_v1"
    mv1 = _write_skill_package(pkg_v1, skill_id="grasp_mug", version="1.0.0", dof_groups=(DoFGroup.LEFT_ARM,))
    sig_v1 = sign_skill_manifest(mv1, priv, key_id="prod-key", package_dir=pkg_v1)
    (pkg_v1 / SIGNATURE_FILENAME).write_text(sig_v1.model_dump_json(indent=2), encoding="utf-8")

    with TestClient(build_app(node, [])) as client:
        rev0 = client.get("/health").json()["capabilities_revision"]
        r_ok = client.post("/skills/reload", json={"package_dir": str(pkg_v1)})
        assert r_ok.status_code == 200, r_ok.text
        body_ok = r_ok.json()
        assert body_ok["ok"] is True
        assert body_ok["capabilities_revision"] == rev0 + 1
        assert "grasp_mug" in runtime.skill_dispatcher.list_skills()

        # Attempt failed reload with NC license (CC-BY-NC-4.0) -> HTTP 400, live skill table & rev UNCHANGED!
        pkg_nc = tmp_path / "reload_nc"
        m_nc = _write_skill_package(pkg_nc, skill_id="grasp_mug", version="2.0.0", spdx="CC-BY-NC-4.0")
        sig_nc = sign_skill_manifest(m_nc, priv, key_id="prod-key", package_dir=pkg_nc)
        (pkg_nc / SIGNATURE_FILENAME).write_text(sig_nc.model_dump_json(indent=2), encoding="utf-8")
        r_nc = client.post("/skills/reload", json={"package_dir": str(pkg_nc)})
        assert r_nc.status_code == 400
        assert client.get("/health").json()["capabilities_revision"] == rev0 + 1
        assert runtime.skill_dispatcher.get_skill_manifest("grasp_mug").version == "1.0.0"

        # Attempt failed reload with tampered file -> HTTP 400, live skill table still v1.0.0!
        pkg_tamper = tmp_path / "reload_tamper"
        m_t = _write_skill_package(pkg_tamper, skill_id="grasp_mug", version="1.1.0")
        sig_t = sign_skill_manifest(m_t, priv, key_id="prod-key", package_dir=pkg_tamper)
        (pkg_tamper / SIGNATURE_FILENAME).write_text(sig_t.model_dump_json(indent=2), encoding="utf-8")
        (pkg_tamper / "policy" / "params.json").write_bytes(b"CORRUPTED")
        r_tamper = client.post("/skills/reload", json={"package_dir": str(pkg_tamper)})
        assert r_tamper.status_code == 400
        assert client.get("/health").json()["capabilities_revision"] == rev0 + 1
        assert runtime.skill_dispatcher.get_skill_manifest("grasp_mug").version == "1.0.0"


def test_offline_skill_forge_f0_to_f4_happy_path_and_fail_closed_gates(tmp_path: Path):
    forge = OfflineSkillForge(target_pool="commercial_clean", min_success_rate=0.80)
    priv, pub = generate_ed25519_keypair()
    part = _make_tiago_partition()

    def _base_spec(**overrides) -> ForgeSkillSpec:
        data = {
            "skill_id": "approach_counter",
            "version": "1.0.0",
            "display_name": "Approach Kitchen Counter",
            "summary": "Parametric mobile base docking approach with CBF margin.",
            "runtime_kind": SkillRuntimeKind.PARAMETRIC,
            "entrypoint": "policy/approach.json",
            "control_rate_hz": 50.0,
            "required_dof_groups": (DoFGroup.BASE,),
            "embodiment_compat": ["pal-tiago-pro", "rainbow-rby1"],
            "safety_envelope": SkillSafetyEnvelope(
                required_dof_groups=(DoFGroup.BASE,),
                command_ranges={"vx": (-0.3, 0.5)},
                deadman_ttl_ms=400.0,
                brake_margin_m=0.25,
            ),
            "provenance_spdx": "Apache-2.0",
            "source_name": "nerv-official",
            "max_linear_vel_m_s": 0.5,
            "max_decel_m_s2": 1.5,
        }
        data.update(overrides)
        return ForgeSkillSpec(**data)

    artifacts = {"policy/approach.json": b'{"vx_nom":0.3}\n'}
    good_dry = lambda _obs: {"vx": 0.3}  # noqa: E731
    good_eval = lambda seed: RolloutEvalResult(seed=seed, success=True, steps=40, max_penetration_m=0.002, nan_free=True)  # noqa: E731

    # Happy path F0 -> F4 emits signed package accepted by TrustStore v3!
    out_ok = tmp_path / "forged_ok"
    rep = forge.run_pipeline(
        _base_spec(),
        artifacts,
        output_dir=out_ok,
        dry_run_fn=good_dry,
        eval_rollout_fn=good_eval,
        partition_spec=part,
        ed25519_private_key=priv,
        key_id="forge-key-1",
    )
    assert rep.ok is True and rep.failed_stage is None and rep.manifest is not None and rep.signature is not None
    tstore = KernelTrustStore(store_version=STORE_VERSION_V3)
    tstore.add_trusted_public_key("forge-key-1", pub)
    receipt = tstore.verify_package(rep.manifest, out_ok)
    assert receipt.ok is True

    # F0 rejection: bad SPDX (CC-BY-NC-4.0) writes ZERO files!
    out_f0 = tmp_path / "forged_f0_nc"
    rep_nc = forge.run_pipeline(
        _base_spec(provenance_spdx="CC-BY-NC-4.0"),
        artifacts,
        output_dir=out_f0,
        dry_run_fn=good_dry,
        eval_rollout_fn=good_eval,
    )
    assert rep_nc.ok is False and rep_nc.failed_stage == "F0" and not out_f0.exists()

    # F0 rejection: quarantined NC source (behavior-1k) even with spoofed Apache-2.0!
    rep_q = forge.run_pipeline(
        _base_spec(source_name="behavior-1k"),
        artifacts,
        output_dir=tmp_path / "forged_f0_q",
        dry_run_fn=good_dry,
        eval_rollout_fn=good_eval,
    )
    assert rep_q.ok is False and rep_q.failed_stage == "F0"

    # F1 rejection: NaN output or out-of-range command writes ZERO files!
    out_f1 = tmp_path / "forged_f1_nan"
    rep_nan = forge.run_pipeline(
        _base_spec(),
        artifacts,
        output_dir=out_f1,
        dry_run_fn=lambda _obs: {"vx": float("nan")},
        eval_rollout_fn=good_eval,
    )
    assert rep_nan.ok is False and rep_nan.failed_stage == "F1" and not out_f1.exists()

    # F2 rejection: low success rate writes ZERO files!
    out_f2 = tmp_path / "forged_f2_low"
    rep_f2 = forge.run_pipeline(
        _base_spec(),
        artifacts,
        output_dir=out_f2,
        dry_run_fn=good_dry,
        eval_rollout_fn=lambda seed: RolloutEvalResult(seed=seed, success=(seed == 0), steps=50),
        eval_seeds=(0, 1, 2),
    )
    assert rep_f2.ok is False and rep_f2.failed_stage == "F2" and not out_f2.exists()

    # F3 rejection: unsafe stopping distance (v=2.0 m/s, a=1.5 m/s^2 -> d=1.33 m > brake_margin=0.25 m)!
    out_f3 = tmp_path / "forged_f3_stop"
    rep_f3 = forge.run_pipeline(
        _base_spec(max_linear_vel_m_s=2.0, max_decel_m_s2=1.5),
        artifacts,
        output_dir=out_f3,
        dry_run_fn=good_dry,
        eval_rollout_fn=good_eval,
    )
    assert rep_f3.ok is False and rep_f3.failed_stage == "F3" and not out_f3.exists()

    # F4 rejection: symlinked output_dir and nested subdir symlink rejected fail-closed!
    victim = tmp_path / "victim"
    victim.mkdir()
    link_out = tmp_path / "symlink_out"
    link_out.symlink_to(victim)
    rep_f4 = forge.run_pipeline(
        _base_spec(),
        artifacts,
        output_dir=link_out,
        dry_run_fn=good_dry,
        eval_rollout_fn=good_eval,
    )
    assert rep_f4.ok is False and rep_f4.failed_stage == "F4"
    assert list(victim.iterdir()) == []

    nested_out = tmp_path / "nested_symlink_out"
    nested_out.mkdir()
    (nested_out / "policy").symlink_to(victim)
    rep_f4_nested = forge.run_pipeline(
        _base_spec(),
        artifacts,
        output_dir=nested_out,
        dry_run_fn=good_dry,
        eval_rollout_fn=good_eval,
    )
    assert rep_f4_nested.ok is False and rep_f4_nested.failed_stage == "F4"
    assert list(victim.iterdir()) == []


def test_kernel_runtime_invoke_reloaded_skill_and_trust_version_validation(tmp_path: Path):
    """Verify KernelRuntime.invoke() dispatches hot-reloaded skills and rejects invalid trust_store_version."""
    profile = RobotProfile(
        id="tiago-invoke-test",
        family="mobile_manipulator",
        configuration={"dof_partitions": _make_tiago_partition().model_dump(mode="json")},
    )
    provider = KernelProvider()

    # Invalid trust_store_version (downgrade to 1, unknown 4, or bool) MUST fail closed.
    for bad_ver in (0, 1, 4, True):
        with pytest.raises(ValueError, match="Unsupported trust_store_version"):
            provider.create(
                profile,
                EnvironmentBinding(
                    id="env-bad-ver",
                    profile_id=profile.id,
                    mode="sim",
                    provider="kernel",
                    configuration={"trust_store_version": bad_ver},
                ),
            )

    rt = provider.create(
        profile,
        EnvironmentBinding(
            id="env-invoke-test",
            profile_id=profile.id,
            mode="sim",
            provider="kernel",
            configuration={"trust_store_version": 2},
        ),
    )
    rt.prepare()
    rt.set_armed(True)

    pkg = tmp_path / "pkg_grasp_mug"
    manifest = _write_skill_package(pkg, skill_id="grasp_mug", version="1.0.0", dof_groups=(DoFGroup.LEFT_ARM,))
    rt.trust_store.approve_v2_manifest(manifest, operator_id="ops_bob")

    node = BodyNode(rt, guidance="Kernel invoke test", stop=StopFlag(), armed=True, bus_kind="kernel")
    with TestClient(build_app(node, [])) as client:
        resp = client.post("/skills/reload", json={"package_dir": str(pkg), "verify_sha256": True})
        assert resp.status_code == 200 and resp.json()["ok"] is True

        action_names = [a["name"] for a in rt.actions()]
        assert "kernel_health" in action_names and "grasp_mug" in action_names

        inv_ok = rt.invoke("grasp_mug", target="ceramic_mug")
        assert inv_ok["ok"] is True
        assert inv_ok["skill_id"] == "grasp_mug"
        assert inv_ok["state"] == "active"
        assert inv_ok["lease_id"]

        # Holding / E-Stop blocks skill invocation fail-closed.
        rt.hold("operator_estop")
        inv_held = rt.invoke("grasp_mug")
        assert inv_held["ok"] is False and inv_held.get("held") is True
        rt.release()
    rt.close()


def test_trust_store_symlink_parent_prerelease_semver_and_toctou_revocation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Adversarial TrustStore checks: symlink-parent save/load, SemVer 2.0.0 pre-release downgrade & TOCTOU revoke."""
    # 1. Symlink-parent escape blocked on save() and load().
    victim_dir = tmp_path / "victim_dir"
    victim_dir.mkdir()
    sym_parent = tmp_path / "sym_parent"
    sym_parent.symlink_to(victim_dir)

    ts = KernelTrustStore(store_version=STORE_VERSION_V3)
    with pytest.raises(SkillIntegrityError, match="symlink"):
        ts.save(sym_parent / "ts.json")
    assert not (victim_dir / "ts.json").exists()

    (victim_dir / "existing.json").write_text("{}", encoding="utf-8")
    with pytest.raises(SkillIntegrityError, match="symlink"):
        KernelTrustStore.load(sym_parent / "existing.json")

    # 2. Pre-release SemVer 2.0.0 downgrade (1.0.0-beta -> 1.0.0-alpha) MUST be rejected!
    priv, pub = generate_ed25519_keypair()
    ts.add_trusted_public_key("rel-key", pub)

    pkg_beta = tmp_path / "pkg_beta"
    m_beta = _write_skill_package(pkg_beta, skill_id="nav_skill", version="1.0.0-beta")
    sig_beta = sign_skill_manifest(m_beta, priv, key_id="rel-key", package_dir=pkg_beta)
    (pkg_beta / SIGNATURE_FILENAME).write_text(sig_beta.model_dump_json(indent=2), encoding="utf-8")
    assert ts.verify_package(m_beta, pkg_beta).ok is True

    pkg_alpha = tmp_path / "pkg_alpha"
    m_alpha = _write_skill_package(pkg_alpha, skill_id="nav_skill", version="1.0.0-alpha")
    sig_alpha = sign_skill_manifest(m_alpha, priv, key_id="rel-key", package_dir=pkg_alpha)
    (pkg_alpha / SIGNATURE_FILENAME).write_text(sig_alpha.model_dump_json(indent=2), encoding="utf-8")
    with pytest.raises(TrustDowngradeError):
        ts.verify_package(m_alpha, pkg_alpha)

    # Forward upgrade 1.0.0-beta -> 1.0.0-rc.1 -> 1.0.0 succeeds cleanly.
    pkg_rc = tmp_path / "pkg_rc"
    m_rc = _write_skill_package(pkg_rc, skill_id="nav_skill", version="1.0.0-rc.1")
    sig_rc = sign_skill_manifest(m_rc, priv, key_id="rel-key", package_dir=pkg_rc)
    (pkg_rc / SIGNATURE_FILENAME).write_text(sig_rc.model_dump_json(indent=2), encoding="utf-8")
    assert ts.verify_package(m_rc, pkg_rc).ok is True

    # 3. Concurrent key revocation during cryptographic verify window (TOCTOU) fails closed under second lock!
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    orig_from_pub = Ed25519PublicKey.from_public_bytes

    def _revoke_mid_verify(raw: bytes):
        key_obj = orig_from_pub(raw)
        ts.revoke_public_key("rel-key", reason="concurrent_compromise")
        return key_obj

    pkg_rel = tmp_path / "pkg_rel"
    m_rel = _write_skill_package(pkg_rel, skill_id="nav_skill", version="1.0.0")
    sig_rel = sign_skill_manifest(m_rel, priv, key_id="rel-key", package_dir=pkg_rel)
    (pkg_rel / SIGNATURE_FILENAME).write_text(sig_rel.model_dump_json(indent=2), encoding="utf-8")

    monkeypatch.setattr(Ed25519PublicKey, "from_public_bytes", staticmethod(_revoke_mid_verify))
    with pytest.raises(TrustKeyRevokedError, match="revoked concurrently"):
        ts.verify_package(m_rel, pkg_rel)
    assert ts.to_dict()["verified_high_water"]["nav_skill"] == "1.0.0-rc.1"
