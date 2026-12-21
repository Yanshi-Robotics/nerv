"""Failure-first tests for KernelSpineScaffold, KernelProvider, Protocol 3.3 BodyNode, and Zero-ROS isolation."""
from __future__ import annotations

import json
import subprocess
import sys
import threading

from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from nerv_runtime_sdk.contracts import EnvironmentBinding, RobotProfile
from nerv_runtime_sdk.control import StopFlag
from nerv_runtime_sdk.dof import (
    DoFGroup,
    DoFGroupEntry,
    DoFPartitionSpec,
    GroundTruthLeakageError,
    LeasePriority,
    LeaseRequest,
)
from nerv_runtime_sdk.node import BodyNode, build_app

from nerv_runtime_kernel import (
    KernelConfig,
    KernelProvider,
    KernelSpineScaffold,
    KernelState,
    KernelStateError,
    LeaseConflictError,
)


def _make_tiago_partition() -> DoFPartitionSpec:
    return DoFPartitionSpec(
        embodiment_id="pal-tiago-pro",
        kinematic_class="diff_drive",
        always_on_groups=[],
        groups={
            DoFGroup.BASE: DoFGroupEntry(
                joints=["base_left_wheel", "base_right_wheel"],
                control_modes=["base_twist_2d"],
                non_holonomic=True,
            ),
            DoFGroup.TORSO: DoFGroupEntry(joints=["torso_lift_z"], control_modes=["torso_z"]),
            DoFGroup.LEFT_ARM: DoFGroupEntry(joints=["left_j1"], control_modes=["joint_pos"]),
            DoFGroup.RIGHT_ARM: DoFGroupEntry(joints=["right_j1"], control_modes=["joint_pos"]),
        },
    )


def _make_g1_partition() -> DoFPartitionSpec:
    return DoFPartitionSpec(
        embodiment_id="humanoid-unitree-g1-wbc",
        kinematic_class="bipedal_wbc",
        always_on_groups=[DoFGroup.LEGS_WBC],
        groups={
            DoFGroup.LEGS_WBC: DoFGroupEntry(
                joints=["left_hip", "right_hip"], control_modes=["joint_pos"], always_on=True
            ),
            DoFGroup.LEFT_ARM: DoFGroupEntry(joints=["left_shoulder"], control_modes=["joint_pos"]),
            DoFGroup.RIGHT_ARM: DoFGroupEntry(joints=["right_shoulder"], control_modes=["joint_pos"]),
        },
    )


def test_kernel_config_validation_and_mismatch_rejection():
    with pytest.raises(ValidationError, match="power of two"):
        KernelConfig(embodiment_id="pal-tiago-pro", ring_tap_capacity=100)
    with pytest.raises(ValidationError):
        KernelConfig(embodiment_id="pal-tiago-pro", zero_ros=False)
    with pytest.raises(ValidationError):
        KernelConfig(embodiment_id="pal-tiago-pro", arbiter_hz=0.0)
    with pytest.raises(ValueError, match="does not match"):
        KernelSpineScaffold(KernelConfig(embodiment_id="rainbow-rby1"), _make_tiago_partition())


def test_kernel_spine_scaffold_lifecycle_estop_and_always_on_preservation():
    cfg = KernelConfig(embodiment_id="humanoid-unitree-g1-wbc", arbiter_hz=100.0, ring_tap_capacity=64)
    spine = KernelSpineScaffold(cfg, _make_g1_partition())
    assert spine.state == KernelState.BOOTING

    # Cannot arm or acquire user leases before boot().
    with pytest.raises(KernelStateError):
        spine.arm()
    with pytest.raises(KernelStateError):
        spine.acquire_lease(
            LeaseRequest(
                owner_id="skill:wave",
                dof_groups=[DoFGroup.LEFT_ARM],
                control_generation=0,
                priority=LeasePriority.USER_SKILL,
                ttl_ms=500.0,
            )
        )

    boot_res = spine.boot()
    assert boot_res["ok"] is True
    assert spine.state == KernelState.DISARMED
    assert "legs_wbc" in spine.health_snapshot()["active_leases"]

    # Still cannot acquire user leases while DISARMED.
    with pytest.raises(KernelStateError):
        spine.acquire_lease(
            LeaseRequest(
                owner_id="skill:wave",
                dof_groups=[DoFGroup.LEFT_ARM],
                control_generation=0,
                priority=LeasePriority.USER_SKILL,
                ttl_ms=500.0,
            )
        )

    # Arm -> Start -> Acquire user arm lease.
    arm_res = spine.arm()
    assert arm_res["ok"] is True and spine.state == KernelState.ARMED
    assert spine.start()["state"] == KernelState.RUNNING
    arm_lease = spine.acquire_lease(
        LeaseRequest(
            owner_id="skill:wave",
            dof_groups=[DoFGroup.LEFT_ARM],
            control_generation=spine.control_generation,
            priority=LeasePriority.USER_SKILL,
            ttl_ms=500.0,
        )
    )
    assert DoFGroup.LEFT_ARM in spine.lease_manager.snapshot_active_leases()

    # Disarm revokes user lease while preserving always_on legs_wbc!
    dis_res = spine.disarm("operator_pause")
    assert spine.state == KernelState.DISARMED
    assert arm_lease.lease_id in dis_res["revoked_lease_ids"]
    active_after_disarm = spine.lease_manager.snapshot_active_leases()
    assert set(active_after_disarm.keys()) == {DoFGroup.LEGS_WBC}

    # Register mock HAL hook and verify ESTOP triggers hardware stop & revokes ALL leases.
    hal_events: list[str] = []

    class _DummyHal:
        def read_sensor_bundle(self):
            return None

        def write_actuator_frame(self, command):
            return {"ok": True}

        def emergency_stop_hardware(self, reason: str):
            hal_events.append(f"estop:{reason}")
            return {"ok": True, "stopped": True}

        def close(self):
            hal_events.append("close")

    spine.register_hal(_DummyHal())
    spine.arm()
    spine.start()
    spine.acquire_lease(
        LeaseRequest(
            owner_id="skill:grasp",
            dof_groups=[DoFGroup.RIGHT_ARM],
            control_generation=spine.control_generation,
            priority=LeasePriority.USER_SKILL,
            ttl_ms=500.0,
        )
    )
    estop_res = spine.estop("lidar_cbf_emergency")
    assert estop_res["held"] is True and spine.state == KernelState.ESTOP
    assert hal_events == ["estop:lidar_cbf_emergency"]
    assert spine.lease_manager.snapshot_active_leases() == {}

    # Cannot arm directly from ESTOP without release_estop().
    with pytest.raises(KernelStateError):
        spine.arm()

    # release_estop() returns strictly to DISARMED (never ARMED!) and re-binds always_on legs_wbc.
    rel_res = spine.release_estop()
    assert rel_res["ok"] is True and spine.state == KernelState.DISARMED
    assert set(spine.lease_manager.snapshot_active_leases().keys()) == {DoFGroup.LEGS_WBC}

    # Telemetry tap accepts /sensor/* and rejects /gt/*.
    assert spine.emit_telemetry("/sensor/joint_states", {"q": [0.0]}) is True
    with pytest.raises(GroundTruthLeakageError):
        spine.emit_telemetry("/gt/world_state", {"secret": True})

    # Shutdown closes HAL and enters terminal SHUTDOWN.
    spine.shutdown()
    assert spine.state == KernelState.SHUTDOWN
    assert hal_events[-1] == "close"
    with pytest.raises(KernelStateError):
        spine.arm()


def test_kernel_provider_protocol_33_and_body_node_integration():
    provider = KernelProvider()
    manifest = provider.describe()
    manifest.check_protocol()
    assert manifest.id == "kernel"
    assert manifest.protocol_major == 3 and manifest.protocol_minor == 3
    assert "zero_ros" in manifest.features
    json.dumps(manifest.model_dump())

    profile = RobotProfile(
        id="pal-tiago-pro",
        family="mobile_manipulator",
        configuration={"dof_partitions": _make_tiago_partition().model_dump(mode="json")},
    )
    binding = EnvironmentBinding(id="bind-k1", profile_id="pal-tiago-pro", mode="sim", provider="kernel")
    runtime = provider.create(profile, binding)

    node = BodyNode(runtime, guidance="Kernel test", stop=StopFlag(), armed=False, bus_kind="kernel")
    node.manifest = manifest.model_dump()
    with TestClient(build_app(node, [])) as client:
        health = client.get("/health").json()
        assert health["ok"] is True
        assert health["protocol_major"] == 3 and health["protocol_minor"] == 3
        assert health["capabilities_revision"] == 0

        prep = client.post("/prepare").json()
        assert prep["ok"] is True and prep["prepare_state"] == "ready"
        assert prep["capabilities_revision"] == 2

        armed = client.post("/config", json={"key": "armed", "value": "true"}).json()
        assert armed["ok"] is True and armed["armed"] is True
        assert runtime.scaffold.state == KernelState.ARMED

        disarmed = client.post("/config", json={"key": "armed", "value": "false"}).json()
        assert disarmed["ok"] is True and disarmed["armed"] is False
        assert runtime.scaffold.state == KernelState.DISARMED

        held = client.post("/hold", json={"reason": "test_hold"}).json()
        assert held["held"] is True and held["stop_confirmed"] is True

        released = client.post("/release").json()
        assert released["ok"] is True and released["held"] is False


def test_reentrant_preempt_callbacks_never_deadlock_on_estop_disarm_shutdown_or_acquire():
    """BLOCKER-01 regression: callbacks reading spine.state/gen/health never deadlock and never block HAL E-Stop."""
    for transition in ("acquire_preempt", "disarm", "estop", "shutdown"):
        cfg = KernelConfig(embodiment_id="pal-tiago-pro", arbiter_hz=50.0, ring_tap_capacity=32)
        spine = KernelSpineScaffold(cfg, _make_tiago_partition())
        events: list[str] = []

        class _OrderHal:
            def read_sensor_bundle(self):
                return None

            def write_actuator_frame(self, command):
                return {"ok": True}

            def emergency_stop_hardware(self, reason: str):
                events.append(f"hal:estop:{reason}")
                return {"ok": True}

            def close(self):
                events.append("hal:close")

        spine.register_hal(_OrderHal())
        spine.boot()
        spine.arm()
        spine.start()

        observed: list[tuple[KernelState, int, bool]] = []

        def _reentrant_cb(_receipt) -> None:
            st = spine.state
            gen = spine.control_generation
            snap = spine.health_snapshot()
            observed.append((st, gen, bool(snap["held"])))
            events.append(f"cb:{st.value}")

        spine.acquire_lease(
            LeaseRequest(
                owner_id="skill:arm_low",
                dof_groups=[DoFGroup.LEFT_ARM],
                control_generation=spine.control_generation,
                priority=LeasePriority.USER_SKILL,
                ttl_ms=5_000.0,
            ),
            on_preempt=_reentrant_cb,
        )

        exc_box: list[BaseException] = []

        def _run() -> None:
            try:
                if transition == "acquire_preempt":
                    spine.acquire_lease(
                        LeaseRequest(
                            owner_id="tracker:high",
                            dof_groups=[DoFGroup.LEFT_ARM],
                            control_generation=spine.control_generation,
                            priority=LeasePriority.USER_TRACKER,
                            ttl_ms=5_000.0,
                        )
                    )
                elif transition == "disarm":
                    spine.disarm("reentrant_test")
                elif transition == "estop":
                    spine.estop("reentrant_estop")
                elif transition == "shutdown":
                    spine.shutdown("reentrant_shutdown")
            except BaseException as exc:
                exc_box.append(exc)

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout=2.0)
        assert not t.is_alive(), f"Deadlock reproduced in {transition}()"
        assert exc_box == [], f"Unexpected error in {transition}(): {exc_box!r}"
        assert len(observed) == 1
        if transition == "estop":
            assert observed[0][0] == KernelState.ESTOP and observed[0][2] is True
            # HAL emergency_stop_hardware MUST execute BEFORE user callback!
            assert events == ["hal:estop:reentrant_estop", "cb:estop"]
        elif transition == "disarm":
            assert observed[0][0] == KernelState.DISARMED
        elif transition == "shutdown":
            assert observed[0][0] == KernelState.SHUTDOWN
            assert events == ["hal:close", "cb:shutdown"]
        elif transition == "acquire_preempt":
            assert observed[0][0] == KernelState.RUNNING


def test_stale_generation_and_deterministic_toctou_vs_disarm_and_shutdown():
    """MAJOR-01 regression: stale gen rejected and acquire_lease vs disarm/shutdown leaves 0 user leases."""
    # 1. Stale or mismatched control_generation rejected on KernelSpineScaffold.
    cfg = KernelConfig(embodiment_id="pal-tiago-pro", arbiter_hz=50.0, ring_tap_capacity=32)
    spine = KernelSpineScaffold(cfg, _make_tiago_partition())
    spine.boot()
    spine.arm()     # gen = 1
    spine.disarm()  # gen = 2
    spine.arm()     # gen = 3
    assert spine.control_generation == 3

    for bad_gen in (0, 1, 2, 4, 99):
        with pytest.raises(LeaseConflictError, match="control_generation"):
            spine.acquire_lease(
                LeaseRequest(
                    owner_id=f"bad-gen-{bad_gen}",
                    dof_groups=[DoFGroup.LEFT_ARM],
                    control_generation=bad_gen,
                    priority=LeasePriority.USER_SKILL,
                    ttl_ms=500.0,
                )
            )
    assert spine.lease_manager.snapshot_active_leases() == {}

    # 2. Deterministic clock_ns interleaving: disarm() / shutdown() firing during acquire_lease()
    #    must NEVER deadlock and NEVER leave a live user lease in DISARMED or SHUTDOWN.
    for race_target in ("disarm", "shutdown"):
        armed_trigger = {"armed": False, "fired": False, "spine": None}

        def _hostile_clock() -> int:
            if armed_trigger["armed"] and not armed_trigger["fired"]:
                armed_trigger["fired"] = True
                sp = armed_trigger["spine"]
                if race_target == "disarm":
                    sp.disarm("toctou_race")
                else:
                    sp.shutdown("toctou_race")
            return 1_000_000_000

        r_spine = KernelSpineScaffold(cfg, _make_tiago_partition(), clock_ns=_hostile_clock)
        armed_trigger["spine"] = r_spine
        r_spine.boot()
        r_spine.arm()
        armed_trigger["armed"] = True

        with pytest.raises(KernelStateError):
            r_spine.acquire_lease(
                LeaseRequest(
                    owner_id="racer",
                    dof_groups=[DoFGroup.LEFT_ARM],
                    control_generation=r_spine.control_generation,
                    priority=LeasePriority.USER_SKILL,
                    ttl_ms=500.0,
                )
            )
        assert r_spine.state == (KernelState.DISARMED if race_target == "disarm" else KernelState.SHUTDOWN)
        assert r_spine.lease_manager.snapshot_active_leases() == {}

    # 3. Multi-threaded race trials: acquire_lease() vs disarm()/shutdown().
    for race_target in ("disarm", "shutdown"):
        for _ in range(40):
            mt_spine = KernelSpineScaffold(cfg, _make_tiago_partition())
            mt_spine.boot()
            mt_spine.arm()
            gen = mt_spine.control_generation
            bar = threading.Barrier(2)

            def _acquirer() -> None:
                bar.wait(timeout=2.0)
                try:
                    mt_spine.acquire_lease(
                        LeaseRequest(
                            owner_id="mt-racer",
                            dof_groups=[DoFGroup.LEFT_ARM],
                            control_generation=gen,
                            priority=LeasePriority.USER_SKILL,
                            ttl_ms=500.0,
                        )
                    )
                except (KernelStateError, LeaseConflictError):
                    pass

            def _stopper() -> None:
                bar.wait(timeout=2.0)
                if race_target == "disarm":
                    mt_spine.disarm("mt_race")
                else:
                    mt_spine.shutdown("mt_race")

            t1 = threading.Thread(target=_acquirer, daemon=True)
            t2 = threading.Thread(target=_stopper, daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=3.0)
            t2.join(timeout=3.0)
            assert not t1.is_alive() and not t2.is_alive()
            assert mt_spine.lease_manager.snapshot_active_leases() == {}


def test_kernel_import_has_zero_ros_and_zero_heavy_sdk_dependencies():
    code = "\n".join(
        [
            "import sys",
            "import nerv_runtime_kernel",
            "from nerv_runtime_sdk.worker import discover",
            "manifests = discover()",
            "assert any(m['id'] == 'kernel' and m['protocol_major'] == 3 and m['protocol_minor'] == 3 for m in manifests)",
            "for forbidden in ('rclpy', 'ros2cli', 'mujoco', 'torch', 'lerobot', 'cv2'):",
            "    assert forbidden not in sys.modules, f'unexpected import: {forbidden}'",
        ]
    )
    res = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
