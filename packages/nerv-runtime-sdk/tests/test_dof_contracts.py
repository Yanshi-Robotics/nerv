"""Failure-first unit and adversarial tests for nerv_runtime_sdk.dof."""
from __future__ import annotations

import math

import numpy as np
import pytest
from pydantic import ValidationError

from nerv_runtime_sdk.dof import (
    ALL_MCAP_TOPICS,
    DOF_GROUP_RANK,
    DOF_LOCK_ORDER,
    GT_TOPICS,
    KERNEL_LOCK_GRAPH,
    MCAP_TOPIC_GT_CONTACTS,
    MCAP_TOPIC_GT_TASK_PREDICATES,
    MCAP_TOPIC_GT_WORLD_STATE,
    META_TOPICS,
    SENSOR_TOPICS,
    ActuatorFrame,
    CameraFrameMeta,
    CameraOpticalFrame,
    CanonicalActionPacket,
    ControlCommand,
    DoFGroup,
    DoFGroupEntry,
    DoFLease,
    DoFPartitionSpec,
    DriveMode,
    GroundTruthLeakageError,
    GroupCommand,
    LeasePriority,
    LeaseState,
    SensorBundle,
    assert_lock_graph_acyclic,
    assert_no_gt_leakage,
    canonical_dof_order,
    normalize_quat_wxyz,
    opengl_to_opencv_extrinsics,
)


def test_dof_group_nine_rank_total_order():
    expected = (
        DoFGroup.LEGS_WBC,
        DoFGroup.BASE,
        DoFGroup.TORSO,
        DoFGroup.LEFT_ARM,
        DoFGroup.LEFT_GRIPPER,
        DoFGroup.RIGHT_ARM,
        DoFGroup.RIGHT_GRIPPER,
        DoFGroup.HEAD,
        DoFGroup.AUX,
    )
    assert DOF_LOCK_ORDER == expected
    assert len(DOF_LOCK_ORDER) == 9
    assert [DOF_GROUP_RANK[g] for g in DOF_LOCK_ORDER] == list(range(9))
    assert canonical_dof_order(["aux", "head", "base", "left_arm", "base"]) == (
        DoFGroup.BASE,
        DoFGroup.LEFT_ARM,
        DoFGroup.HEAD,
        DoFGroup.AUX,
    )
    with pytest.raises(ValueError, match="Unknown DoFGroup"):
        canonical_dof_order(["base", "tail_rotor"])


def test_kernel_lock_graph_acyclic_and_cycle_rejection():
    topo = assert_lock_graph_acyclic(KERNEL_LOCK_GRAPH)
    assert set(topo) == set(KERNEL_LOCK_GRAPH)
    for src, dsts in KERNEL_LOCK_GRAPH.items():
        for dst in dsts:
            assert topo.index(src) < topo.index(dst)

    # Self-loop must fail.
    with pytest.raises(ValueError, match="Cycle detected"):
        assert_lock_graph_acyclic({"A": ("A",)})

    # 2-node ABBA cycle must fail.
    with pytest.raises(ValueError, match="Cycle detected"):
        assert_lock_graph_acyclic({"L1": ("L2",), "L2": ("L1",)})

    # 3-node multi-hop cycle in a subgraph must fail.
    cyclic = dict(KERNEL_LOCK_GRAPH)
    cyclic["L3_safety_shield_lock"] = ("L0_lifecycle_lock",)
    with pytest.raises(ValueError, match="Cycle detected"):
        assert_lock_graph_acyclic(cyclic)


def test_dof_partition_spec_valid_and_malformed_rejection():
    spec = DoFPartitionSpec(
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
            DoFGroup.LEFT_ARM: DoFGroupEntry(joints=["left_j1", "left_j2"], control_modes=["joint_pos"]),
        },
    )
    assert spec.schema_version == 2

    # Overlapping joint across two DoF groups must fail.
    with pytest.raises(ValidationError, match="multiple DoF groups"):
        DoFPartitionSpec(
            embodiment_id="bad-overlap",
            kinematic_class="fixed_base",
            groups={
                DoFGroup.LEFT_ARM: DoFGroupEntry(joints=["shared_j"], control_modes=["joint_pos"]),
                DoFGroup.RIGHT_ARM: DoFGroupEntry(joints=["shared_j"], control_modes=["joint_pos"]),
            },
        )

    # Out-of-order lock_order must fail.
    with pytest.raises(ValidationError, match="DOF_LOCK_ORDER"):
        DoFPartitionSpec(
            embodiment_id="bad-order",
            kinematic_class="fixed_base",
            lock_order=[DoFGroup.RIGHT_ARM, DoFGroup.LEFT_ARM],
            groups={
                DoFGroup.LEFT_ARM: DoFGroupEntry(joints=["l1"], control_modes=["joint_pos"]),
                DoFGroup.RIGHT_ARM: DoFGroupEntry(joints=["r1"], control_modes=["joint_pos"]),
            },
        )

    # always_on_groups without entry.always_on=True must fail.
    with pytest.raises(ValidationError, match="always_on=True"):
        DoFPartitionSpec(
            embodiment_id="bad-wbc",
            kinematic_class="bipedal_wbc",
            always_on_groups=[DoFGroup.LEGS_WBC],
            groups={
                DoFGroup.LEGS_WBC: DoFGroupEntry(
                    joints=["left_hip"], control_modes=["joint_pos"], always_on=False
                ),
            },
        )


def test_dof_lease_ttl_renewal_and_revocation():
    lease = DoFLease(
        lease_id="lease-01",
        owner_id="skill:pick",
        dof_groups=[DoFGroup.RIGHT_GRIPPER, DoFGroup.RIGHT_ARM],
        control_generation=3,
        lease_epoch=1,
        priority=LeasePriority.USER_SKILL,
        ttl_ms=250.0,
        granted_mono_ns=1_000_000_000,
    )
    # Canonical ordering applied automatically.
    assert lease.dof_groups == (DoFGroup.RIGHT_ARM, DoFGroup.RIGHT_GRIPPER)
    assert lease.deadline_mono_ns == 1_250_000_000
    assert lease.covers(DoFGroup.RIGHT_ARM) and not lease.covers(DoFGroup.BASE)
    assert lease.is_active(1_250_000_000) is True
    assert lease.is_expired(1_250_000_000) is False
    assert lease.is_expired(1_250_000_001) is True
    assert lease.is_active(1_250_000_001) is False

    # Renew before expiry extends deadline.
    lease.renew(ttl_ms=500.0, now_mono_ns=1_200_000_000)
    assert lease.deadline_mono_ns == 1_700_000_000
    assert lease.is_active(1_600_000_000) is True

    # Renew after expiry fails closed.
    with pytest.raises(ValueError, match="cannot renew"):
        lease.renew(ttl_ms=200.0, now_mono_ns=1_800_000_000)

    # Revocation immediately invalidates lease and blocks renewal.
    lease.revoke(reason="operator_estop", now_mono_ns=1_300_000_000)
    assert lease.revoked is True
    assert lease.state == LeaseState.REVOKED
    assert lease.is_active(1_300_000_000) is False
    with pytest.raises(ValueError, match="cannot renew"):
        lease.renew(ttl_ms=200.0, now_mono_ns=1_300_000_000)


def test_four_stage_control_lowering_chain_and_hybrid_drive_modes():
    cmd_base = GroupCommand(
        lease_id="lease-b",
        control_generation=2,
        lease_epoch=4,
        dof_group=DoFGroup.BASE,
        timestamp_ns=10_000,
        mode="base_twist_2d",
        values=[0.25, 0.0, -0.1],
    )
    cmd_grip = GroupCommand(
        lease_id="lease-g",
        control_generation=2,
        lease_epoch=4,
        dof_group=DoFGroup.LEFT_GRIPPER,
        timestamp_ns=10_000,
        mode="gripper_norm",
        values=[0.8],
        frame="joint_space",
    )
    packet = CanonicalActionPacket(
        timestamp_ns=10_000,
        control_generation=2,
        source_id="skill:grasp",
        ttl_ms=400.0,
        group_commands={DoFGroup.BASE: cmd_base, DoFGroup.LEFT_GRIPPER: cmd_grip},
    )
    assert len(packet.group_commands) == 2

    # Hybrid velocity_wheel (NaN position permitted) + position_actuator frame.
    frame = ActuatorFrame(
        timestamp_ns=10_000,
        control_generation=2,
        joint_names=("base_left_wheel", "base_right_wheel", "left_gripper"),
        drive_modes=(DriveMode.VELOCITY_WHEEL, DriveMode.VELOCITY_WHEEL, DriveMode.POSITION_ACTUATOR),
        q_target_rad=[math.nan, math.nan, 0.65],
        qd_target_rad_s=[2.0, 2.0, 0.0],
        tau_ff_nm=[0.0, 0.0, 0.0],
        kp=[0.0, 0.0, 40.0],
        kd=[5.0, 5.0, 2.0],
        source_leases={DoFGroup.BASE: "lease-b", DoFGroup.LEFT_GRIPPER: "lease-g"},
        base_twist_cmd=(0.25, 0.0, -0.1),
    )
    ctrl = ControlCommand(
        timestamp_ns=10_000,
        control_generation=2,
        actuator_frame=frame,
        safety_filtered=True,
        source_id="skill:grasp",
        lease_ids={DoFGroup.BASE: "lease-b"},
    )
    assert ctrl.safety_filtered is True

    # Adversarial checks: NaN on position_actuator must fail; mismatched packet key must fail.
    with pytest.raises(ValidationError, match="velocity_wheel"):
        ActuatorFrame(
            timestamp_ns=10_000,
            control_generation=2,
            joint_names=("left_gripper",),
            drive_modes=(DriveMode.POSITION_ACTUATOR,),
            q_target_rad=[math.nan],
            qd_target_rad_s=[0.0],
            tau_ff_nm=[0.0],
            kp=[10.0],
            kd=[1.0],
        )
    with pytest.raises(ValidationError, match="does not match"):
        CanonicalActionPacket(
            timestamp_ns=10_000,
            control_generation=2,
            source_id="bad",
            ttl_ms=100.0,
            group_commands={DoFGroup.HEAD: cmd_base},
        )
    with pytest.raises(ValidationError, match="outside \\[0.0, 1.0\\]"):
        GroupCommand(
            lease_id="l",
            control_generation=1,
            dof_group=DoFGroup.LEFT_GRIPPER,
            timestamp_ns=1,
            mode="gripper_norm",
            values=[1.2],
        )


def test_opengl_to_opencv_extrinsics_and_quat_normalization():
    basis = opengl_to_opencv_extrinsics()
    assert np.allclose(basis, np.diag([1.0, -1.0, -1.0, 1.0]))
    assert np.isclose(np.linalg.det(basis[:3, :3]), 1.0)

    # OpenGL camera looking along +X_base: R_rub columns = (right=-Y, up=+Z, back=-X).
    t_rub = np.array(
        [
            [0.0, 0.0, -1.0, 0.2],
            [-1.0, 0.0, 0.0, 0.0],
            [0.0, 1.0, 0.0, 1.2],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    t_rdf = opengl_to_opencv_extrinsics(t_rub)
    # In OpenCV RDF: +Z_cam points forward (+X_base), +Y_cam points down (-Z_base), +X_cam right (-Y_base).
    assert np.allclose(t_rdf[:3, 0], [0.0, -1.0, 0.0])
    assert np.allclose(t_rdf[:3, 1], [0.0, 0.0, -1.0])
    assert np.allclose(t_rdf[:3, 2], [1.0, 0.0, 0.0])
    assert np.allclose(t_rdf[:3, 3], [0.2, 0.0, 1.2])
    # Involution check: converting twice recovers original.
    assert np.allclose(opengl_to_opencv_extrinsics(t_rdf), t_rub)

    with pytest.raises(ValueError, match="shape \\(4, 4\\)"):
        opengl_to_opencv_extrinsics(np.eye(3))
    with pytest.raises(ValueError, match="finite"):
        bad = np.eye(4)
        bad[0, 3] = math.nan
        opengl_to_opencv_extrinsics(bad)

    q = normalize_quat_wxyz([0.0, 3.0, 4.0, 0.0])
    assert math.isclose(sum(v * v for v in q), 1.0, rel_tol=1e-12)
    assert q == pytest.approx((0.0, 0.6, 0.8, 0.0))
    assert normalize_quat_wxyz([-2.0, 0.0, 0.0, 0.0], canonical_hemisphere=True) == pytest.approx(
        (1.0, 0.0, 0.0, 0.0)
    )
    with pytest.raises(ValueError, match="strictly positive"):
        normalize_quat_wxyz([0.0, 0.0, 0.0, 0.0])
    with pytest.raises(ValueError, match="finite"):
        normalize_quat_wxyz([1.0, math.inf, 0.0, 0.0])
    with pytest.raises(ValueError, match="4 elements"):
        normalize_quat_wxyz([1.0, 0.0, 0.0])


def test_frozen_16_mcap_channels_and_gt_leakage_rejection():
    assert len(SENSOR_TOPICS) == 12
    assert len(META_TOPICS) == 1
    assert len(GT_TOPICS) == 3
    assert len(ALL_MCAP_TOPICS) == 16
    assert SENSOR_TOPICS.isdisjoint(GT_TOPICS)

    # Clean sensor plane passes.
    assert_no_gt_leakage(list(SENSOR_TOPICS) + ["/sensor/camera/head_rgb/video", "/sensor/tactile/left"])

    # Every privileged /gt/* channel and disguised variants fail closed.
    for leaked in (
        MCAP_TOPIC_GT_WORLD_STATE,
        MCAP_TOPIC_GT_CONTACTS,
        MCAP_TOPIC_GT_TASK_PREDICATES,
        "/GT/world_state",
        "/sim/gt/contacts",
        "gt/task_predicates",
    ):
        with pytest.raises(GroundTruthLeakageError):
            assert_no_gt_leakage(["/sensor/joint_states", leaked])


def test_sensor_bundle_modality_honesty_and_gt_key_rejection():
    bundle = SensorBundle(
        timestamp_ns=123_456,
        embodiment_id="pal-tiago-pro",
        joint_names=("torso_lift_z",),
        joint_positions_rad=[0.25],
        gripper_norm={"left_gripper": 0.5},
        base_odom={"x": 1.0, "y": -0.2, "yaw": 0.1},
        cameras={
            "head_rgb": CameraFrameMeta(
                sensor_id="camera:head",
                stream_key="head_rgb",
                optical_frame=CameraOpticalFrame.OPENCV_RDF,
                width=640,
                height=480,
                has_hardware_depth=True,
                depth_present=True,
            )
        },
    )
    assert bundle.cameras["head_rgb"].optical_frame == CameraOpticalFrame.OPENCV_RDF

    # Pure-RGB camera cannot report depth_present=True.
    with pytest.raises(ValidationError, match="Modality violation"):
        CameraFrameMeta(
            sensor_id="camera:head",
            stream_key="head_rgb",
            width=640,
            height=480,
            has_hardware_depth=False,
            depth_present=True,
        )

    # Ground-truth canary keys inside SensorBundle must fail closed.
    for bad_key in ("world_xy", "cat_gt_pos", "cam_xpos", "truth", "/gt/world_state"):
        with pytest.raises(ValidationError, match="Ground-truth key"):
            SensorBundle(timestamp_ns=10, metadata={"nested": {bad_key: [1.0, 2.0]}})
