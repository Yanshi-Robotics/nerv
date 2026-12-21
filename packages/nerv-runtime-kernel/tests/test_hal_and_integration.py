"""Failure-first tests for Zero-ROS HAL transports, SHM benchmark/cleanup, Zenoh bus & full kernel cycle."""
from __future__ import annotations

import base64
import json
import math
from pathlib import Path
import subprocess
import sys
import threading

import numpy as np
from pydantic import ValidationError
import pytest

from nerv_runtime_sdk.dof import (
    ActuatorFrame,
    CanonicalActionPacket,
    ControlCommand,
    DoFGroup,
    DoFGroupEntry,
    DoFPartitionSpec,
    DriveMode,
    GroundTruthLeakageError,
    GroupCommand,
    LeasePriority,
    LeaseRequest,
    SensorBundle,
)

from nerv_runtime_kernel import (
    ArbiterConfig,
    HalTransportError,
    InProcessZenohBus,
    KernelConfig,
    KernelSpineScaffold,
    KernelState,
    SafetyShield,
    SafetyShieldConfig,
    ShmDoubleBufferChannel,
    VendorSdkRegistry,
    WholeBodyArbiter,
    WorldAdapterDirectHal,
    WorldAdapterIpcShmHal,
    WorldSimZmqHal,
    ZenohShmBus,
    ZeroRosSpatialCore,
    benchmark_shm_roundtrip,
)


def _make_partition() -> DoFPartitionSpec:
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
        },
    )


def _sample_control_command(ts_ns: int) -> ControlCommand:
    return ControlCommand(
        timestamp_ns=ts_ns,
        control_generation=3,
        actuator_frame=ActuatorFrame(
            timestamp_ns=ts_ns,
            control_generation=3,
            joint_names=("base_left_wheel", "base_right_wheel", "torso_lift_z", "left_arm_1"),
            drive_modes=(
                DriveMode.VELOCITY_WHEEL,
                DriveMode.VELOCITY_WHEEL,
                DriveMode.POSITION_ACTUATOR,
                DriveMode.POSITION_ACTUATOR,
            ),
            q_target_rad=[math.nan, math.nan, 0.22, 0.45],
            qd_target_rad_s=[3.5, 4.5, 0.0, 0.0],
            tau_ff_nm=[0.0, 0.0, 1.2, -0.5],
            kp=[0.0, 0.0, 200.0, 120.0],
            kd=[12.0, 12.0, 15.0, 10.0],
            source_leases={DoFGroup.BASE: "lease-base", DoFGroup.TORSO: "lease-torso"},
            base_twist_cmd=(0.32, 0.0, 0.10),
        ),
        safety_filtered=True,
        hold_active=False,
        source_id="kernel:safety_shield",
        lease_ids={DoFGroup.BASE: "lease-base"},
    )


def test_direct_hal_roundtrip_estop_and_zero_gt_enforcement():
    hal = WorldAdapterDirectHal(
        embodiment_id="pal-tiago-pro",
        joint_names=("base_left_wheel", "base_right_wheel", "torso_lift_z", "left_arm_1"),
    )
    cmd = _sample_control_command(1_000_000_000)
    ack = hal.write_actuator_frame(cmd)
    assert ack["ok"] is True and ack["transport"] == "direct"
    sns = hal.read_sensor_bundle()
    assert sns.joint_positions_rad[2] == pytest.approx(0.22)
    assert sns.joint_velocities_rad_s[0] == pytest.approx(3.5)

    estop_ack = hal.emergency_stop_hardware("watchdog")
    assert estop_ack["estop"] is True
    assert hal.read_sensor_bundle().joint_velocities_rad_s == [0.0, 0.0, 0.0, 0.0]

    hal.close()
    with pytest.raises(HalTransportError, match="closed"):
        hal.read_sensor_bundle()

    # GT leakage in custom read_fn fails closed inside SensorBundle validation.
    bad_hal = WorldAdapterDirectHal(read_fn=lambda: {"timestamp_ns": 1, "metadata": {"world_xy": [1.0, 2.0]}})
    with pytest.raises((GroundTruthLeakageError, ValidationError), match="Ground-truth key"):
        bad_hal.read_sensor_bundle()


def test_ipc_shm_hal_roundtrip_estop_benchmark_and_zero_dev_shm_leaks():
    shm_root = Path("/dev/shm")
    with WorldAdapterIpcShmHal(embodiment_id="pal-tiago-pro", slot_capacity=32_768) as kernel_hal:
        sensor_seg = kernel_hal.sensor_shm_name
        cmd_seg = kernel_hal.command_shm_name
        if shm_root.exists():
            assert (shm_root / sensor_seg).exists()
            assert (shm_root / cmd_seg).exists()

        with WorldAdapterIpcShmHal.attach(sensor_seg, cmd_seg, embodiment_id="pal-tiago-pro") as adapter_hal:
            cmd = _sample_control_command(5_000_000_000)
            ack = kernel_hal.write_actuator_frame(cmd)
            assert ack["ok"] is True and ack["transport"] == "ipc_shm"

            got_cmd = adapter_hal.adapter_read_command()
            assert got_cmd is not None
            assert got_cmd.control_generation == 3
            assert math.isnan(got_cmd.actuator_frame.q_target_rad[0])
            assert got_cmd.actuator_frame.q_target_rad[2] == pytest.approx(0.22)
            assert got_cmd.actuator_frame.qd_target_rad_s[:2] == pytest.approx([3.5, 4.5])
            assert got_cmd.actuator_frame.base_twist_cmd == pytest.approx((0.32, 0.0, 0.10))

            sns_in = SensorBundle(
                timestamp_ns=5_000_000_000,
                step_index=42,
                embodiment_id="pal-tiago-pro",
                joint_names=cmd.actuator_frame.joint_names,
                joint_positions_rad=[0.0, 0.0, 0.21, 0.44],
                joint_velocities_rad_s=[3.4, 4.4, 0.0, 0.0],
                joint_efforts_nm=[1.0, 1.0, 10.0, 2.0],
                base_odom={"x": 1.2, "y": -0.3, "z": 0.0, "yaw": 0.15},
            )
            adapter_hal.adapter_publish_sensor(sns_in)
            sns_out = kernel_hal.read_sensor_bundle()
            assert sns_out.step_index == 42
            assert sns_out.joint_positions_rad == pytest.approx([0.0, 0.0, 0.21, 0.44])
            assert sns_out.base_odom["x"] == pytest.approx(1.2)

            # Hardware E-Stop latches immediately in POSIX SHM header.
            assert adapter_hal.adapter_is_estop_latched() is False
            kernel_hal.emergency_stop_hardware("shm_estop_test")
            assert adapter_hal.adapter_is_estop_latched() is True

    # Strictly zero /dev/shm segment leaks after context exit!
    if shm_root.exists():
        assert not (shm_root / sensor_seg).exists()
        assert not (shm_root / cmd_seg).exists()

    # Oversized payload rejected cleanly without corrupting SHM.
    with ShmDoubleBufferChannel(slot_capacity=128) as small_ch:
        seg = small_ch.name
        with pytest.raises(HalTransportError, match="exceeds slot_capacity"):
            small_ch.write_bytes(b"x" * 200)
    if shm_root.exists():
        assert not (shm_root / seg).exists()

    # Real POSIX SHM round-trip latency gate: p95 MUST be < 0.35 ms!
    bench = benchmark_shm_roundtrip(iterations=300, joint_count=24)
    assert bench["p95_ms"] < 0.35, f"SHM round-trip p95 exceeded 0.35 ms budget: {bench}"


def test_world_sim_zmq_hal_against_local_rep_server():
    zmq = pytest.importorskip("zmq")
    ctx = zmq.Context.instance()
    rep_sock = ctx.socket(zmq.REP)
    port = rep_sock.bind_to_random_port("tcp://127.0.0.1")
    url = f"tcp://127.0.0.1:{port}"
    received_ops: list[dict] = []
    stop_evt = threading.Event()

    def _serve() -> None:
        rep_sock.setsockopt(zmq.RCVTIMEO, 100)
        while not stop_evt.is_set():
            try:
                raw = rep_sock.recv()
            except zmq.Again:
                continue
            msg = json.loads(raw.decode("utf-8"))
            received_ops.append(msg)
            op = msg.get("op")
            if op == "read":
                reply = {
                    "ok": True,
                    "t": 1.25,
                    "joint_names": ["base_left_wheel", "base_right_wheel", "torso_lift_z", "left_arm_1"],
                    "joint_pos": [0.0, 0.0, 0.2, 0.1],
                    "joint_vel": [1.0, 1.0, 0.0, 0.0],
                    "odom_xy": [0.5, -0.2],
                    "odom_yaw": 0.3,
                    "base_height": 0.0,
                    "imu_quat": [1.0, 0.0, 0.0, 0.0],
                }
            elif op == "sensors":
                reply = {"ok": True, "sensors": ["head_rgbd"]}
            elif op == "sensor":
                reply = {"ok": True, "data": base64.b64encode(b"JPEGDATA").decode("ascii"), "mime": "image/jpeg"}
            else:
                reply = {"ok": True}
            rep_sock.send(json.dumps(reply).encode("utf-8"))
        rep_sock.close(0)

    srv = threading.Thread(target=_serve, daemon=True)
    srv.start()
    try:
        hal = WorldSimZmqHal(url, embodiment_id="pal-tiago-pro", motor_timeout_ms=1000, camera_timeout_ms=1000)
        sns = hal.read_sensor_bundle()
        assert sns.sim_time_ns == 1_250_000_000
        assert sns.base_odom["x"] == pytest.approx(0.5)
        assert hal.list_sensors() == ["head_rgbd"]
        img, mime, _src = hal.read_camera_frame("head_rgbd")
        assert img == b"JPEGDATA" and mime == "image/jpeg"

        # Writing VELOCITY_WHEEL NaN q_target succeeds with strict RFC-8259 JSON (no NaN token).
        w_ack = hal.write_actuator_frame(_sample_control_command(1_250_000_000))
        assert w_ack["ok"] is True
        e_ack = hal.emergency_stop_hardware("zmq_test_estop")
        assert e_ack["estop"] is True
        hal.close()
    finally:
        stop_evt.set()
        srv.join(timeout=2.0)

    ops = [m["op"] for m in received_ops]
    assert "read" in ops and "write" in ops and "sensor" in ops and "close" in ops
    assert any(m.get("estop") is True for m in received_ops if m.get("op") == "write")


def test_zenoh_buses_and_vendor_sdk_registry():
    bus = InProcessZenohBus()
    seen = []
    bus.subscribe("/sensor/camera/**", lambda env: seen.append(env))
    bus.publish("/sensor/camera/head_rgbd/info", {"fx": 415.7})
    bus.publish("/sensor/joint_states", b"raw-bytes")
    assert len(seen) == 1
    assert seen[0].encoding == "application/json"

    with pytest.raises(GroundTruthLeakageError):
        bus.publish("/gt/world_state", b"secret")
    with pytest.raises(GroundTruthLeakageError):
        bus.subscribe("/gt/**", lambda _e: None)
    bus.close()

    shm_root = Path("/dev/shm")
    with ZenohShmBus(slot_capacity=4096) as zshm:
        env = zshm.publish_shm(
            "/sensor/lidar/points",
            b"ARROW_IPC_PAYLOAD_3D",
            encoding="application/vnd.apache.arrow.stream",
        )
        assert env.shm_channel
        seg = env.shm_channel
        seq, _ts, payload = zshm.read_shm_latest("/sensor/lidar/points")
        assert seq == 1 and payload == b"ARROW_IPC_PAYLOAD_3D"
    if shm_root.exists():
        assert not (shm_root / seg).exists()

    reg = VendorSdkRegistry()
    probes = reg.probe_all()
    assert set(probes.keys()) >= {"orbbec", "realsense", "franka", "unitree_sdk2", "agilex_piper"}
    reg.register_factory("orbbec", lambda serial="0": {"driver": "mock_orbbec", "serial": serial})
    assert reg.create_adapter("orbbec", serial="G335")["driver"] == "mock_orbbec"
    with pytest.raises(HalTransportError):
        reg.create_adapter("franka")


def test_full_kernel_spine_step_control_cycle_and_estop_safety_wiring():
    part = _make_partition()
    clock = [1_000_000_000]
    cfg = KernelConfig(embodiment_id="pal-tiago-pro", arbiter_hz=50.0, ring_tap_capacity=64, default_deadman_ttl_ms=100.0)
    spine = KernelSpineScaffold(cfg, part, clock_ns=lambda: clock[0])

    arbiter = WholeBodyArbiter(part, spine.lease_manager, config=ArbiterConfig(blend_duration_s=0.0))
    shield = SafetyShield(
        SafetyShieldConfig(
            deadman_ttl_ms=100.0,
            robot_radius_m=0.25,
            robot_base_width_m=0.50,
            cbf_d_stop_m=0.20,
            cbf_d_slow_m=0.80,
        )
    )
    spatial = ZeroRosSpatialCore(kinematics="diff_drive", robot_width_m=0.50)

    with WorldAdapterIpcShmHal(embodiment_id="pal-tiago-pro") as kernel_hal:
        with WorldAdapterIpcShmHal.attach(
            kernel_hal.sensor_shm_name,
            kernel_hal.command_shm_name,
            embodiment_id="pal-tiago-pro",
        ) as adapter_hal:
            spine.register_arbiter(arbiter)
            spine.register_safety_shield(shield)
            spine.register_spatial_core(spatial)
            spine.register_hal(kernel_hal)

            spine.boot()
            spine.arm()
            spine.start()

            grant = spine.acquire_lease(
                LeaseRequest(
                    owner_id="skill:approach",
                    dof_groups=[DoFGroup.BASE, DoFGroup.TORSO],
                    control_generation=spine.control_generation,
                    priority=LeasePriority.USER_SKILL,
                    ttl_ms=2_000.0,
                )
            )
            # Publish Zero-GT sensor state from adapter side.
            jnames = tuple(s.name for s in arbiter.joint_specs)
            adapter_hal.adapter_publish_sensor(
                SensorBundle(
                    timestamp_ns=clock[0],
                    step_index=1,
                    embodiment_id="pal-tiago-pro",
                    joint_names=jnames,
                    joint_positions_rad=[0.0] * len(jnames),
                    joint_velocities_rad_s=[0.0] * len(jnames),
                )
            )

            # Feed a 3D obstacle point cloud directly in front at x=0.40 m, z=0.60 m -> CBF must stop forward vx!
            pkt = CanonicalActionPacket(
                timestamp_ns=clock[0],
                control_generation=spine.control_generation,
                source_id="skill:approach",
                ttl_ms=500.0,
                group_commands={
                    DoFGroup.BASE: GroupCommand(
                        lease_id=grant.lease_id,
                        control_generation=spine.control_generation,
                        lease_epoch=grant.lease_epoch,
                        dof_group=DoFGroup.BASE,
                        timestamp_ns=clock[0],
                        mode="base_twist_2d",
                        values=[0.5, 0.0, 0.0],
                    ),
                },
            )
            obs_cloud = np.array([[0.40, 0.0, 0.60], [0.40, 0.05, 0.60], [0.40, -0.05, 0.60]])
            out = spine.step_control_cycle(action_packet=pkt, point_cloud=obs_cloud)
            assert out["ok"] is True
            assert out["safety_filtered"] is True
            assert out["control_command"].actuator_frame.base_twist_cmd[0] == pytest.approx(0.0)
            assert shield.last_telemetry().cbf_active is True

            # Verify filtered command arrived across POSIX SHM.
            got_cmd = adapter_hal.adapter_read_command()
            assert got_cmd is not None and got_cmd.safety_filtered is True
            assert got_cmd.actuator_frame.base_twist_cmd[0] == pytest.approx(0.0)

            # Advance clock past 100 ms deadman TTL and replay stale packet -> < 1 cycle deadman triggers!
            clock[0] += 150_000_000
            stale_out = spine.step_control_cycle(action_packet=pkt)
            assert stale_out["hold_active"] is True
            assert shield.last_telemetry().deadman_triggered is True

            # Trigger E-Stop: SHM estop flag latches immediately & step_control_cycle skips actuation write!
            spine.estop("operator_emergency")
            assert spine.state == KernelState.ESTOP
            assert adapter_hal.adapter_is_estop_latched() is True
            post_estop = spine.step_control_cycle()
            assert post_estop["hold_active"] is True
            assert post_estop["hal_ack"]["skipped"] == "state_estop"

            # Releasing E-Stop transitions to DISARMED and clears the SHM estop latch!
            spine.release_estop()
            assert spine.state == KernelState.DISARMED
            assert adapter_hal.adapter_is_estop_latched() is False

            # Verify telemetry landed on lock-free KernelRingTap with zero /gt/* topics.
            frames = spine.ring_tap.drain()
            topics = {f.topic for f in frames}
            assert "/sensor/joint_states" in topics
            assert "/control/action_cmd" in topics
            assert not any(t.startswith("/gt") for t in topics)

            spine.shutdown()


def test_concurrent_step_control_cycle_vs_estop_never_overwrites_hardware_estop():
    """Adversarial race: in-flight step_control_cycle() must never land a non-hold HAL write after estop()."""
    part = _make_partition()
    for _trial in range(30):
        cfg = KernelConfig(embodiment_id="pal-tiago-pro", arbiter_hz=50.0, ring_tap_capacity=64)
        spine = KernelSpineScaffold(cfg, part)
        arbiter = WholeBodyArbiter(part, spine.lease_manager, config=ArbiterConfig(blend_duration_s=0.0))
        shield = SafetyShield(SafetyShieldConfig(deadman_ttl_ms=5_000.0))
        events: list[str] = []

        def _on_write(cmd: ControlCommand) -> dict[str, object]:
            events.append("write_hold" if cmd.hold_active else "write_motion")
            return {"ok": True}

        def _on_estop(reason: str) -> dict[str, object]:
            events.append(f"estop:{reason}")
            return {"ok": True, "estop": True}

        hal = WorldAdapterDirectHal(
            embodiment_id="pal-tiago-pro",
            joint_names=tuple(s.name for s in arbiter.joint_specs),
            write_fn=_on_write,
            estop_fn=_on_estop,
        )
        spine.register_arbiter(arbiter)
        spine.register_safety_shield(shield)
        spine.register_hal(hal)
        spine.boot()
        spine.arm()
        spine.start()

        grant = spine.acquire_lease(
            LeaseRequest(
                owner_id="skill:race",
                dof_groups=[DoFGroup.BASE],
                control_generation=spine.control_generation,
                priority=LeasePriority.USER_SKILL,
                ttl_ms=5_000.0,
            )
        )
        ts = spine._clock_ns()
        pkt = CanonicalActionPacket(
            timestamp_ns=ts,
            control_generation=spine.control_generation,
            source_id="skill:race",
            ttl_ms=1_000.0,
            group_commands={
                DoFGroup.BASE: GroupCommand(
                    lease_id=grant.lease_id,
                    control_generation=spine.control_generation,
                    lease_epoch=grant.lease_epoch,
                    dof_group=DoFGroup.BASE,
                    timestamp_ns=ts,
                    mode="base_twist_2d",
                    values=[0.4, 0.0, 0.0],
                )
            },
        )

        bar = threading.Barrier(2)

        def _stepper() -> None:
            bar.wait(timeout=2.0)
            spine.step_control_cycle(action_packet=pkt)

        def _estopper() -> None:
            bar.wait(timeout=2.0)
            spine.estop("race_estop")

        t1 = threading.Thread(target=_stepper, daemon=True)
        t2 = threading.Thread(target=_estopper, daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        assert not t1.is_alive() and not t2.is_alive()
        assert events[-1] == "estop:race_estop", f"HAL event after estop: {events}"
        spine.shutdown()


def test_kernel_import_isolation_zero_ros_zero_zmq_zero_hardware_sdks():
    code = "\n".join(
        [
            "import sys",
            "import nerv_runtime_kernel",
            "for forbidden in ('rclpy', 'ros2cli', 'zmq', 'mujoco', 'torch', 'lerobot', 'cv2', 'pyorbbecsdk', 'pyrealsense2', 'pylibfranka', 'zenoh'):",
            "    assert forbidden not in sys.modules, f'unexpected import: {forbidden}'",
        ]
    )
    res = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
