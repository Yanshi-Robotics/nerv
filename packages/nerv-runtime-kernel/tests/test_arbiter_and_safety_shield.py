"""Failure-first and adversarial tests for WholeBodyArbiter and SafetyShield."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from nerv_runtime_sdk.dof import (
    ActuatorFrame,
    CanonicalActionPacket,
    DoFGroup,
    DoFGroupEntry,
    DoFPartitionSpec,
    DriveMode,
    GroupCommand,
    LeasePriority,
    LeaseRequest,
    SensorBundle,
)

from nerv_runtime_kernel import (
    AlwaysOnGroupProtectedError,
    ArbiterConfig,
    CapsuleSpec,
    DoFLeaseManager,
    DoorwayApproachContext,
    SafetyShield,
    SafetyShieldConfig,
    WholeBodyArbiter,
    capsule_clearance_3d,
    segment_distance_3d,
    twist_from_wheel_velocities,
    wheel_velocities_from_twist,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
EMBODIMENTS_DIR = REPO_ROOT / "packages" / "nerv-embodiment-compiler" / "embodiments"


def _load_compiled_embodiment(emb_id: str) -> tuple[DoFPartitionSpec, dict, dict]:
    comp = EMBODIMENTS_DIR / emb_id / "compiled"
    part = DoFPartitionSpec.model_validate(json.loads((comp / "dof_partitions.json").read_text(encoding="utf-8")))
    jmap = json.loads((comp / "joint_map.json").read_text(encoding="utf-8"))
    reach = json.loads((comp / "reachability_profile.json").read_text(encoding="utf-8"))
    return part, jmap, reach


def _zero_sensor_bundle(arbiter: WholeBodyArbiter, ts_ns: int, *, imu_quat=(1.0, 0.0, 0.0, 0.0), z=0.80) -> SensorBundle:
    names = tuple(s.name for s in arbiter.joint_specs)
    return SensorBundle(
        timestamp_ns=ts_ns,
        step_index=1,
        embodiment_id="test_emb",
        joint_names=names,
        joint_positions_rad=[s.default_pos_si for s in arbiter.joint_specs],
        joint_velocities_rad_s=[0.0 for _ in arbiter.joint_specs],
        joint_efforts_nm=[0.0 for _ in arbiter.joint_specs],
        base_odom={"x": 0.0, "y": 0.0, "z": z, "yaw": 0.0},
        imu={"orientation_wxyz": list(imu_quat)},
    )


def test_arbiter_tiago_pro_hybrid_velocity_wheels_and_position_arms():
    part, jmap, _reach = _load_compiled_embodiment("pal-tiago-pro")
    t_now = [1_000_000_000]
    lm = DoFLeaseManager(partition_spec=part, clock_ns=lambda: t_now[0])
    arbiter = WholeBodyArbiter(part, lm, joint_map=jmap, config=ArbiterConfig(blend_duration_s=0.0))

    grant = lm.acquire(
        LeaseRequest(
            owner_id="skill:mobile_pick",
            dof_groups=[DoFGroup.BASE, DoFGroup.TORSO, DoFGroup.LEFT_ARM, DoFGroup.LEFT_GRIPPER],
            control_generation=1,
            priority=LeasePriority.USER_SKILL,
            ttl_ms=500.0,
        ),
        now_mono_ns=t_now[0],
    )

    pkt = CanonicalActionPacket(
        timestamp_ns=t_now[0],
        control_generation=1,
        source_id="skill:mobile_pick",
        ttl_ms=400.0,
        group_commands={
            DoFGroup.BASE: GroupCommand(
                lease_id=grant.lease_id,
                control_generation=1,
                lease_epoch=grant.lease_epoch,
                dof_group=DoFGroup.BASE,
                timestamp_ns=t_now[0],
                mode="base_twist_2d",
                values=[0.4, 0.25, 0.5],  # Official PAL omni_base is 4-wheel holonomic: preserves vy=0.25!
            ),
            DoFGroup.TORSO: GroupCommand(
                lease_id=grant.lease_id,
                control_generation=1,
                lease_epoch=grant.lease_epoch,
                dof_group=DoFGroup.TORSO,
                timestamp_ns=t_now[0],
                mode="torso_z",
                values=[0.25],
            ),
            DoFGroup.LEFT_GRIPPER: GroupCommand(
                lease_id=grant.lease_id,
                control_generation=1,
                lease_epoch=grant.lease_epoch,
                dof_group=DoFGroup.LEFT_GRIPPER,
                timestamp_ns=t_now[0],
                mode="gripper_norm",
                values=[0.5],
            ),
        },
    )
    outcomes = arbiter.submit_packet(pkt, now_mono_ns=t_now[0])
    assert outcomes == {DoFGroup.BASE: True, DoFGroup.TORSO: True, DoFGroup.LEFT_GRIPPER: True}

    frame = arbiter.synthesize(_zero_sensor_bundle(arbiter, t_now[0]), t_now[0])
    idx = {n: i for i, n in enumerate(frame.joint_names)}

    # 4-wheel holonomic omni_base preserves lateral vy and emits NaN position + non-zero velocity on all 4 wheels.
    assert frame.base_twist_cmd == pytest.approx((0.4, 0.25, 0.5))
    wheel_names = (
        "wheel_front_left_joint",
        "wheel_front_right_joint",
        "wheel_rear_left_joint",
        "wheel_rear_right_joint",
    )
    for wn in wheel_names:
        assert frame.drive_modes[idx[wn]] == DriveMode.VELOCITY_WHEEL
        assert math.isnan(frame.q_target_rad[idx[wn]])
    assert frame.qd_target_rad_s[idx["wheel_front_right_joint"]] > frame.qd_target_rad_s[idx["wheel_front_left_joint"]]

    # Torso and gripper use position_actuator targets.
    assert frame.drive_modes[idx["torso_lift_joint"]] == DriveMode.POSITION_ACTUATOR
    assert frame.q_target_rad[idx["torso_lift_joint"]] == pytest.approx(0.25)
    assert frame.q_target_rad[idx["gripper_left_finger_joint"]] == pytest.approx(0.035)

    # Unleased right arm remains safely at default posture with zero velocity.
    assert DoFGroup.RIGHT_ARM not in frame.source_leases
    assert frame.qd_target_rad_s[idx["arm_right_1_joint"]] == 0.0

    # Verify diff_drive non-holonomic base (rainbow-rby1) still strictly zeroes lateral vy=0.99.
    rby_part, rby_jmap, _ = _load_compiled_embodiment("rainbow-rby1")
    rby_lm = DoFLeaseManager(partition_spec=rby_part, clock_ns=lambda: t_now[0])
    rby_arb = WholeBodyArbiter(rby_part, rby_lm, joint_map=rby_jmap, config=ArbiterConfig(blend_duration_s=0.0))
    rby_grant = rby_lm.acquire(
        LeaseRequest(
            owner_id="skill:rby_drive",
            dof_groups=[DoFGroup.BASE],
            control_generation=1,
            priority=LeasePriority.USER_SKILL,
            ttl_ms=500.0,
        ),
        now_mono_ns=t_now[0],
    )
    assert rby_arb.submit(
        GroupCommand(
            lease_id=rby_grant.lease_id,
            control_generation=1,
            lease_epoch=rby_grant.lease_epoch,
            dof_group=DoFGroup.BASE,
            timestamp_ns=t_now[0],
            mode="base_twist_2d",
            values=[0.4, 0.99, 0.5],
        ),
        now_mono_ns=t_now[0],
    )
    rby_frame = rby_arb.synthesize(_zero_sensor_bundle(rby_arb, t_now[0]), t_now[0])
    rby_idx = {n: i for i, n in enumerate(rby_frame.joint_names)}
    assert rby_frame.base_twist_cmd == pytest.approx((0.4, 0.0, 0.5))
    assert rby_frame.qd_target_rad_s[rby_idx["right_wheel"]] > rby_frame.qd_target_rad_s[rby_idx["left_wheel"]] > 0.0


def test_arbiter_rejects_expired_spoofed_timestamp_and_falls_back_to_safe_hold():
    part, jmap, _reach = _load_compiled_embodiment("rainbow-rby1")
    clock = [1_000_000_000]
    lm = DoFLeaseManager(partition_spec=part, clock_ns=lambda: clock[0])
    arbiter = WholeBodyArbiter(part, lm, joint_map=jmap, config=ArbiterConfig(blend_duration_s=0.0))

    grant = lm.acquire(
        LeaseRequest(
            owner_id="skill:drive",
            dof_groups=[DoFGroup.BASE, DoFGroup.TORSO],
            control_generation=1,
            priority=LeasePriority.USER_SKILL,
            ttl_ms=100.0,
        ),
        now_mono_ns=clock[0],
    )
    # Advance wall clock past lease expiry (100 ms), while attacker spoofs an old timestamp_ns!
    clock[0] = 1_500_000_000
    spoof_cmd = GroupCommand(
        lease_id=grant.lease_id,
        control_generation=1,
        lease_epoch=grant.lease_epoch,
        dof_group=DoFGroup.BASE,
        timestamp_ns=1_020_000_000,  # forged timestamp inside expired window!
        mode="base_twist_2d",
        values=[0.8, 0.0, 0.0],
    )
    assert arbiter.submit(spoof_cmd) is False
    assert arbiter.rejected_count == 1

    frame = arbiter.synthesize(_zero_sensor_bundle(arbiter, clock[0]), clock[0])
    assert frame.base_twist_cmd == (0.0, 0.0, 0.0)
    idx = {n: i for i, n in enumerate(frame.joint_names)}
    assert frame.qd_target_rad_s[idx["left_wheel"]] == 0.0
    assert frame.qd_target_rad_s[idx["right_wheel"]] == 0.0


def test_arbiter_holonomic_4wheel_omni_preserves_lateral_velocity():
    part = DoFPartitionSpec(
        embodiment_id="omni-test",
        kinematic_class="holonomic_omni",
        groups={
            DoFGroup.BASE: DoFGroupEntry(
                joints=["w_fl", "w_fr", "w_rl", "w_rr"],
                control_modes=["base_twist_2d"],
                non_holonomic=False,
            )
        },
    )
    lm = DoFLeaseManager(partition_spec=part, clock_ns=lambda: 1000)
    arbiter = WholeBodyArbiter(part, lm)
    grant = lm.acquire(
        LeaseRequest(
            owner_id="nav",
            dof_groups=[DoFGroup.BASE],
            control_generation=0,
            priority=LeasePriority.USER_SKILL,
            ttl_ms=1000.0,
        ),
        now_mono_ns=1000,
    )
    cmd = GroupCommand(
        lease_id=grant.lease_id,
        control_generation=0,
        lease_epoch=grant.lease_epoch,
        dof_group=DoFGroup.BASE,
        timestamp_ns=1000,
        mode="base_twist_2d",
        values=[0.0, 0.3, 0.0],
    )
    assert arbiter.submit(cmd, now_mono_ns=1000) is True
    frame = arbiter.synthesize(_zero_sensor_bundle(arbiter, 1000), 1000)
    assert frame.base_twist_cmd == pytest.approx((0.0, 0.3, 0.0))
    assert frame.qd_target_rad_s[0] < 0.0 and frame.qd_target_rad_s[1] > 0.0


def test_arbiter_bipedal_g1_always_on_legs_wbc_protection_and_tilt_derating():
    part, jmap, _reach = _load_compiled_embodiment("humanoid-unitree-g1-wbc")
    ts = 2_000_000_000
    lm = DoFLeaseManager(partition_spec=part, always_on_groups=part.always_on_groups, clock_ns=lambda: ts)
    sys_grant = lm.acquire(
        LeaseRequest(
            owner_id="kernel:always_on:legs_wbc",
            dof_groups=[DoFGroup.LEGS_WBC],
            control_generation=1,
            priority=LeasePriority.SYSTEM_BALANCE,
            ttl_ms=30_000.0,
            preemptable=False,
        ),
        now_mono_ns=ts,
    )
    # Normal user skill cannot steal always_on legs_wbc.
    with pytest.raises(AlwaysOnGroupProtectedError):
        lm.acquire(
            LeaseRequest(
                owner_id="skill:rogue_kick",
                dof_groups=[DoFGroup.LEGS_WBC],
                control_generation=1,
                priority=LeasePriority.HUMAN_TELEOP,
                ttl_ms=500.0,
                preempt_conflict_policy="preempt_lower",
            ),
            now_mono_ns=ts,
        )

    arbiter = WholeBodyArbiter(part, lm, joint_map=jmap, config=ArbiterConfig(blend_duration_s=0.0))
    arm_grant = lm.acquire(
        LeaseRequest(
            owner_id="skill:reach",
            dof_groups=[DoFGroup.LEFT_ARM],
            control_generation=1,
            priority=LeasePriority.USER_SKILL,
            ttl_ms=2000.0,
        ),
        now_mono_ns=ts,
    )
    n_arm = len(part.groups[DoFGroup.LEFT_ARM].joints)
    arm_cmd = GroupCommand(
        lease_id=arm_grant.lease_id,
        control_generation=1,
        lease_epoch=arm_grant.lease_epoch,
        dof_group=DoFGroup.LEFT_ARM,
        timestamp_ns=ts,
        mode="joint_pos",
        values=[0.5] * n_arm,
    )
    assert arbiter.submit(arm_cmd, now_mono_ns=ts) is True

    # Upright: full upper-body authority and legs_wbc driven by balance stabilizer.
    f_upright = arbiter.synthesize(_zero_sensor_bundle(arbiter, ts), ts)
    assert f_upright.source_leases[DoFGroup.LEGS_WBC] == sys_grant.lease_id
    assert arbiter.upper_body_scale == pytest.approx(1.0)
    assert arbiter.fallen_detected is False

    # Moderate tilt (0.40 rad pitch -> halfway between 0.25 and 0.55 rad): upper body derated ~0.5.
    tilt_mid = 0.40
    q_mid = (math.cos(tilt_mid / 2.0), 0.0, math.sin(tilt_mid / 2.0), 0.0)
    arbiter.synthesize(_zero_sensor_bundle(arbiter, ts + 10_000_000, imu_quat=q_mid), ts + 10_000_000)
    assert 0.4 < arbiter.upper_body_scale < 0.6
    assert arbiter.fallen_detected is False

    # Severe tilt (1.0 rad): fallen detected, upper body scale drops to 0.0.
    tilt_fall = 1.0
    q_fall = (math.cos(tilt_fall / 2.0), 0.0, math.sin(tilt_fall / 2.0), 0.0)
    cmd_fall = arbiter.synthesize_command(_zero_sensor_bundle(arbiter, ts + 20_000_000, imu_quat=q_fall), ts + 20_000_000)
    assert arbiter.fallen_detected is True
    assert arbiter.upper_body_scale == 0.0
    assert cmd_fall.hold_active is True


def test_safety_shield_deadman_drive_mode_cbf_capsules_thermal_and_doorway():
    cfg = SafetyShieldConfig(
        deadman_ttl_ms=100.0,
        control_dt_s=0.02,
        robot_radius_m=0.25,
        robot_base_width_m=0.50,
        robot_height_m=1.60,
        cbf_d_stop_m=0.20,
        cbf_d_slow_m=0.80,
        min_doorway_margin_per_side_m=0.04,
        thermal_soft_limit_c=65.0,
        thermal_hard_limit_c=80.0,
        joint_limits={"arm_j1": (-1.0, 1.0)},
        velocity_limits={"arm_j1": 2.0, "wheel_l": 10.0, "wheel_r": 10.0},
        torque_limits={"arm_j1": 30.0},
        expected_drive_modes={
            "wheel_l": DriveMode.VELOCITY_WHEEL,
            "wheel_r": DriveMode.VELOCITY_WHEEL,
            "arm_j1": DriveMode.POSITION_ACTUATOR,
        },
    )
    shield = SafetyShield(cfg)
    t0 = 1_000_000_000

    def _frame(ts_ns: int, twist=(0.5, 0.0, 0.0), q_arm=0.02, tau=10.0, bad_mode=False) -> ActuatorFrame:
        return ActuatorFrame(
            timestamp_ns=ts_ns,
            control_generation=1,
            joint_names=("wheel_l", "wheel_r", "arm_j1"),
            drive_modes=(
                DriveMode.POSITION_ACTUATOR if bad_mode else DriveMode.VELOCITY_WHEEL,
                DriveMode.VELOCITY_WHEEL,
                DriveMode.POSITION_ACTUATOR,
            ),
            q_target_rad=[0.0 if bad_mode else math.nan, math.nan, q_arm],
            qd_target_rad_s=[5.0, 5.0, 1.0],
            tau_ff_nm=[0.0, 0.0, tau],
            kp=[0.0, 0.0, 100.0],
            kd=[10.0, 10.0, 8.0],
            base_twist_cmd=twist,
        )

    bundle = SensorBundle(
        timestamp_ns=t0,
        joint_names=("wheel_l", "wheel_r", "arm_j1"),
        joint_positions_rad=[0.0, 0.0, 0.0],
        joint_velocities_rad_s=[0.0, 0.0, 0.0],
    )

    # 1. DriveMode mismatch fails closed with ValueError.
    with pytest.raises(ValueError, match="DriveMode mismatch"):
        shield.filter(_frame(t0, bad_mode=True), bundle, t0)

    # 2. < 1 cycle deadman watchdog triggers immediately past 100 ms.
    shield.record_heartbeat(t0)
    cmd_expired = shield.filter(_frame(t0 + 101_000_000), bundle, t0 + 101_000_000)
    assert cmd_expired.hold_active is True
    assert cmd_expired.actuator_frame.base_twist_cmd == (0.0, 0.0, 0.0)
    assert cmd_expired.actuator_frame.qd_target_rad_s == [0.0, 0.0, 0.0]
    assert shield.last_telemetry().deadman_triggered is True

    # Refresh heartbeat for remaining tests.
    t1 = t0 + 200_000_000
    shield.record_heartbeat(t1)

    # 3. 3D Obstacle CBF: ignores floor (z=0.0) and ceiling (z=2.5), stops forward into table (x=0.40, z=0.75),
    #    and permits retreating backward (vx=-0.4) away from obstacle!
    cmd_floor_only = shield.filter(_frame(t1, twist=(0.5, 0.0, 0.0)), bundle, t1, obstacles_3d=[(0.30, 0.0, 0.0), (0.30, 0.0, 2.5)])
    assert cmd_floor_only.actuator_frame.base_twist_cmd[0] == pytest.approx(0.5)
    assert shield.last_telemetry().cbf_active is False

    cmd_blocked = shield.filter(_frame(t1, twist=(0.5, 0.0, 0.0)), bundle, t1, obstacles_3d=[(0.40, 0.0, 0.75)])
    assert cmd_blocked.actuator_frame.base_twist_cmd[0] == pytest.approx(0.0)
    assert shield.last_telemetry().cbf_active is True

    cmd_retreat = shield.filter(_frame(t1, twist=(-0.4, 0.0, 0.0)), bundle, t1, obstacles_3d=[(0.40, 0.0, 0.75)])
    assert cmd_retreat.actuator_frame.base_twist_cmd[0] == pytest.approx(-0.4)

    # 4. Analytical 3D capsule-pair distance and self-collision blocking.
    assert segment_distance_3d((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.5, 1.0, 0.0), (0.5, 2.0, 0.0)) == pytest.approx(1.0)
    cap_torso = CapsuleSpec("torso", (0.0, 0.0, 0.2), (0.0, 0.0, 1.2), 0.12, ("torso",))
    cap_wrist = CapsuleSpec("left_wrist", (0.15, 0.0, 0.6), (0.20, 0.0, 0.7), 0.05, ("arm_j1",))
    assert capsule_clearance_3d(cap_torso, cap_wrist) < 0.0  # penetrating!
    cmd_self_col = shield.filter(_frame(t1, q_arm=0.8), bundle, t1, capsule_pairs=[(cap_torso, cap_wrist)])
    assert shield.last_telemetry().self_collision_blocked is True
    assert cmd_self_col.actuator_frame.q_target_rad[2] == pytest.approx(0.0)
    assert cmd_self_col.actuator_frame.qd_target_rad_s[2] == 0.0

    # 5. Narrow 0.72 m doorway stow-width gate:
    #    - pal-tiago-pro (0.50 m) stowed -> PASS (+110 mm/side >= 40 mm/side)
    #    - unstowed -> BLOCKED forward, retreat allowed
    #    - 0.675 m wide swept robot -> BLOCKED (+22.5 mm/side < 40 mm/side)
    ctx_pass = DoorwayApproachContext(approaching_doorway=True, doorway_width_m=0.72, current_swept_width_m=0.50, arms_stowed=True)
    cmd_door_ok = shield.filter(_frame(t1, twist=(0.3, 0.0, 0.0)), bundle, t1, doorway_context=ctx_pass)
    assert shield.last_telemetry().doorway_blocked is False
    assert cmd_door_ok.actuator_frame.base_twist_cmd[0] == pytest.approx(0.3)

    ctx_unstowed = DoorwayApproachContext(approaching_doorway=True, doorway_width_m=0.72, current_swept_width_m=0.50, arms_stowed=False)
    cmd_door_unstowed = shield.filter(_frame(t1, twist=(0.3, 0.0, 0.0)), bundle, t1, doorway_context=ctx_unstowed)
    assert shield.last_telemetry().doorway_blocked is True
    assert cmd_door_unstowed.actuator_frame.base_twist_cmd == (0.0, 0.0, 0.0)
    assert cmd_door_unstowed.actuator_frame.qd_target_rad_s[:2] == [0.0, 0.0]

    ctx_wide = DoorwayApproachContext(approaching_doorway=True, doorway_width_m=0.72, current_swept_width_m=0.675, arms_stowed=True)
    cmd_door_wide = shield.filter(_frame(t1, twist=(0.3, 0.0, 0.0)), bundle, t1, doorway_context=ctx_wide)
    assert shield.last_telemetry().doorway_blocked is True
    assert cmd_door_wide.actuator_frame.base_twist_cmd[0] == 0.0
    # Retreating backward from narrow doorway is permitted.
    cmd_door_back = shield.filter(_frame(t1, twist=(-0.2, 0.0, 0.0)), bundle, t1, doorway_context=ctx_wide)
    assert cmd_door_back.actuator_frame.base_twist_cmd[0] == pytest.approx(-0.2)

    # 6. Joint pos / velocity slew / torque clamps + thermal soft derating & hard cutoff.
    cmd_clamped = shield.filter(_frame(t1, q_arm=5.0, tau=99.0), bundle, t1)
    # Max slew in 0.02s at 2.0 rad/s is 0.04 rad from prev_q; torque clamped to 30 Nm.
    assert abs(cmd_clamped.actuator_frame.q_target_rad[2]) <= 1.0
    assert cmd_clamped.actuator_frame.tau_ff_nm[2] == pytest.approx(30.0)

    cmd_warm = shield.filter(_frame(t1, tau=20.0), bundle, t1, joint_temps_c={"arm_j1": 72.5})
    assert shield.last_telemetry().thermal_derate_scale == pytest.approx(0.5)
    assert cmd_warm.actuator_frame.tau_ff_nm[2] == pytest.approx(10.0)

    cmd_hot = shield.filter(_frame(t1, tau=20.0), bundle, t1, joint_temps_c={"arm_j1": 81.0})
    assert shield.last_telemetry().thermal_cutoff is True
    assert cmd_hot.hold_active is True
    assert cmd_hot.actuator_frame.qd_target_rad_s == [0.0, 0.0, 0.0]

    # Non-finite temperature sensor fault fails closed into hold.
    cmd_nan_temp = shield.filter(_frame(t1, tau=20.0), bundle, t1, joint_temps_c={"arm_j1": float("nan")})
    assert shield.last_telemetry().thermal_cutoff is True
    assert cmd_nan_temp.hold_active is True
    assert shield.last_telemetry().hold_reason == "thermal_sensor_non_finite"


@pytest.mark.parametrize(
    "embodiment_id",
    ["pal-tiago-pro", "rainbow-rby1", "humanoid-unitree-g1-wbc", "humanoid-unitree-g1-dex3"],
)
def test_arbiter_loads_every_tier0_compiled_embodiment(embodiment_id: str):
    part, jmap, _reach = _load_compiled_embodiment(embodiment_id)
    lm = DoFLeaseManager(partition_spec=part, always_on_groups=part.always_on_groups, clock_ns=lambda: 1000)
    arbiter = WholeBodyArbiter(part, lm, joint_map=jmap)
    assert len(arbiter.joint_specs) == len(jmap["canonical_order"])
    frame = arbiter.synthesize(_zero_sensor_bundle(arbiter, 1000), 1000)
    assert len(frame.joint_names) == len(arbiter.joint_specs)


def test_cbf_and_doorway_reproject_wheel_velocities_for_diff_drive_holonomic_and_direct_joint_vel():
    """Verify 3D CBF and doorway gating cancel inward wheel velocity across all base topologies."""
    shield_diff = SafetyShield(
        SafetyShieldConfig(
            robot_radius_m=0.25,
            robot_base_width_m=0.50,
            cbf_d_stop_m=0.20,
            cbf_d_slow_m=0.80,
            wheel_track_m=0.40,
            wheel_radius_m=0.08,
            non_holonomic=True,
        )
    )
    t0 = 1_000_000_000
    obs_ahead = [(0.30, 0.0, 0.50)]  # clearance = 0.05 m <= d_stop = 0.20 m
    bundle_2w = SensorBundle(
        timestamp_ns=t0,
        joint_names=("wheel_l", "wheel_r"),
        joint_positions_rad=[0.0, 0.0],
        joint_velocities_rad_s=[0.0, 0.0],
    )

    # Case A: Diff-drive combined forward + turn (vx=0.6, wz=0.5) inside d_stop -> vx_from_wheels == 0.0!
    w_diff = wheel_velocities_from_twist((0.6, 0.0, 0.5), num_wheels=2, wheel_radius_m=0.08, wheel_track_m=0.40)
    assert w_diff is not None
    frame_diff = ActuatorFrame(
        timestamp_ns=t0,
        control_generation=1,
        joint_names=("wheel_l", "wheel_r"),
        drive_modes=(DriveMode.VELOCITY_WHEEL, DriveMode.VELOCITY_WHEEL),
        q_target_rad=[math.nan, math.nan],
        qd_target_rad_s=w_diff,
        tau_ff_nm=[0.0, 0.0],
        kp=[0.0, 0.0],
        kd=[12.0, 12.0],
        base_twist_cmd=(0.6, 0.0, 0.5),
    )
    cmd_diff = shield_diff.filter(frame_diff, bundle_2w, t0, obstacles_3d=obs_ahead)
    assert cmd_diff.actuator_frame.base_twist_cmd[0] == pytest.approx(0.0, abs=1e-9)
    inferred_diff = twist_from_wheel_velocities(
        cmd_diff.actuator_frame.qd_target_rad_s, wheel_radius_m=0.08, wheel_track_m=0.40, non_holonomic=True
    )
    assert inferred_diff is not None
    assert inferred_diff[0] == pytest.approx(0.0, abs=1e-9)
    assert inferred_diff[2] == pytest.approx(cmd_diff.actuator_frame.base_twist_cmd[2], abs=1e-9)

    # Case B: Holonomic 4-wheel (vx=0.5, vy=0.5, wz=0.0) inside d_stop -> vx_from_wheels == 0.0, vy preserved!
    shield_holo = SafetyShield(
        SafetyShieldConfig(
            robot_radius_m=0.25,
            cbf_d_stop_m=0.20,
            cbf_d_slow_m=0.80,
            wheel_track_m=0.40,
            wheel_radius_m=0.08,
        )
    )
    w_holo = wheel_velocities_from_twist(
        (0.5, 0.5, 0.0), num_wheels=4, wheel_radius_m=0.08, wheel_track_m=0.40, non_holonomic=False
    )
    assert w_holo is not None
    frame_holo = ActuatorFrame(
        timestamp_ns=t0,
        control_generation=1,
        joint_names=("w_fl", "w_fr", "w_rl", "w_rr"),
        drive_modes=(DriveMode.VELOCITY_WHEEL,) * 4,
        q_target_rad=[math.nan] * 4,
        qd_target_rad_s=w_holo,
        tau_ff_nm=[0.0] * 4,
        kp=[0.0] * 4,
        kd=[12.0] * 4,
        base_twist_cmd=(0.5, 0.5, 0.0),
    )
    bundle_4w = SensorBundle(
        timestamp_ns=t0,
        joint_names=("w_fl", "w_fr", "w_rl", "w_rr"),
        joint_positions_rad=[0.0] * 4,
        joint_velocities_rad_s=[0.0] * 4,
    )
    cmd_holo = shield_holo.filter(frame_holo, bundle_4w, t0, obstacles_3d=obs_ahead)
    assert cmd_holo.actuator_frame.base_twist_cmd[0] == pytest.approx(0.0, abs=1e-9)
    assert cmd_holo.actuator_frame.base_twist_cmd[1] == pytest.approx(0.5, abs=1e-9)
    inferred_holo = twist_from_wheel_velocities(
        cmd_holo.actuator_frame.qd_target_rad_s, wheel_radius_m=0.08, wheel_track_m=0.40, non_holonomic=False
    )
    assert inferred_holo is not None
    assert inferred_holo[0] == pytest.approx(0.0, abs=1e-9)
    assert inferred_holo[1] == pytest.approx(0.5, abs=1e-9)

    # Case C: Direct wheel joint_vel=[6.0, 6.0] with zero base_twist_cmd MUST be stopped by CBF & doorway!
    frame_direct_jv = ActuatorFrame(
        timestamp_ns=t0,
        control_generation=1,
        joint_names=("wheel_l", "wheel_r"),
        drive_modes=(DriveMode.VELOCITY_WHEEL, DriveMode.VELOCITY_WHEEL),
        q_target_rad=[math.nan, math.nan],
        qd_target_rad_s=[6.0, 6.0],
        tau_ff_nm=[0.0, 0.0],
        kp=[0.0, 0.0],
        kd=[12.0, 12.0],
        base_twist_cmd=(0.0, 0.0, 0.0),
    )
    cmd_jv_obs = shield_diff.filter(frame_direct_jv, bundle_2w, t0, obstacles_3d=obs_ahead)
    assert cmd_jv_obs.actuator_frame.qd_target_rad_s == pytest.approx([0.0, 0.0], abs=1e-9)
    assert shield_diff.last_telemetry().cbf_active is True

    door_ctx = DoorwayApproachContext(
        approaching_doorway=True, doorway_width_m=0.72, current_swept_width_m=0.675, arms_stowed=True
    )
    cmd_jv_door = shield_diff.filter(frame_direct_jv, bundle_2w, t0, doorway_context=door_ctx)
    assert cmd_jv_door.actuator_frame.qd_target_rad_s == pytest.approx([0.0, 0.0], abs=1e-9)
    assert shield_diff.last_telemetry().doorway_blocked is True

    # Unmappable 5-wheel topology fails closed to zero velocity under hazard.
    frame_5w = ActuatorFrame(
        timestamp_ns=t0,
        control_generation=1,
        joint_names=("w0", "w1", "w2", "w3", "w4"),
        drive_modes=(DriveMode.VELOCITY_WHEEL,) * 5,
        q_target_rad=[math.nan] * 5,
        qd_target_rad_s=[5.0] * 5,
        tau_ff_nm=[0.0] * 5,
        kp=[0.0] * 5,
        kd=[12.0] * 5,
        base_twist_cmd=(0.0, 0.0, 0.0),
    )
    cmd_5w = shield_holo.filter(frame_5w, bundle_4w, t0, obstacles_3d=obs_ahead)
    assert cmd_5w.actuator_frame.qd_target_rad_s == [0.0, 0.0, 0.0, 0.0, 0.0]


def test_arbiter_unleased_joints_hold_measured_pose_and_stale_command_trips_deadman():
    """Verify unleased position joints hold q_meas (no 0.0 snap) and stale commands trip deadman."""
    part, jmap, _reach = _load_compiled_embodiment("pal-tiago-pro")
    t0 = 1_000_000_000
    lm = DoFLeaseManager(partition_spec=part, clock_ns=lambda: t0)
    arbiter = WholeBodyArbiter(part, lm, joint_map=jmap, config=ArbiterConfig(blend_duration_s=0.0))
    shield = SafetyShield(SafetyShieldConfig(deadman_ttl_ms=400.0))

    # Lease ONLY BASE (long lease TTL=5000 ms); leave LEFT_ARM unleased at q_meas=1.25 rad!
    base_grant = lm.acquire(
        LeaseRequest(
            owner_id="skill:drive",
            dof_groups=[DoFGroup.BASE],
            control_generation=1,
            priority=LeasePriority.USER_SKILL,
            ttl_ms=5_000.0,
        ),
        now_mono_ns=t0,
    )
    base_cmd = GroupCommand(
        lease_id=base_grant.lease_id,
        control_generation=1,
        lease_epoch=base_grant.lease_epoch,
        dof_group=DoFGroup.BASE,
        timestamp_ns=t0,
        mode="base_twist_2d",
        values=[0.3, 0.0, 0.0],
    )
    assert arbiter.submit(base_cmd, now_mono_ns=t0) is True

    names = tuple(s.name for s in arbiter.joint_specs)
    q_meas_vec = [
        1.25 if n == "arm_left_1_joint" else s.default_pos_si
        for n, s in zip(names, arbiter.joint_specs, strict=True)
    ]
    bundle = SensorBundle(
        timestamp_ns=t0,
        step_index=1,
        embodiment_id="pal-tiago-pro",
        joint_names=names,
        joint_positions_rad=q_meas_vec,
        joint_velocities_rad_s=[0.0] * len(names),
    )

    # Unleased arm_left_1_joint MUST hold 1.25 rad (never snap to default posture)!
    cmd_fresh = arbiter.synthesize_command(bundle, t0, safety_shield=shield)
    idx = {n: i for i, n in enumerate(cmd_fresh.actuator_frame.joint_names)}
    assert cmd_fresh.hold_active is False
    assert cmd_fresh.actuator_frame.q_target_rad[idx["arm_left_1_joint"]] == pytest.approx(1.25)

    # 2.0 s later (lease still active for 5.0 s, NO manual record_heartbeat() call):
    # stale pending base command MUST trip < 1 cycle deadman hold immediately!
    t_stale = t0 + 2_000_000_000
    bundle_stale = bundle.model_copy(update={"timestamp_ns": t_stale, "step_index": 2})
    cmd_stale = arbiter.synthesize_command(bundle_stale, t_stale, safety_shield=shield)
    assert cmd_stale.hold_active is True
    assert shield.last_telemetry().deadman_triggered is True
    assert cmd_stale.actuator_frame.base_twist_cmd == (0.0, 0.0, 0.0)
    for wn in (
        "wheel_front_left_joint",
        "wheel_front_right_joint",
        "wheel_rear_left_joint",
        "wheel_rear_right_joint",
    ):
        assert cmd_stale.actuator_frame.qd_target_rad_s[idx[wn]] == 0.0
