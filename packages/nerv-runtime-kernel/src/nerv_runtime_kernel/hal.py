"""Zero-ROS Hardware Abstraction Layer (Direct, ZMQ, POSIX SHM, Zenoh-style Bus & Vendor Registry)."""
from __future__ import annotations

import atexit
import base64
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import importlib.util
import json
import math
from multiprocessing import shared_memory
import struct
import threading
import time
from typing import Any, Literal
import uuid
import weakref

from nerv_runtime_sdk.dof import (
    ActuatorFrame,
    ControlCommand,
    DoFGroup,
    DriveMode,
    SensorBundle,
    assert_no_gt_leakage,
)

# ---------------------------------------------------------------------------
# Wire & Binary Framing Constants
# ---------------------------------------------------------------------------

OP_SPAWN = "spawn"
OP_READ = "read"
OP_WRITE = "write"
OP_RESET = "reset"
OP_SENSORS = "sensors"
OP_SENSOR = "sensor"
OP_EPOCH = "epoch"
OP_CLOSE = "close"

_SHM_MAGIC = b"NERVSHM2"
_SHM_VERSION = 2
# Header: magic(8s), version(I), slot_capacity(I), active_slot(I), estop_flag(I),
#         seq(Q), timestamp_ns(Q), slot0_len(I), slot1_len(I), reserved(16s) -> 64 bytes.
_SHM_HEADER_STRUCT = struct.Struct("<8sIIIIQQII16s")
assert _SHM_HEADER_STRUCT.size == 64

_DRIVE_MODE_LIST: tuple[DriveMode, ...] = tuple(DriveMode)
_DRIVE_MODE_TO_CODE: dict[DriveMode, int] = {m: idx for idx, m in enumerate(_DRIVE_MODE_LIST)}
_CODE_TO_DRIVE_MODE: dict[int, DriveMode] = {idx: m for idx, m in enumerate(_DRIVE_MODE_LIST)}

_CMD_BIN_MAGIC = b"NCMD"
_SNS_BIN_MAGIC = b"NSNS"


class HalTransportError(RuntimeError):
    """Raised on HAL transport, framing, or hardware-bus communication failure."""


def _wire_dumps(obj: Mapping[str, Any]) -> bytes:
    """Serialize a strict RFC-8259 JSON wire frame (forbidding NaN/Infinity tokens)."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _wire_loads(raw: bytes) -> dict[str, Any]:
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise HalTransportError(f"Expected JSON object on HAL wire, got {type(parsed).__name__}")
    return parsed


# ---------------------------------------------------------------------------
# Fast Zero-ROS Binary Codecs for POSIX SHM IPC (< 0.05 ms encode+decode)
# ---------------------------------------------------------------------------


def pack_control_command_binary(command: ControlCommand) -> bytes:
    """Pack a ``ControlCommand`` into a compact deterministic binary frame for POSIX SHM."""
    frame = command.actuator_frame
    n = len(frame.joint_names)
    meta_bytes = json.dumps(
        {
            "j": list(frame.joint_names),
            "s": command.source_id,
            "l": {g.value: lid for g, lid in command.lease_ids.items()},
            "sl": {g.value: lid for g, lid in frame.source_leases.items()},
        },
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    flags = (1 if command.safety_filtered else 0) | (2 if command.hold_active else 0)
    header = struct.pack(
        "<4sQQQBBHI3d",
        _CMD_BIN_MAGIC,
        command.timestamp_ns,
        frame.timestamp_ns,
        command.control_generation,
        flags,
        0,
        n,
        len(meta_bytes),
        frame.base_twist_cmd[0],
        frame.base_twist_cmd[1],
        frame.base_twist_cmd[2],
    )
    modes_bytes = bytes(_DRIVE_MODE_TO_CODE[m] for m in frame.drive_modes)
    vec_bytes = struct.pack(
        f"<{5 * n}d",
        *frame.q_target_rad,
        *frame.qd_target_rad_s,
        *frame.tau_ff_nm,
        *frame.kp,
        *frame.kd,
    )
    return header + modes_bytes + vec_bytes + meta_bytes


def unpack_control_command_binary(raw: bytes | memoryview) -> ControlCommand:
    """Unpack a binary SHM frame back into a validated ``ControlCommand``."""
    head_fmt = "<4sQQQBBHI3d"
    head_sz = struct.calcsize(head_fmt)
    if len(raw) < head_sz:
        raise HalTransportError("Truncated binary ControlCommand header")
    magic, ts_ns, frame_ts_ns, gen, flags, _pad, n, meta_len, vx, vy, wz = struct.unpack_from(head_fmt, raw, 0)
    if magic != _CMD_BIN_MAGIC:
        raise HalTransportError(f"Invalid binary ControlCommand magic: {magic!r}")
    offset = head_sz
    modes_end = offset + n
    vec_end = modes_end + 5 * n * 8
    meta_end = vec_end + meta_len
    if len(raw) < meta_end:
        raise HalTransportError("Truncated binary ControlCommand payload")
    mode_codes = bytes(raw[offset:modes_end])
    drive_modes = tuple(_CODE_TO_DRIVE_MODE[c] for c in mode_codes)
    vec = struct.unpack_from(f"<{5 * n}d", raw, modes_end)
    q = list(vec[0:n])
    qd = list(vec[n : 2 * n])
    tau = list(vec[2 * n : 3 * n])
    kp = list(vec[3 * n : 4 * n])
    kd = list(vec[4 * n : 5 * n])
    meta = json.loads(bytes(raw[vec_end:meta_end]).decode("utf-8"))
    joint_names = tuple(meta["j"])
    source_leases = {DoFGroup(k): v for k, v in meta.get("sl", {}).items()}
    lease_ids = {DoFGroup(k): v for k, v in meta.get("l", {}).items()}
    frame = ActuatorFrame(
        timestamp_ns=frame_ts_ns,
        control_generation=gen,
        joint_names=joint_names,
        drive_modes=drive_modes,
        q_target_rad=q,
        qd_target_rad_s=qd,
        tau_ff_nm=tau,
        kp=kp,
        kd=kd,
        source_leases=source_leases,
        base_twist_cmd=(vx, vy, wz),
    )
    return ControlCommand(
        timestamp_ns=ts_ns,
        control_generation=gen,
        actuator_frame=frame,
        safety_filtered=bool(flags & 1),
        hold_active=bool(flags & 2),
        source_id=str(meta.get("s", "")),
        lease_ids=lease_ids,
    )


def pack_sensor_bundle_binary(bundle: SensorBundle) -> bytes:
    """Pack a Zero-GT ``SensorBundle`` into a compact deterministic binary frame for POSIX SHM."""
    n = len(bundle.joint_names)
    has_q = 1 if bundle.joint_positions_rad else 0
    has_qd = 2 if bundle.joint_velocities_rad_s else 0
    has_eff = 4 if bundle.joint_efforts_nm else 0
    has_lidar = 8 if bundle.lidar_3d_present else 0
    flags = has_q | has_qd | has_eff | has_lidar

    meta_obj = {
        "e": bundle.embodiment_id,
        "ep": bundle.episode_id,
        "we": bundle.world_epoch,
        "j": list(bundle.joint_names),
        "g": bundle.gripper_norm,
        "o": bundle.base_odom,
        "i": bundle.imu,
        "c": {k: v.model_dump(mode="json") for k, v in bundle.cameras.items()},
        "t": bundle.tactile,
        "m": bundle.metadata,
        "st": bundle.sim_time_ns,
        "wt": bundle.wall_time_ns,
    }
    meta_bytes = json.dumps(meta_obj, separators=(",", ":"), allow_nan=False).encode("utf-8")
    header = struct.pack(
        "<4sQQBHI",
        _SNS_BIN_MAGIC,
        bundle.timestamp_ns,
        bundle.step_index,
        flags,
        n,
        len(meta_bytes),
    )
    parts = [header]
    if has_q:
        parts.append(struct.pack(f"<{n}d", *bundle.joint_positions_rad))
    if has_qd:
        parts.append(struct.pack(f"<{n}d", *bundle.joint_velocities_rad_s))
    if has_eff:
        parts.append(struct.pack(f"<{n}d", *bundle.joint_efforts_nm))
    parts.append(meta_bytes)
    return b"".join(parts)


def unpack_sensor_bundle_binary(raw: bytes | memoryview) -> SensorBundle:
    """Unpack a binary SHM frame back into a validated Zero-GT ``SensorBundle``."""
    head_fmt = "<4sQQBHI"
    head_sz = struct.calcsize(head_fmt)
    if len(raw) < head_sz:
        raise HalTransportError("Truncated binary SensorBundle header")
    magic, ts_ns, step_idx, flags, n, meta_len = struct.unpack_from(head_fmt, raw, 0)
    if magic != _SNS_BIN_MAGIC:
        raise HalTransportError(f"Invalid binary SensorBundle magic: {magic!r}")
    offset = head_sz
    q: list[float] = []
    qd: list[float] = []
    eff: list[float] = []
    if flags & 1:
        q = list(struct.unpack_from(f"<{n}d", raw, offset))
        offset += 8 * n
    if flags & 2:
        qd = list(struct.unpack_from(f"<{n}d", raw, offset))
        offset += 8 * n
    if flags & 4:
        eff = list(struct.unpack_from(f"<{n}d", raw, offset))
        offset += 8 * n
    if len(raw) < offset + meta_len:
        raise HalTransportError("Truncated binary SensorBundle metadata")
    meta = json.loads(bytes(raw[offset : offset + meta_len]).decode("utf-8"))
    return SensorBundle(
        timestamp_ns=ts_ns,
        sim_time_ns=meta.get("st"),
        wall_time_ns=meta.get("wt"),
        step_index=step_idx,
        episode_id=str(meta.get("ep", "")),
        world_epoch=str(meta.get("we", "")),
        embodiment_id=str(meta.get("e", "")),
        joint_names=tuple(meta.get("j", ())),
        joint_positions_rad=q,
        joint_velocities_rad_s=qd,
        joint_efforts_nm=eff,
        gripper_norm=meta.get("g", {}),
        base_odom=meta.get("o", {}),
        imu=meta.get("i", {}),
        cameras=meta.get("c", {}),
        lidar_3d_present=bool(flags & 8),
        tactile=meta.get("t", {}),
        metadata=meta.get("m", {}),
    )


# ---------------------------------------------------------------------------
# HAL Transport 1: Direct In-Process WorldAdapter HAL
# ---------------------------------------------------------------------------


class WorldAdapterDirectHal:
    """In-process direct HAL implementing ``HalTransportHook`` under leaf lock ``L4_hal_io_lock``."""

    def __init__(
        self,
        *,
        embodiment_id: str = "direct_sim",
        joint_names: tuple[str, ...] = (),
        read_fn: Callable[[], SensorBundle] | None = None,
        write_fn: Callable[[ControlCommand], dict[str, Any]] | None = None,
        estop_fn: Callable[[str], dict[str, Any]] | None = None,
        close_fn: Callable[[], None] | None = None,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._io_lock = threading.Lock()
        self._embodiment_id = str(embodiment_id)
        self._joint_names = tuple(joint_names)
        self._read_fn = read_fn
        self._write_fn = write_fn
        self._estop_fn = estop_fn
        self._close_fn = close_fn
        self._clock_ns = clock_ns

        self._step_index = 0
        self._q_state: dict[str, float] = {j: 0.0 for j in self._joint_names}
        self._qd_state: dict[str, float] = {j: 0.0 for j in self._joint_names}
        self._last_command: ControlCommand | None = None
        self._estop_events: list[tuple[int, str]] = []
        self._closed = False

    @property
    def last_command(self) -> ControlCommand | None:
        with self._io_lock:
            return self._last_command

    @property
    def estop_events(self) -> list[tuple[int, str]]:
        with self._io_lock:
            return list(self._estop_events)

    def read_sensor_bundle(self) -> SensorBundle:
        with self._io_lock:
            if self._closed:
                raise HalTransportError("WorldAdapterDirectHal is closed")
            if self._read_fn is not None:
                bundle = self._read_fn()
                if not isinstance(bundle, SensorBundle):
                    bundle = SensorBundle.model_validate(bundle)
                return bundle
            ts = self._clock_ns()
            names = self._joint_names
            return SensorBundle(
                timestamp_ns=ts,
                step_index=self._step_index,
                embodiment_id=self._embodiment_id,
                joint_names=names,
                joint_positions_rad=[self._q_state.get(j, 0.0) for j in names],
                joint_velocities_rad_s=[self._qd_state.get(j, 0.0) for j in names],
                joint_efforts_nm=[0.0 for _ in names],
                base_odom={"x": 0.0, "y": 0.0, "z": 0.0, "yaw": 0.0},
                imu={"orientation_wxyz": [1.0, 0.0, 0.0, 0.0]},
            )

    def write_actuator_frame(self, command: ControlCommand) -> dict[str, Any]:
        with self._io_lock:
            if self._closed:
                raise HalTransportError("WorldAdapterDirectHal is closed")
            self._last_command = command
            self._step_index += 1
            if self._write_fn is not None:
                return dict(self._write_fn(command))
            frame = command.actuator_frame
            if not self._joint_names:
                self._joint_names = frame.joint_names
            for name, mode, q_t, qd_t in zip(
                frame.joint_names,
                frame.drive_modes,
                frame.q_target_rad,
                frame.qd_target_rad_s,
                strict=True,
            ):
                if mode == DriveMode.VELOCITY_WHEEL:
                    self._qd_state[name] = qd_t
                elif not math.isnan(q_t):
                    self._q_state[name] = q_t
                    self._qd_state[name] = qd_t
            return {
                "ok": True,
                "transport": "direct",
                "step_index": self._step_index,
                "control_generation": command.control_generation,
            }

    def emergency_stop_hardware(self, reason: str) -> dict[str, Any]:
        with self._io_lock:
            ts = self._clock_ns()
            self._estop_events.append((ts, str(reason)))
            for name in list(self._qd_state):
                self._qd_state[name] = 0.0
            if self._estop_fn is not None:
                return dict(self._estop_fn(reason))
            return {"ok": True, "transport": "direct", "estop": True, "reason": str(reason)}

    def close(self) -> None:
        with self._io_lock:
            if self._closed:
                return
            self._closed = True
            close_fn = self._close_fn
        if close_fn is not None:
            close_fn()


# ---------------------------------------------------------------------------
# HAL Transport 2: Dual-Channel ZMQ Bus HAL (Lazy zmq import, Zero-ROS)
# ---------------------------------------------------------------------------


class _ZmqReqChannel:
    """Serialized ZMQ REQ channel with automatic socket recovery on timeout/error."""

    def __init__(self, zmq_mod: Any, url: str, timeout_ms: int) -> None:
        self._zmq = zmq_mod
        self._url = url
        self._timeout_ms = int(timeout_ms)
        self._ctx = zmq_mod.Context.instance()
        self._lock = threading.Lock()
        self._closed = False
        self._sock = self._connect()

    def _connect(self) -> Any:
        sock = self._ctx.socket(self._zmq.REQ)
        sock.setsockopt(self._zmq.RCVTIMEO, self._timeout_ms)
        sock.setsockopt(self._zmq.SNDTIMEO, self._timeout_ms)
        sock.setsockopt(self._zmq.LINGER, 0)
        sock.connect(self._url)
        return sock

    def request(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise HalTransportError("ZMQ channel is closed")
            try:
                self._sock.send(_wire_dumps(msg))
                rep = _wire_loads(self._sock.recv())
            except Exception as exc:
                self._sock.close(0)
                self._sock = self._connect()
                raise HalTransportError(f"ZMQ op {msg.get('op')!r} failed: {exc}") from exc
        if not rep.get("ok", False):
            raise HalTransportError(str(rep.get("error") or f"ZMQ op {msg.get('op')!r} refused"))
        return rep

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._sock.close(0)


class WorldSimZmqHal:
    """Dual-channel ZMQ HAL matching NERV's simulation motor + camera bus contract.

    ``pyzmq`` is imported lazily on ``connect()`` so module import stays zero-dependency.
    Motor and camera channels are strictly independent so slow camera renders never stall
    actuation or emergency-stop writes.
    """

    def __init__(
        self,
        url: str,
        *,
        embodiment_id: str = "",
        joint_names: tuple[str, ...] = (),
        motor_timeout_ms: int = 2000,
        camera_timeout_ms: int = 10_000,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        if not url:
            raise ValueError("ZMQ endpoint url must be non-empty")
        self._url = str(url)
        self._embodiment_id = str(embodiment_id)
        self._joint_names = tuple(joint_names)
        self._motor_timeout_ms = int(motor_timeout_ms)
        self._camera_timeout_ms = int(camera_timeout_ms)
        self._clock_ns = clock_ns

        self._io_lock = threading.Lock()
        self._motor: _ZmqReqChannel | None = None
        self._camera: _ZmqReqChannel | None = None
        self._last_q: list[float] = []
        self._step_index = 0
        self._closed = False

    def connect(self) -> None:
        """Lazily import ``zmq`` and open independent motor & camera REQ sockets."""
        with self._io_lock:
            if self._closed:
                raise HalTransportError("WorldSimZmqHal has been closed")
            if self._motor is not None:
                return
            try:
                import zmq  # Lazy import by design.
            except ImportError as exc:
                raise HalTransportError("pyzmq is required for WorldSimZmqHal.connect()") from exc
            self._motor = _ZmqReqChannel(zmq, self._url, self._motor_timeout_ms)
            self._camera = _ZmqReqChannel(zmq, self._url, self._camera_timeout_ms)

    def _ensure_motor(self) -> _ZmqReqChannel:
        if self._motor is None:
            self.connect()
        assert self._motor is not None
        return self._motor

    def _ensure_camera(self) -> _ZmqReqChannel:
        if self._camera is None:
            self.connect()
        assert self._camera is not None
        return self._camera

    def spawn(
        self,
        joint_names: tuple[str, ...],
        *,
        pd_mode: str = "implicit",
        kp: list[float] | None = None,
        kd: list[float] | None = None,
        torque_limit: list[float] | None = None,
        default_pos: list[float] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        motor = self._ensure_motor()
        self._joint_names = tuple(joint_names)
        return motor.request(
            {
                "op": OP_SPAWN,
                "joint_names": list(joint_names),
                "pd_mode": pd_mode,
                "kp": list(kp or []),
                "kd": list(kd or []),
                "torque_limit": list(torque_limit or []),
                "default_pos": list(default_pos or []),
                "extra": dict(extra or {}),
            }
        )

    def read_sensor_bundle(self) -> SensorBundle:
        motor = self._ensure_motor()
        rep = motor.request({"op": OP_READ})
        q = [float(v) for v in rep.get("joint_pos", [])]
        qd = [float(v) for v in rep.get("joint_vel", [])]
        names = tuple(rep.get("joint_names", [])) or self._joint_names
        if not names and q:
            names = tuple(f"j{i}" for i in range(len(q)))
        with self._io_lock:
            self._last_q = list(q)
            self._step_index += 1
            step_idx = self._step_index

        t_s = float(rep.get("t", 0.0))
        sim_ns = max(0, int(round(t_s * 1e9)))
        odom_xy = rep.get("odom_xy") or [0.0, 0.0]
        base_odom = {
            "x": float(odom_xy[0]) if len(odom_xy) >= 1 else 0.0,
            "y": float(odom_xy[1]) if len(odom_xy) >= 2 else 0.0,
            "z": float(rep.get("base_height", 0.0)),
            "yaw": float(rep.get("odom_yaw", 0.0)),
        }
        imu: dict[str, Any] = {}
        if rep.get("imu_quat"):
            imu["orientation_wxyz"] = [float(v) for v in rep["imu_quat"]]
        if rep.get("imu_gyro"):
            imu["angular_velocity_rad_s"] = [float(v) for v in rep["imu_gyro"]]
        if rep.get("imu_acc"):
            imu["linear_accel_m_s2"] = [float(v) for v in rep["imu_acc"]]

        return SensorBundle(
            timestamp_ns=self._clock_ns(),
            sim_time_ns=sim_ns,
            step_index=step_idx,
            world_epoch=str(rep.get("epoch", "")),
            embodiment_id=self._embodiment_id,
            joint_names=names,
            joint_positions_rad=q,
            joint_velocities_rad_s=qd,
            base_odom=base_odom,
            imu=imu,
            metadata=dict(rep.get("extra") or {}),
        )

    def write_actuator_frame(self, command: ControlCommand) -> dict[str, Any]:
        motor = self._ensure_motor()
        frame = command.actuator_frame
        # Encode velocity_wheel NaN positions cleanly as None / velocity target for strict JSON.
        targets = [
            float(qd) if mode == DriveMode.VELOCITY_WHEEL else float(q)
            for mode, q, qd in zip(frame.drive_modes, frame.q_target_rad, frame.qd_target_rad_s, strict=True)
        ]
        msg: dict[str, Any] = {
            "op": OP_WRITE,
            "targets": targets,
            "kp": list(frame.kp),
            "kd": list(frame.kd),
            "drive_modes": [m.value for m in frame.drive_modes],
            "qd_targets": list(frame.qd_target_rad_s),
            "tau_ff": list(frame.tau_ff_nm),
            "base_twist_cmd": list(frame.base_twist_cmd),
            "control_generation": command.control_generation,
            "hold_active": command.hold_active,
        }
        rep = motor.request(msg)
        return {"ok": True, "transport": "zmq", "reply": rep}

    def list_sensors(self) -> list[str]:
        motor = self._ensure_motor()
        return list(motor.request({"op": OP_SENSORS}).get("sensors", []))

    def read_camera_frame(self, name: str) -> tuple[bytes, str, dict[str, Any]]:
        cam = self._ensure_camera()
        rep = cam.request({"op": OP_SENSOR, "name": str(name)})
        return base64.b64decode(rep["data"]), str(rep.get("mime", "image/jpeg")), dict(rep.get("source") or {})

    def emergency_stop_hardware(self, reason: str) -> dict[str, Any]:
        motor = self._ensure_motor()
        with self._io_lock:
            hold_targets = list(self._last_q) if self._last_q else [0.0 for _ in self._joint_names]
        rep = motor.request(
            {
                "op": OP_WRITE,
                "targets": hold_targets,
                "qd_targets": [0.0 for _ in hold_targets],
                "base_twist_cmd": [0.0, 0.0, 0.0],
                "hold_active": True,
                "estop": True,
                "reason": str(reason),
            }
        )
        return {"ok": True, "transport": "zmq", "estop": True, "reason": str(reason), "reply": rep}

    def close(self) -> None:
        with self._io_lock:
            if self._closed:
                return
            self._closed = True
            motor = self._motor
            cam = self._camera
            self._motor = None
            self._camera = None
        if motor is not None:
            try:
                motor.request({"op": OP_CLOSE})
            except Exception:
                pass
            motor.close()
        if cam is not None:
            cam.close()


# ---------------------------------------------------------------------------
# HAL Transport 3: Real POSIX SharedMemory Zero-Copy Double-Buffered IPC HAL
# ---------------------------------------------------------------------------

_ACTIVE_CREATOR_SHM_CHANNELS: set[weakref.ref[ShmDoubleBufferChannel]] = set()
_ATEXIT_LOCK = threading.Lock()


def _cleanup_dangling_shm_channels() -> None:
    with _ATEXIT_LOCK:
        refs = list(_ACTIVE_CREATOR_SHM_CHANNELS)
    for ref in refs:
        ch = ref()
        if ch is not None:
            try:
                ch.close(unlink=True)
            except Exception:
                pass


atexit.register(_cleanup_dangling_shm_channels)


class ShmDoubleBufferChannel:
    """Real POSIX ``multiprocessing.shared_memory`` double-buffered zero-copy IPC ring channel.

    Eliminates torn reads via ping-pong double buffering (writes go to ``1 - active_slot``,
    then flip ``active_slot`` and ``seq``) and guarantees zero ``/dev/shm`` leaks via
    context-manager support, idempotent ``close()``, and an ``atexit`` safety net.
    """

    def __init__(
        self,
        *,
        name: str | None = None,
        slot_capacity: int = 65_536,
        create: bool = True,
    ) -> None:
        if create:
            if slot_capacity < 64 or slot_capacity > 64 * 1024 * 1024:
                raise ValueError(f"slot_capacity must be in [64, 67108864], got {slot_capacity!r}")
            seg_name = name or f"nerv_shm_{uuid.uuid4().hex[:12]}"
            total_size = _SHM_HEADER_STRUCT.size + 2 * int(slot_capacity)
            shm = shared_memory.SharedMemory(name=seg_name, create=True, size=total_size)
            self._shm: shared_memory.SharedMemory | None = shm
            self._creator = True
            self._slot_capacity = int(slot_capacity)
            self._name = shm.name
            _SHM_HEADER_STRUCT.pack_into(
                shm.buf,
                0,
                _SHM_MAGIC,
                _SHM_VERSION,
                self._slot_capacity,
                0,
                0,
                0,
                0,
                0,
                0,
                b"\x00" * 16,
            )
            self._weak_ref = weakref.ref(self)
            with _ATEXIT_LOCK:
                _ACTIVE_CREATOR_SHM_CHANNELS.add(self._weak_ref)
        else:
            if not name:
                raise ValueError("SharedMemory segment name is required when create=False")
            shm = shared_memory.SharedMemory(name=name, create=False)
            magic, version, cap, _active, _estop, _seq, _ts, _l0, _l1, _res = _SHM_HEADER_STRUCT.unpack_from(
                shm.buf, 0
            )
            if magic != _SHM_MAGIC or version != _SHM_VERSION:
                shm.close()
                raise HalTransportError(
                    f"SharedMemory segment {name!r} header mismatch: magic={magic!r}, version={version!r}"
                )
            self._shm = shm
            self._creator = False
            self._slot_capacity = int(cap)
            self._name = shm.name
            self._weak_ref = None

        self._lock = threading.Lock()
        self._closed = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def slot_capacity(self) -> int:
        return self._slot_capacity

    @property
    def is_creator(self) -> bool:
        return self._creator

    def _slot_offset(self, slot: int) -> int:
        return _SHM_HEADER_STRUCT.size + slot * self._slot_capacity

    def write_bytes(self, payload: bytes | bytearray | memoryview, *, timestamp_ns: int | None = None) -> int:
        """Write ``payload`` into the inactive buffer slot and publish the new sequence number."""
        nbytes = len(payload)
        if nbytes > self._slot_capacity:
            raise HalTransportError(
                f"SHM payload ({nbytes} B) exceeds slot_capacity ({self._slot_capacity} B)"
            )
        ts = time.monotonic_ns() if timestamp_ns is None else int(timestamp_ns)
        with self._lock:
            if self._closed or self._shm is None or self._shm.buf is None:
                raise HalTransportError("ShmDoubleBufferChannel is closed")
            buf = self._shm.buf
            _m, _v, cap, active_slot, estop_flag, seq, _old_ts, l0, l1, _r = _SHM_HEADER_STRUCT.unpack_from(buf, 0)
            target_slot = 1 - (active_slot & 1)
            off = _SHM_HEADER_STRUCT.size + target_slot * cap
            buf[off : off + nbytes] = payload
            new_seq = seq + 1
            if target_slot == 0:
                l0 = nbytes
            else:
                l1 = nbytes
            _SHM_HEADER_STRUCT.pack_into(
                buf,
                0,
                _SHM_MAGIC,
                _SHM_VERSION,
                cap,
                target_slot,
                estop_flag,
                new_seq,
                ts,
                l0,
                l1,
                b"\x00" * 16,
            )
            return int(new_seq)

    def read_latest(self) -> tuple[int, int, bytes]:
        """Read ``(seq, timestamp_ns, payload_bytes)`` tear-free via double-buffer seqlock check."""
        with self._lock:
            if self._closed or self._shm is None or self._shm.buf is None:
                raise HalTransportError("ShmDoubleBufferChannel is closed")
            buf = self._shm.buf
            for _attempt in range(4):
                _m, _v, cap, active_slot, _estop, seq1, ts1, l0, l1, _r = _SHM_HEADER_STRUCT.unpack_from(buf, 0)
                if seq1 == 0:
                    return 0, 0, b""
                slot = active_slot & 1
                length = l0 if slot == 0 else l1
                if length < 0 or length > cap:
                    raise HalTransportError(f"Corrupted SHM payload length {length} > {cap}")
                off = _SHM_HEADER_STRUCT.size + slot * cap
                # Copy to bytes immediately so no exported memoryview blocks close().
                data = bytes(buf[off : off + length])
                _m2, _v2, _c2, _a2, _e2, seq2, _ts2, _l0_2, _l1_2, _r2 = _SHM_HEADER_STRUCT.unpack_from(buf, 0)
                # At most 1 concurrent write can only touch (1 - slot), leaving `slot` untouched.
                if seq2 - seq1 <= 1:
                    return int(seq1), int(ts1), data
            raise HalTransportError("Concurrent writer outran double-buffer seqlock after 4 retries")

    def set_estop(self, active: bool) -> None:
        """Atomically latch or clear the hardware e-stop flag bit in the SHM header."""
        with self._lock:
            if self._closed or self._shm is None or self._shm.buf is None:
                raise HalTransportError("ShmDoubleBufferChannel is closed")
            buf = self._shm.buf
            _m, _v, cap, active_slot, _estop, seq, ts, l0, l1, _r = _SHM_HEADER_STRUCT.unpack_from(buf, 0)
            _SHM_HEADER_STRUCT.pack_into(
                buf,
                0,
                _SHM_MAGIC,
                _SHM_VERSION,
                cap,
                active_slot,
                1 if active else 0,
                seq,
                ts,
                l0,
                l1,
                b"\x00" * 16,
            )

    def is_estop_latched(self) -> bool:
        with self._lock:
            if self._closed or self._shm is None or self._shm.buf is None:
                return True
            _m, _v, _cap, _active, estop_flag, _seq, _ts, _l0, _l1, _r = _SHM_HEADER_STRUCT.unpack_from(
                self._shm.buf, 0
            )
            return bool(estop_flag)

    def close(self, *, unlink: bool | None = None) -> None:
        should_unlink = self._creator if unlink is None else bool(unlink)
        with self._lock:
            if self._closed:
                return
            self._closed = True
            shm = self._shm
            self._shm = None
        if self._weak_ref is not None:
            with _ATEXIT_LOCK:
                _ACTIVE_CREATOR_SHM_CHANNELS.discard(self._weak_ref)
        if shm is not None:
            try:
                shm.close()
            finally:
                if should_unlink:
                    try:
                        shm.unlink()
                    except FileNotFoundError:
                        pass

    def __enter__(self) -> ShmDoubleBufferChannel:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class WorldAdapterIpcShmHal:
    """Zero-copy double-buffered POSIX SHM HAL implementing ``HalTransportHook``.

    Uses two independent ``ShmDoubleBufferChannel`` segments:
    - ``sensor_channel``: adapter/sim writes ``SensorBundle`` -> kernel reads.
    - ``command_channel``: kernel writes ``ControlCommand`` & ``estop_flag`` -> adapter/sim reads.
    """

    def __init__(
        self,
        *,
        sensor_shm_name: str | None = None,
        command_shm_name: str | None = None,
        slot_capacity: int = 65_536,
        create: bool = True,
        embodiment_id: str = "ipc_shm",
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._io_lock = threading.Lock()
        self._embodiment_id = str(embodiment_id)
        self._clock_ns = clock_ns
        self._closed = False
        self._sensor_ch = ShmDoubleBufferChannel(
            name=sensor_shm_name,
            slot_capacity=slot_capacity,
            create=create,
        )
        try:
            self._command_ch = ShmDoubleBufferChannel(
                name=command_shm_name,
                slot_capacity=slot_capacity,
                create=create,
            )
        except Exception:
            self._sensor_ch.close(unlink=create)
            raise

    @classmethod
    def attach(
        cls,
        sensor_shm_name: str,
        command_shm_name: str,
        *,
        embodiment_id: str = "ipc_shm",
    ) -> WorldAdapterIpcShmHal:
        """Attach a peer/adapter process or handle to existing POSIX SHM segments."""
        return cls(
            sensor_shm_name=sensor_shm_name,
            command_shm_name=command_shm_name,
            create=False,
            embodiment_id=embodiment_id,
        )

    @property
    def sensor_shm_name(self) -> str:
        return self._sensor_ch.name

    @property
    def command_shm_name(self) -> str:
        return self._command_ch.name

    # ---- Kernel-side HalTransportHook interface ----

    def read_sensor_bundle(self) -> SensorBundle:
        with self._io_lock:
            if self._closed:
                raise HalTransportError("WorldAdapterIpcShmHal is closed")
            seq, _ts, payload = self._sensor_ch.read_latest()
        if seq == 0 or not payload:
            return SensorBundle(timestamp_ns=self._clock_ns(), embodiment_id=self._embodiment_id)
        return unpack_sensor_bundle_binary(payload)

    def write_actuator_frame(self, command: ControlCommand) -> dict[str, Any]:
        payload = pack_control_command_binary(command)
        with self._io_lock:
            if self._closed:
                raise HalTransportError("WorldAdapterIpcShmHal is closed")
            seq = self._command_ch.write_bytes(payload, timestamp_ns=command.timestamp_ns)
        return {
            "ok": True,
            "transport": "ipc_shm",
            "seq": seq,
            "bytes": len(payload),
            "control_generation": command.control_generation,
        }

    def emergency_stop_hardware(self, reason: str) -> dict[str, Any]:
        with self._io_lock:
            if self._closed:
                raise HalTransportError("WorldAdapterIpcShmHal is closed")
            self._command_ch.set_estop(True)
        return {
            "ok": True,
            "transport": "ipc_shm",
            "estop": True,
            "reason": str(reason),
            "command_shm": self._command_ch.name,
        }

    def clear_estop(self) -> dict[str, Any]:
        """Clear the latched hardware e-stop flag in the POSIX SHM command header."""
        with self._io_lock:
            if self._closed:
                raise HalTransportError("WorldAdapterIpcShmHal is closed")
            self._command_ch.set_estop(False)
        return {
            "ok": True,
            "transport": "ipc_shm",
            "estop": False,
            "command_shm": self._command_ch.name,
        }

    # ---- Peer / WorldAdapter-side IPC helpers ----

    def adapter_publish_sensor(self, bundle: SensorBundle) -> int:
        """Write a Zero-GT ``SensorBundle`` from the WorldAdapter side into SHM."""
        payload = pack_sensor_bundle_binary(bundle)
        with self._io_lock:
            if self._closed:
                raise HalTransportError("WorldAdapterIpcShmHal is closed")
            return self._sensor_ch.write_bytes(payload, timestamp_ns=bundle.timestamp_ns)

    def adapter_read_command(self) -> ControlCommand | None:
        """Read the latest kernel ``ControlCommand`` from the WorldAdapter side."""
        with self._io_lock:
            if self._closed:
                raise HalTransportError("WorldAdapterIpcShmHal is closed")
            seq, _ts, payload = self._command_ch.read_latest()
        if seq == 0 or not payload:
            return None
        return unpack_control_command_binary(payload)

    def adapter_is_estop_latched(self) -> bool:
        return self._command_ch.is_estop_latched()

    def close(self) -> None:
        with self._io_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._sensor_ch.close()
        finally:
            self._command_ch.close()

    def __enter__(self) -> WorldAdapterIpcShmHal:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def benchmark_shm_roundtrip(
    *,
    iterations: int = 500,
    joint_count: int = 24,
) -> dict[str, float]:
    """Benchmark full POSIX SHM kernel->adapter command + adapter->kernel sensor round-trip."""
    if iterations < 10:
        raise ValueError("iterations must be >= 10")
    jnames = tuple(f"joint_{i}" for i in range(joint_count))
    modes = tuple(DriveMode.VELOCITY_WHEEL if i < 2 else DriveMode.POSITION_ACTUATOR for i in range(joint_count))
    q_cmd = [math.nan if i < 2 else 0.1 * i for i in range(joint_count)]
    qd_cmd = [1.0 if i < 2 else 0.0 for i in range(joint_count)]
    zeros = [0.0] * joint_count
    kp = [0.0 if i < 2 else 120.0 for i in range(joint_count)]
    kd = [12.0] * joint_count

    latencies_ms: list[float] = []
    with WorldAdapterIpcShmHal(embodiment_id="bench_shm") as kernel_hal:
        with WorldAdapterIpcShmHal.attach(
            kernel_hal.sensor_shm_name,
            kernel_hal.command_shm_name,
            embodiment_id="bench_shm",
        ) as adapter_hal:
            # Warmup 20 cycles.
            for step in range(iterations + 20):
                ts = time.monotonic_ns()
                cmd = ControlCommand(
                    timestamp_ns=ts,
                    control_generation=1,
                    actuator_frame=ActuatorFrame(
                        timestamp_ns=ts,
                        control_generation=1,
                        joint_names=jnames,
                        drive_modes=modes,
                        q_target_rad=q_cmd,
                        qd_target_rad_s=qd_cmd,
                        tau_ff_nm=zeros,
                        kp=kp,
                        kd=kd,
                        base_twist_cmd=(0.25, 0.0, 0.0),
                    ),
                    safety_filtered=True,
                    source_id="bench",
                )
                sensor = SensorBundle(
                    timestamp_ns=ts,
                    step_index=step,
                    embodiment_id="bench_shm",
                    joint_names=jnames,
                    joint_positions_rad=[0.0] * joint_count,
                    joint_velocities_rad_s=qd_cmd,
                    joint_efforts_nm=zeros,
                    base_odom={"x": 0.0, "y": 0.0, "z": 0.0, "yaw": 0.0},
                )
                t0 = time.perf_counter_ns()
                kernel_hal.write_actuator_frame(cmd)
                rec_cmd = adapter_hal.adapter_read_command()
                assert rec_cmd is not None
                adapter_hal.adapter_publish_sensor(sensor)
                rec_sns = kernel_hal.read_sensor_bundle()
                t1 = time.perf_counter_ns()
                assert rec_sns.step_index == step
                if step >= 20:
                    latencies_ms.append((t1 - t0) / 1e6)

    latencies_ms.sort()
    n = len(latencies_ms)
    return {
        "iterations": float(n),
        "p50_ms": latencies_ms[int(0.50 * (n - 1))],
        "p95_ms": latencies_ms[int(0.95 * (n - 1))],
        "p99_ms": latencies_ms[int(0.99 * (n - 1))],
        "max_ms": latencies_ms[-1],
    }


# ---------------------------------------------------------------------------
# HAL Transport 4: Zero-ROS Zenoh-Style Pub/Sub Bus (In-Process & SHM-Backed)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BusEnvelope:
    """Typed pub/sub envelope supporting binary, Arrow IPC, and JSON-dict payloads."""

    topic: str
    encoding: Literal["application/octet-stream", "application/vnd.apache.arrow.stream", "application/json"]
    payload: bytes
    timestamp_ns: int
    seq: int
    shm_channel: str = ""


def _topic_matches_expr(topic: str, expr: str) -> bool:
    """Match a ``/``-delimited topic against Zenoh-style wildcards (``*`` single, ``**`` multi)."""
    t_parts = [p for p in topic.strip("/").split("/") if p]
    e_parts = [p for p in expr.strip("/").split("/") if p]

    def _rec(ti: int, ei: int) -> bool:
        if ei == len(e_parts):
            return ti == len(t_parts)
        if e_parts[ei] == "**":
            return _rec(ti, ei + 1) or (ti < len(t_parts) and _rec(ti + 1, ei))
        if ti == len(t_parts):
            return False
        if e_parts[ei] in ("*", t_parts[ti]):
            return _rec(ti + 1, ei + 1)
        return False

    return _rec(0, 0)


class InProcessZenohBus:
    """Zero-ROS Zenoh-compatible in-process pub/sub bus enforcing zero ``/gt/*`` leakage."""

    def __init__(self, *, clock_ns: Callable[[], int] = time.monotonic_ns) -> None:
        self._lock = threading.Lock()
        self._clock_ns = clock_ns
        self._seq = 0
        self._subs: dict[str, tuple[str, Callable[[BusEnvelope], None]]] = {}
        self._closed = False

    def subscribe(self, key_expr: str, callback: Callable[[BusEnvelope], None]) -> str:
        assert_no_gt_leakage([key_expr])
        sub_id = f"sub-{uuid.uuid4().hex[:10]}"
        with self._lock:
            if self._closed:
                raise HalTransportError("InProcessZenohBus is closed")
            self._subs[sub_id] = (key_expr, callback)
        return sub_id

    def unsubscribe(self, sub_id: str) -> bool:
        with self._lock:
            return self._subs.pop(sub_id, None) is not None

    def publish(
        self,
        topic: str,
        payload: bytes | bytearray | memoryview | Mapping[str, Any],
        *,
        encoding: Literal[
            "application/octet-stream",
            "application/vnd.apache.arrow.stream",
            "application/json",
        ] = "application/octet-stream",
        timestamp_ns: int | None = None,
        shm_channel: str = "",
    ) -> BusEnvelope:
        assert_no_gt_leakage([topic])
        if isinstance(payload, Mapping):
            raw = _wire_dumps(payload)
            enc: Literal[
                "application/octet-stream",
                "application/vnd.apache.arrow.stream",
                "application/json",
            ] = "application/json"
        else:
            raw = bytes(payload)
            enc = encoding

        ts = self._clock_ns() if timestamp_ns is None else int(timestamp_ns)
        with self._lock:
            if self._closed:
                raise HalTransportError("InProcessZenohBus is closed")
            self._seq += 1
            env = BusEnvelope(
                topic=topic,
                encoding=enc,
                payload=raw,
                timestamp_ns=ts,
                seq=self._seq,
                shm_channel=shm_channel,
            )
            matched = [cb for expr, cb in self._subs.values() if _topic_matches_expr(topic, expr)]
        # Dispatch strictly outside lock to prevent callback re-entrancy deadlock.
        for cb in matched:
            cb(env)
        return env

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._subs.clear()


class ZenohShmBus(InProcessZenohBus):
    """POSIX SHM-accelerated Zenoh-style bus for large binary/Arrow frames with zero external daemon."""

    def __init__(
        self,
        *,
        slot_capacity: int = 131_072,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        super().__init__(clock_ns=clock_ns)
        self._slot_capacity = int(slot_capacity)
        self._shm_channels: dict[str, ShmDoubleBufferChannel] = {}

    def publish_shm(
        self,
        topic: str,
        payload: bytes | bytearray | memoryview,
        *,
        encoding: Literal[
            "application/octet-stream",
            "application/vnd.apache.arrow.stream",
            "application/json",
        ] = "application/octet-stream",
        timestamp_ns: int | None = None,
    ) -> BusEnvelope:
        """Write payload into a topic-owned POSIX SHM double buffer and emit a zero-copy envelope."""
        assert_no_gt_leakage([topic])
        with self._lock:
            if self._closed:
                raise HalTransportError("ZenohShmBus is closed")
            ch = self._shm_channels.get(topic)
            if ch is None:
                ch = ShmDoubleBufferChannel(slot_capacity=max(self._slot_capacity, len(payload)), create=True)
                self._shm_channels[topic] = ch
        ts = self._clock_ns() if timestamp_ns is None else int(timestamp_ns)
        ch.write_bytes(payload, timestamp_ns=ts)
        return self.publish(topic, payload, encoding=encoding, timestamp_ns=ts, shm_channel=ch.name)

    def read_shm_latest(self, topic: str) -> tuple[int, int, bytes]:
        assert_no_gt_leakage([topic])
        with self._lock:
            ch = self._shm_channels.get(topic)
        if ch is None:
            return 0, 0, b""
        return ch.read_latest()

    def close(self) -> None:
        with self._lock:
            channels = list(self._shm_channels.values())
            self._shm_channels.clear()
        super().close()
        for ch in channels:
            ch.close()

    def __enter__(self) -> ZenohShmBus:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# HAL Component 5: Lazy Vendor Hardware SDK Registry (Zero Hardware Imports)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VendorSdkSpec:
    """Declarative hardware vendor SDK binding probed lazily via ``importlib.util.find_spec``."""

    sdk_id: str
    python_module: str
    category: Literal["rgbd_camera", "manipulator_arm", "humanoid_sdk", "lidar_3d", "mobile_base"]
    embodiment_tags: tuple[str, ...]
    description: str


@dataclass(frozen=True, slots=True)
class VendorSdkProbeStatus:
    """Read-only availability probe output for one hardware vendor SDK."""

    sdk_id: str
    python_module: str
    category: str
    available: bool
    has_custom_factory: bool
    embodiment_tags: tuple[str, ...]


DEFAULT_VENDOR_SDKS: tuple[VendorSdkSpec, ...] = (
    VendorSdkSpec(
        sdk_id="orbbec",
        python_module="pyorbbecsdk",
        category="rgbd_camera",
        embodiment_tags=("pal-tiago-pro", "rainbow-rby1", "galaxea-r1-pro"),
        description="Orbbec Gemini 335/336 hardware RGB-D depth camera SDK",
    ),
    VendorSdkSpec(
        sdk_id="realsense",
        python_module="pyrealsense2",
        category="rgbd_camera",
        embodiment_tags=("pal-tiago-pro", "rainbow-rby1", "humanoid-unitree-g1-wbc"),
        description="Intel RealSense D435i/D455 hardware RGB-D camera SDK",
    ),
    VendorSdkSpec(
        sdk_id="franka",
        python_module="pylibfranka",
        category="manipulator_arm",
        embodiment_tags=("franka-fr3", "franka-panda"),
        description="Franka FCI 1 kHz real-time torque/impedance arm SDK",
    ),
    VendorSdkSpec(
        sdk_id="unitree_sdk2",
        python_module="unitree_sdk2py",
        category="humanoid_sdk",
        embodiment_tags=("humanoid-unitree-g1-wbc", "humanoid-unitree-g1-dex3"),
        description="Unitree SDK2 low-level DDS/UDP actuator interface",
    ),
    VendorSdkSpec(
        sdk_id="agilex_piper",
        python_module="piper_sdk",
        category="manipulator_arm",
        embodiment_tags=("agilex-piper",),
        description="AgileX Piper CAN-bus 6-DoF manipulator SDK",
    ),
)


class VendorSdkRegistry:
    """Lazy hardware SDK registry with zero hardware module imports at load or init time."""

    def __init__(self, specs: tuple[VendorSdkSpec, ...] = DEFAULT_VENDOR_SDKS) -> None:
        self._specs: dict[str, VendorSdkSpec] = {s.sdk_id: s for s in specs}
        self._factories: dict[str, Callable[..., Any]] = {}

    def register_spec(self, spec: VendorSdkSpec) -> None:
        self._specs[spec.sdk_id] = spec

    def register_factory(self, sdk_id: str, factory: Callable[..., Any]) -> None:
        if sdk_id not in self._specs:
            raise KeyError(f"Unknown vendor sdk_id {sdk_id!r}; call register_spec() first")
        self._factories[sdk_id] = factory

    def list_sdk_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._specs.keys()))

    def probe(self, sdk_id: str) -> VendorSdkProbeStatus:
        """Check whether a vendor SDK Python package is discoverable without importing it."""
        if sdk_id not in self._specs:
            raise KeyError(f"Unknown vendor sdk_id: {sdk_id!r}")
        spec = self._specs[sdk_id]
        available = importlib.util.find_spec(spec.python_module) is not None
        return VendorSdkProbeStatus(
            sdk_id=spec.sdk_id,
            python_module=spec.python_module,
            category=spec.category,
            available=available,
            has_custom_factory=sdk_id in self._factories,
            embodiment_tags=spec.embodiment_tags,
        )

    def probe_all(self) -> dict[str, VendorSdkProbeStatus]:
        return {sid: self.probe(sid) for sid in sorted(self._specs.keys())}

    def create_adapter(self, sdk_id: str, **kwargs: Any) -> Any:
        """Instantiate a registered vendor SDK adapter factory or fail closed if hardware SDK is absent."""
        if sdk_id not in self._specs:
            raise KeyError(f"Unknown vendor sdk_id: {sdk_id!r}")
        if sdk_id in self._factories:
            return self._factories[sdk_id](**kwargs)
        status = self.probe(sdk_id)
        if not status.available:
            raise HalTransportError(
                f"Vendor hardware SDK {status.sdk_id!r} ({status.python_module!r}) is not installed "
                "and no adapter factory is registered."
            )
        raise HalTransportError(
            f"Vendor hardware SDK {status.sdk_id!r} is present, but no adapter factory was registered."
        )
