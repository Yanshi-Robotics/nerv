"""ROS 2 transport abstraction: pure-NumPy rclpy transport + in-memory test transport."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import math
import os
import threading
import time
from typing import Any, Callable, Sequence

import numpy as np

from .kinematics import quat_xyzw_to_yaw


@dataclass(frozen=True)
class CameraFrame:
    sensor_name: str
    rgb: np.ndarray  # H x W x 3 uint8 RGB
    stamp_s: float
    wall_mono: float
    frame_id: str = ""


@dataclass(frozen=True)
class DepthFrame:
    sensor_name: str
    depth_m: np.ndarray  # H x W float32 meters
    stamp_s: float
    wall_mono: float
    frame_id: str = ""


@dataclass(frozen=True)
class CameraInfoSample:
    sensor_name: str
    width: int
    height: int
    fx: float
    fy: float
    cx: float
    cy: float
    k: tuple[float, ...]
    d: tuple[float, ...]
    distortion_model: str = "plumb_bob"
    stamp_s: float = 0.0
    wall_mono: float = 0.0
    frame_id: str = ""


@dataclass(frozen=True)
class ScanSample:
    ranges: np.ndarray
    angle_min: float
    angle_max: float
    angle_increment: float
    range_min: float
    range_max: float
    stamp_s: float
    wall_mono: float
    frame_id: str = "laser_frame"


@dataclass(frozen=True)
class OdomSample:
    x: float
    y: float
    yaw: float
    vx: float
    vy: float
    wz: float
    stamp_s: float
    wall_mono: float
    z: float = 0.0
    vz: float = 0.0


@dataclass(frozen=True)
class RangeSample:
    range_m: float
    min_range_m: float
    max_range_m: float
    stamp_s: float
    wall_mono: float
    frame_id: str = "tof_down_link"


@dataclass(frozen=True)
class ImuSample:
    qx: float
    qy: float
    qz: float
    qw: float
    wx: float
    wy: float
    wz: float
    ax: float
    ay: float
    az: float
    stamp_s: float
    wall_mono: float


@dataclass(frozen=True)
class JointSample:
    names: tuple[str, ...]
    positions: tuple[float, ...]
    velocities: tuple[float, ...]
    stamp_s: float
    wall_mono: float


def decode_image_rgb8(msg: Any) -> np.ndarray:
    """Decode a ROS 2 sensor_msgs/Image into an HxWx3 uint8 RGB array without cv_bridge or cv2."""
    height = int(msg.height)
    width = int(msg.width)
    step = int(msg.step)
    encoding = str(msg.encoding).lower()
    raw = np.frombuffer(msg.data, dtype=np.uint8)
    if height <= 0 or width <= 0:
        raise ValueError(f"Invalid image dimensions {width}x{height}")

    if encoding in ("rgb8", "bgr8"):
        channels = 3
        row_bytes = width * channels
        if step < row_bytes or raw.size < height * step:
            raise ValueError(f"Image buffer too small for {width}x{height} {encoding}")
        img = raw[: height * step].reshape(height, step)[:, :row_bytes].reshape(height, width, 3)
        return img[:, :, ::-1].copy() if encoding == "bgr8" else img.copy()

    if encoding in ("rgba8", "bgra8"):
        channels = 4
        row_bytes = width * channels
        if step < row_bytes or raw.size < height * step:
            raise ValueError(f"Image buffer too small for {width}x{height} {encoding}")
        img = raw[: height * step].reshape(height, step)[:, :row_bytes].reshape(height, width, 4)
        return img[:, :, 2::-1].copy() if encoding == "bgra8" else img[:, :, :3].copy()

    if encoding == "mono8":
        if step < width or raw.size < height * step:
            raise ValueError(f"Image buffer too small for {width}x{height} mono8")
        gray = raw[: height * step].reshape(height, step)[:, :width]
        return np.repeat(gray[:, :, None], 3, axis=2).copy()

    raise ValueError(f"Unsupported ROS image encoding: {msg.encoding!r}")


def decode_depth_image(msg: Any) -> np.ndarray:
    """Decode a ROS 2 depth sensor_msgs/Image (32FC1 meters or 16UC1 mm) into HxW float32 meters."""
    height = int(msg.height)
    width = int(msg.width)
    step = int(msg.step)
    encoding = str(msg.encoding).strip().upper()
    is_big = bool(getattr(msg, "is_bigendian", 0))
    raw = np.frombuffer(msg.data, dtype=np.uint8)
    if height <= 0 or width <= 0:
        raise ValueError(f"Invalid depth image dimensions {width}x{height}")

    if encoding == "32FC1":
        row_bytes = width * 4
        if step < row_bytes or raw.size < height * step:
            raise ValueError(f"Depth buffer too small for {width}x{height} 32FC1")
        rows = np.ascontiguousarray(raw[: height * step].reshape(height, step)[:, :row_bytes])
        dt = np.dtype(">f4" if is_big else "<f4")
        depth_m = rows.view(dt).reshape(height, width).astype(np.float32, copy=True)
        bad = ~np.isfinite(depth_m) | (depth_m <= 0.0)
        if bad.any():
            depth_m[bad] = np.nan
        return depth_m

    if encoding == "16UC1":
        row_bytes = width * 2
        if step < row_bytes or raw.size < height * step:
            raise ValueError(f"Depth buffer too small for {width}x{height} 16UC1")
        rows = np.ascontiguousarray(raw[: height * step].reshape(height, step)[:, :row_bytes])
        dt = np.dtype(">u2" if is_big else "<u2")
        depth_mm = rows.view(dt).reshape(height, width).astype(np.float32, copy=False)
        depth_m = (depth_mm * np.float32(0.001)).astype(np.float32, copy=True)
        bad = ~np.isfinite(depth_m) | (depth_m <= 0.0)
        if bad.any():
            depth_m[bad] = np.nan
        return depth_m

    raise ValueError(f"Unsupported ROS depth encoding: {msg.encoding!r}")


def _derive_camera_sibling_topic(image_topic: str, suffix: str) -> str:
    cleaned = image_topic.strip()
    if not cleaned:
        return ""
    if cleaned.endswith("/image_raw"):
        return cleaned[: -len("/image_raw")] + suffix
    if "/" in cleaned:
        return cleaned.rsplit("/", 1)[0] + suffix
    return ""


def _stamp_to_sec(stamp: Any) -> float:
    return float(stamp.sec) + float(stamp.nanosec) * 1e-9


def _join_topic(prefix: str, topic: str) -> str:
    clean_prefix = (prefix or "").strip().rstrip("/")
    if not clean_prefix:
        return topic
    if not clean_prefix.startswith("/"):
        clean_prefix = "/" + clean_prefix
    if topic.startswith("/"):
        return clean_prefix + topic
    return clean_prefix + "/" + topic


class Ros2Transport(ABC):
    """Transport boundary separating Ros2Runtime logic from live rclpy wiring."""

    @abstractmethod
    def start(self, on_odom: Callable[[OdomSample], None] | None = None) -> dict[str, Any]: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def publish_cmd_vel(self, vx: float, vy: float, wz: float, vz: float = 0.0) -> None: ...

    @abstractmethod
    def latest_camera(self, sensor_name: str) -> CameraFrame | None: ...

    def latest_depth(self, sensor_name: str) -> DepthFrame | None:
        return None

    def latest_camera_info(self, sensor_name: str) -> CameraInfoSample | None:
        return None

    def publish_arm_targets(
        self, joint_names: Sequence[str], positions_rad: Sequence[float]
    ) -> None:
        raise NotImplementedError("publish_arm_targets is not implemented by this transport")

    @abstractmethod
    def latest_scan(self) -> ScanSample | None: ...

    def latest_range_down(self) -> RangeSample | None:
        return None

    @abstractmethod
    def latest_odom(self) -> OdomSample | None: ...

    @abstractmethod
    def latest_imu(self) -> ImuSample | None: ...

    @abstractmethod
    def latest_joints(self) -> JointSample | None: ...

    @abstractmethod
    def has_nav2_server(self) -> bool: ...

    @abstractmethod
    def send_nav2_goal(
        self, x_m: float, y_m: float, yaw_rad: float, stop_event: threading.Event, timeout_s: float
    ) -> dict[str, Any]: ...


class RclpyTransport(Ros2Transport):
    """Live ROS 2 Jazzy transport using an isolated rclpy.Context per runtime."""

    def __init__(self, settings: dict[str, Any], *, node_name: str = "nerv_ros2_runtime") -> None:
        self.settings = dict(settings)
        self.node_name = node_name
        prefix = str(self.settings.get("topic_prefix", ""))
        self.cmd_vel_topic = _join_topic(prefix, str(self.settings.get("cmd_vel_topic", "/base_controller/cmd_vel")))
        self.cmd_vel_type = str(self.settings.get("cmd_vel_type", "twist_stamped")).lower()
        self.cmd_vel_frame_id = str(self.settings.get("cmd_vel_frame_id", "base_link"))
        self.odom_topic = _join_topic(prefix, str(self.settings.get("odom_topic", "/base_controller/odom")))
        raw_scan = str(self.settings.get("scan_topic", "/scan")).strip()
        self.scan_topic = _join_topic(prefix, raw_scan) if raw_scan else ""
        raw_range = str(self.settings.get("range_down_topic", "")).strip()
        self.range_down_topic = _join_topic(prefix, raw_range) if raw_range else ""
        self.imu_topic = _join_topic(prefix, str(self.settings.get("imu_topic", "/imu/data")))
        self.joint_states_topic = _join_topic(prefix, str(self.settings.get("joint_states_topic", "/joint_states")))
        raw_arm_cmd = str(self.settings.get("arm_command_topic", "/arm_controller/joint_commands")).strip()
        self.arm_command_topic = _join_topic(prefix, raw_arm_cmd) if raw_arm_cmd else ""
        self.nav2_action_name = _join_topic(prefix, str(self.settings.get("nav2_action_name", "/navigate_to_pose")))
        self.use_sim_time = bool(self.settings.get("use_sim_time", False))

        raw_cameras = self.settings.get("cameras") or {}
        self.camera_topics: dict[str, str] = {}
        self.depth_topics: dict[str, str] = {}
        self.camera_info_topics: dict[str, str] = {}
        for sensor_name, cfg in raw_cameras.items():
            sname = str(sensor_name)
            if isinstance(cfg, dict) and cfg.get("image_topic"):
                raw_img = str(cfg["image_topic"])
                self.camera_topics[sname] = _join_topic(prefix, raw_img)
                raw_depth = str(cfg.get("depth_topic") or "").strip() or _derive_camera_sibling_topic(
                    raw_img, "/depth/image_raw"
                )
                if raw_depth:
                    self.depth_topics[sname] = _join_topic(prefix, raw_depth)
                raw_info = str(cfg.get("info_topic") or "").strip() or _derive_camera_sibling_topic(
                    raw_img, "/camera_info"
                )
                if raw_info:
                    self.camera_info_topics[sname] = _join_topic(prefix, raw_info)
            elif isinstance(cfg, str) and cfg:
                self.camera_topics[sname] = _join_topic(prefix, cfg)
                raw_depth = _derive_camera_sibling_topic(cfg, "/depth/image_raw")
                if raw_depth:
                    self.depth_topics[sname] = _join_topic(prefix, raw_depth)
                raw_info = _derive_camera_sibling_topic(cfg, "/camera_info")
                if raw_info:
                    self.camera_info_topics[sname] = _join_topic(prefix, raw_info)

        self._lock = threading.RLock()
        self._data_lock = threading.RLock()
        self._ctx: Any = None
        self._node: Any = None
        self._executor: Any = None
        self._spin_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._cmd_pub: Any = None
        self._arm_pub: Any = None
        self._nav2_client: Any = None
        self._nav2_goal_cls: Any = None
        self._on_odom: Callable[[OdomSample], None] | None = None

        self._cameras: dict[str, CameraFrame] = {}
        self._depths: dict[str, DepthFrame] = {}
        self._camera_infos: dict[str, CameraInfoSample] = {}
        self._scan: ScanSample | None = None
        self._range_down: RangeSample | None = None
        self._odom: OdomSample | None = None
        self._imu: ImuSample | None = None
        self._joints: JointSample | None = None

    def start(self, on_odom: Callable[[OdomSample], None] | None = None) -> dict[str, Any]:
        with self._lock:
            if self._node is not None:
                self._on_odom = on_odom
                return self._describe_connection()

            import rclpy
            from geometry_msgs.msg import Twist, TwistStamped
            from nav_msgs.msg import Odometry
            from rclpy.context import Context
            from rclpy.executors import SingleThreadedExecutor
            from rclpy.parameter import Parameter
            from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
            from sensor_msgs.msg import CameraInfo, Image, Imu, JointState, LaserScan, Range

            self._on_odom = on_odom
            self._stop_event.clear()
            ctx = Context()
            raw_domain = self.settings.get("ros_domain_id")
            domain_id = None
            if isinstance(raw_domain, int) and not isinstance(raw_domain, bool) and 0 <= raw_domain <= 232:
                domain_id = raw_domain
            elif isinstance(raw_domain, str) and raw_domain.strip().isdigit():
                parsed_domain = int(raw_domain.strip())
                if 0 <= parsed_domain <= 232:
                    domain_id = parsed_domain
            if domain_id is not None:
                try:
                    rclpy.init(args=None, context=ctx, domain_id=domain_id)
                except TypeError:
                    rclpy.init(args=None, context=ctx)
            else:
                rclpy.init(args=None, context=ctx)
            try:
                node = rclpy.create_node(
                    self.node_name,
                    context=ctx,
                    parameter_overrides=[Parameter("use_sim_time", value=self.use_sim_time)],
                )
                sensor_qos = QoSProfile(
                    history=HistoryPolicy.KEEP_LAST,
                    depth=5,
                    reliability=ReliabilityPolicy.BEST_EFFORT,
                    durability=DurabilityPolicy.VOLATILE,
                )
                cmd_qos = QoSProfile(
                    history=HistoryPolicy.KEEP_LAST,
                    depth=10,
                    reliability=ReliabilityPolicy.RELIABLE,
                    durability=DurabilityPolicy.VOLATILE,
                )

                msg_cls = TwistStamped if self.cmd_vel_type == "twist_stamped" else Twist
                self._cmd_pub = node.create_publisher(msg_cls, self.cmd_vel_topic, cmd_qos)
                self._arm_pub = (
                    node.create_publisher(JointState, self.arm_command_topic, cmd_qos)
                    if self.arm_command_topic
                    else None
                )

                node.create_subscription(Odometry, self.odom_topic, self._handle_odom, sensor_qos)
                if self.scan_topic:
                    node.create_subscription(LaserScan, self.scan_topic, self._handle_scan, sensor_qos)
                if self.range_down_topic:
                    node.create_subscription(Range, self.range_down_topic, self._handle_range_down, sensor_qos)
                if self.imu_topic:
                    node.create_subscription(Imu, self.imu_topic, self._handle_imu, sensor_qos)
                if self.joint_states_topic:
                    node.create_subscription(JointState, self.joint_states_topic, self._handle_joints, sensor_qos)
                for sensor_name, topic in self.camera_topics.items():
                    node.create_subscription(
                        Image,
                        topic,
                        lambda msg, name=sensor_name: self._handle_image(name, msg),
                        sensor_qos,
                    )
                for sensor_name, topic in self.depth_topics.items():
                    node.create_subscription(
                        Image,
                        topic,
                        lambda msg, name=sensor_name: self._handle_depth(name, msg),
                        sensor_qos,
                    )
                for sensor_name, topic in self.camera_info_topics.items():
                    node.create_subscription(
                        CameraInfo,
                        topic,
                        lambda msg, name=sensor_name: self._handle_camera_info(name, msg),
                        sensor_qos,
                    )

                if self.settings.get("enable_nav2_skill", True):
                    try:
                        from nav2_msgs.action import NavigateToPose
                        from rclpy.action import ActionClient

                        self._nav2_goal_cls = NavigateToPose
                        self._nav2_client = ActionClient(node, NavigateToPose, self.nav2_action_name)
                    except ImportError:
                        self._nav2_client = None
                        self._nav2_goal_cls = None

                executor = SingleThreadedExecutor(context=ctx)
                executor.add_node(node)

                self._ctx = ctx
                self._node = node
                self._executor = executor

                def _spin() -> None:
                    while not self._stop_event.is_set() and ctx.ok():
                        try:
                            executor.spin_once(timeout_sec=0.02)
                        except Exception:
                            if self._stop_event.is_set():
                                break
                            time.sleep(0.02)

                self._spin_thread = threading.Thread(
                    target=_spin, name=f"rclpy-{self.node_name}", daemon=True
                )
                self._spin_thread.start()
            except BaseException:
                try:
                    rclpy.shutdown(context=ctx)
                except Exception:
                    pass
                self._ctx = None
                self._node = None
                self._executor = None
                raise
            return self._describe_connection()

    def _describe_connection(self) -> dict[str, Any]:
        return {
            "transport": "rclpy",
            "ros_distro": os.environ.get("ROS_DISTRO", ""),
            "ros_domain_id": os.environ.get("ROS_DOMAIN_ID", "0"),
            "use_sim_time": self.use_sim_time,
            "cmd_vel_topic": self.cmd_vel_topic,
            "cmd_vel_type": self.cmd_vel_type,
            "odom_topic": self.odom_topic,
            "scan_topic": self.scan_topic,
            "range_down_topic": self.range_down_topic,
            "imu_topic": self.imu_topic,
            "joint_states_topic": self.joint_states_topic,
            "arm_command_topic": self.arm_command_topic,
            "camera_topics": dict(self.camera_topics),
            "depth_topics": dict(self.depth_topics),
            "camera_info_topics": dict(self.camera_info_topics),
        }

    def close(self) -> None:
        with self._lock:
            self._stop_event.set()
            thread = self._spin_thread
            executor = self._executor
            node = self._node
            ctx = self._ctx
            self._spin_thread = None
            self._executor = None
            self._node = None
            self._ctx = None
            self._cmd_pub = None
            self._arm_pub = None
            self._nav2_client = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        if executor is not None:
            try:
                executor.shutdown()
            except Exception:
                pass
        if node is not None:
            try:
                node.destroy_node()
            except Exception:
                pass
        if ctx is not None:
            try:
                import rclpy

                if ctx.ok():
                    rclpy.shutdown(context=ctx)
            except Exception:
                pass

    def is_connected(self) -> bool:
        with self._lock:
            return self._node is not None and self._ctx is not None and self._ctx.ok()

    def publish_cmd_vel(self, vx: float, vy: float, wz: float, vz: float = 0.0) -> None:
        with self._lock:
            if self._cmd_pub is None or self._node is None:
                raise RuntimeError("ROS 2 transport is not started")
            if self.cmd_vel_type == "twist_stamped":
                from geometry_msgs.msg import TwistStamped

                msg = TwistStamped()
                msg.header.stamp = self._node.get_clock().now().to_msg()
                msg.header.frame_id = self.cmd_vel_frame_id
                msg.twist.linear.x = float(vx)
                msg.twist.linear.y = float(vy)
                msg.twist.linear.z = float(vz)
                msg.twist.angular.z = float(wz)
            else:
                from geometry_msgs.msg import Twist

                msg = Twist()
                msg.linear.x = float(vx)
                msg.linear.y = float(vy)
                msg.linear.z = float(vz)
                msg.angular.z = float(wz)
            self._cmd_pub.publish(msg)

    def publish_arm_targets(
        self, joint_names: Sequence[str], positions_rad: Sequence[float]
    ) -> None:
        if len(joint_names) != len(positions_rad):
            raise ValueError("joint_names and positions_rad must have the same length")
        names = [str(n) for n in joint_names]
        pos = [float(p) for p in positions_rad]
        if not all(math.isfinite(p) for p in pos):
            raise ValueError("arm joint target positions must be finite")
        with self._lock:
            if self._arm_pub is None or self._node is None:
                raise RuntimeError("ROS 2 arm command publisher is not started")
            from sensor_msgs.msg import JointState

            msg = JointState()
            msg.header.stamp = self._node.get_clock().now().to_msg()
            msg.name = names
            msg.position = pos
            self._arm_pub.publish(msg)

    def _handle_image(self, sensor_name: str, msg: Any) -> None:
        try:
            rgb = decode_image_rgb8(msg)
        except Exception:
            return
        frame = CameraFrame(
            sensor_name=sensor_name,
            rgb=rgb,
            stamp_s=_stamp_to_sec(msg.header.stamp),
            wall_mono=time.monotonic(),
            frame_id=str(msg.header.frame_id),
        )
        with self._data_lock:
            self._cameras[sensor_name] = frame

    def _handle_depth(self, sensor_name: str, msg: Any) -> None:
        try:
            depth_m = decode_depth_image(msg)
        except Exception:
            return
        frame = DepthFrame(
            sensor_name=sensor_name,
            depth_m=depth_m,
            stamp_s=_stamp_to_sec(msg.header.stamp),
            wall_mono=time.monotonic(),
            frame_id=str(msg.header.frame_id),
        )
        with self._data_lock:
            self._depths[sensor_name] = frame

    def _handle_camera_info(self, sensor_name: str, msg: Any) -> None:
        try:
            width = int(msg.width)
            height = int(msg.height)
            k = tuple(float(v) for v in msg.k)
            d = tuple(float(v) for v in msg.d)
            if width <= 0 or height <= 0 or len(k) < 9:
                return
            fx = float(k[0])
            cx = float(k[2])
            fy = float(k[4])
            cy = float(k[5])
            if not all(math.isfinite(v) for v in (fx, fy, cx, cy)) or fx <= 0.0 or fy <= 0.0:
                return
        except Exception:
            return
        sample = CameraInfoSample(
            sensor_name=sensor_name,
            width=width,
            height=height,
            fx=fx,
            fy=fy,
            cx=cx,
            cy=cy,
            k=k,
            d=d,
            distortion_model=str(getattr(msg, "distortion_model", "plumb_bob") or "plumb_bob"),
            stamp_s=_stamp_to_sec(msg.header.stamp),
            wall_mono=time.monotonic(),
            frame_id=str(msg.header.frame_id),
        )
        with self._data_lock:
            self._camera_infos[sensor_name] = sample

    def _handle_scan(self, msg: Any) -> None:
        sample = ScanSample(
            ranges=np.asarray(msg.ranges, dtype=np.float64),
            angle_min=float(msg.angle_min),
            angle_max=float(msg.angle_max),
            angle_increment=float(msg.angle_increment),
            range_min=float(msg.range_min),
            range_max=float(msg.range_max),
            stamp_s=_stamp_to_sec(msg.header.stamp),
            wall_mono=time.monotonic(),
            frame_id=str(msg.header.frame_id),
        )
        with self._data_lock:
            self._scan = sample

    def _handle_range_down(self, msg: Any) -> None:
        sample = RangeSample(
            range_m=float(msg.range),
            min_range_m=float(msg.min_range),
            max_range_m=float(msg.max_range),
            stamp_s=_stamp_to_sec(msg.header.stamp),
            wall_mono=time.monotonic(),
            frame_id=str(msg.header.frame_id),
        )
        with self._data_lock:
            self._range_down = sample

    def _handle_odom(self, msg: Any) -> None:
        pose = msg.pose.pose
        twist = msg.twist.twist
        yaw = quat_xyzw_to_yaw(
            pose.orientation.x, pose.orientation.y, pose.orientation.z, pose.orientation.w
        )
        sample = OdomSample(
            x=float(pose.position.x),
            y=float(pose.position.y),
            yaw=float(yaw),
            vx=float(twist.linear.x),
            vy=float(twist.linear.y),
            wz=float(twist.angular.z),
            stamp_s=_stamp_to_sec(msg.header.stamp),
            wall_mono=time.monotonic(),
            z=float(pose.position.z),
            vz=float(twist.linear.z),
        )
        with self._data_lock:
            self._odom = sample
            callback = self._on_odom
        if callback is not None:
            try:
                callback(sample)
            except Exception:
                pass

    def _handle_imu(self, msg: Any) -> None:
        sample = ImuSample(
            qx=float(msg.orientation.x),
            qy=float(msg.orientation.y),
            qz=float(msg.orientation.z),
            qw=float(msg.orientation.w),
            wx=float(msg.angular_velocity.x),
            wy=float(msg.angular_velocity.y),
            wz=float(msg.angular_velocity.z),
            ax=float(msg.linear_acceleration.x),
            ay=float(msg.linear_acceleration.y),
            az=float(msg.linear_acceleration.z),
            stamp_s=_stamp_to_sec(msg.header.stamp),
            wall_mono=time.monotonic(),
        )
        with self._data_lock:
            self._imu = sample

    def _handle_joints(self, msg: Any) -> None:
        sample = JointSample(
            names=tuple(str(n) for n in msg.name),
            positions=tuple(float(v) for v in msg.position),
            velocities=tuple(float(v) for v in msg.velocity),
            stamp_s=_stamp_to_sec(msg.header.stamp),
            wall_mono=time.monotonic(),
        )
        with self._data_lock:
            self._joints = sample

    def latest_camera(self, sensor_name: str) -> CameraFrame | None:
        with self._data_lock:
            return self._cameras.get(sensor_name)

    def latest_depth(self, sensor_name: str) -> DepthFrame | None:
        with self._data_lock:
            return self._depths.get(sensor_name)

    def latest_camera_info(self, sensor_name: str) -> CameraInfoSample | None:
        with self._data_lock:
            return self._camera_infos.get(sensor_name)

    def latest_scan(self) -> ScanSample | None:
        with self._data_lock:
            return self._scan

    def latest_range_down(self) -> RangeSample | None:
        with self._data_lock:
            return self._range_down

    def latest_odom(self) -> OdomSample | None:
        with self._data_lock:
            return self._odom

    def latest_imu(self) -> ImuSample | None:
        with self._data_lock:
            return self._imu

    def latest_joints(self) -> JointSample | None:
        with self._data_lock:
            return self._joints

    def has_nav2_server(self) -> bool:
        with self._lock:
            if self._nav2_client is None:
                return False
            try:
                return bool(self._nav2_client.server_is_ready())
            except Exception:
                return False

    def send_nav2_goal(
        self, x_m: float, y_m: float, yaw_rad: float, stop_event: threading.Event, timeout_s: float
    ) -> dict[str, Any]:
        with self._lock:
            client = self._nav2_client
            goal_cls = self._nav2_goal_cls
            node = self._node
        if client is None or goal_cls is None or node is None or not client.server_is_ready():
            raise RuntimeError("Nav2 action server is unavailable")
        goal = goal_cls.Goal()
        goal.pose.header.frame_id = "map"
        goal.pose.header.stamp = node.get_clock().now().to_msg()
        goal.pose.pose.position.x = float(x_m)
        goal.pose.pose.position.y = float(y_m)
        goal.pose.pose.orientation.z = math.sin(0.5 * float(yaw_rad))
        goal.pose.pose.orientation.w = math.cos(0.5 * float(yaw_rad))

        send_future = client.send_goal_async(goal)
        deadline = time.monotonic() + float(timeout_s)
        while not send_future.done():
            if stop_event.is_set() or time.monotonic() >= deadline:
                return {"reached": False, "reason": "stopped" if stop_event.is_set() else "timeout"}
            stop_event.wait(0.05)
        goal_handle = send_future.result()
        if not goal_handle or not goal_handle.accepted:
            return {"reached": False, "reason": "goal_rejected"}

        result_future = goal_handle.get_result_async()
        while not result_future.done():
            if stop_event.is_set() or time.monotonic() >= deadline:
                try:
                    goal_handle.cancel_goal_async()
                except Exception:
                    pass
                return {"reached": False, "reason": "stopped" if stop_event.is_set() else "timeout"}
            stop_event.wait(0.05)
        res = result_future.result()
        return {"reached": bool(res and getattr(res, "status", 0) == 4), "status_code": getattr(res, "status", None)}


class InMemoryRos2Transport(Ros2Transport):
    """Deterministic pure-Python transport for offline Ros2Runtime unit testing."""

    def __init__(self, *, nav2_available: bool = False) -> None:
        self._lock = threading.RLock()
        self._connected = False
        self._on_odom: Callable[[OdomSample], None] | None = None
        self._cameras: dict[str, CameraFrame] = {}
        self._depths: dict[str, DepthFrame] = {}
        self._camera_infos: dict[str, CameraInfoSample] = {}
        self._scan: ScanSample | None = None
        self._range_down: RangeSample | None = None
        self._odom: OdomSample | None = None
        self._imu: ImuSample | None = None
        self._joints: JointSample | None = None
        self.cmd_vel_history: list[tuple[float, float, float, float]] = []
        self.cmd_vel_3d_history: list[tuple[float, float, float, float, float]] = []
        self.arm_targets_history: list[tuple[float, tuple[str, ...], tuple[float, ...]]] = []
        self.nav2_available = bool(nav2_available)
        self.nav2_goals: list[tuple[float, float, float]] = []
        self.on_cmd_vel: Callable[..., None] | None = None
        self.on_arm_targets: Callable[[tuple[str, ...], tuple[float, ...]], None] | None = None

    def start(self, on_odom: Callable[[OdomSample], None] | None = None) -> dict[str, Any]:
        with self._lock:
            self._connected = True
            self._on_odom = on_odom
            existing_odom = self._odom
        if existing_odom is not None and on_odom is not None:
            on_odom(existing_odom)
        return {"transport": "in_memory", "connected": True}

    def close(self) -> None:
        with self._lock:
            self._connected = False

    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    def push_camera(
        self,
        sensor_name: str,
        rgb: np.ndarray,
        *,
        stamp_s: float = 0.0,
        wall_mono: float | None = None,
        frame_id: str = "front_camera_optical_frame",
    ) -> None:
        frame = CameraFrame(
            sensor_name=sensor_name,
            rgb=np.asarray(rgb, dtype=np.uint8).copy(),
            stamp_s=float(stamp_s),
            wall_mono=time.monotonic() if wall_mono is None else float(wall_mono),
            frame_id=frame_id,
        )
        with self._lock:
            self._cameras[sensor_name] = frame

    def push_depth(
        self,
        sensor_name: str,
        depth_m: np.ndarray,
        *,
        stamp_s: float = 0.0,
        wall_mono: float | None = None,
        frame_id: str = "front_camera_optical_frame",
    ) -> None:
        arr = np.asarray(depth_m, dtype=np.float32).copy()
        frame = DepthFrame(
            sensor_name=sensor_name,
            depth_m=arr,
            stamp_s=float(stamp_s),
            wall_mono=time.monotonic() if wall_mono is None else float(wall_mono),
            frame_id=frame_id,
        )
        with self._lock:
            self._depths[sensor_name] = frame

    def push_camera_info(
        self,
        sensor_name: str,
        width: int,
        height: int,
        *,
        fx: float,
        fy: float | None = None,
        cx: float | None = None,
        cy: float | None = None,
        k: Sequence[float] | None = None,
        d: Sequence[float] = (0.0, 0.0, 0.0, 0.0, 0.0),
        distortion_model: str = "plumb_bob",
        stamp_s: float = 0.0,
        wall_mono: float | None = None,
        frame_id: str = "front_camera_optical_frame",
    ) -> None:
        w = int(width)
        h = int(height)
        fx_v = float(fx)
        fy_v = float(fx_v if fy is None else fy)
        cx_v = (float(w) - 1.0) * 0.5 if cx is None else float(cx)
        cy_v = (float(h) - 1.0) * 0.5 if cy is None else float(cy)
        k_tuple = (
            tuple(float(v) for v in k)
            if k is not None
            else (fx_v, 0.0, cx_v, 0.0, fy_v, cy_v, 0.0, 0.0, 1.0)
        )
        sample = CameraInfoSample(
            sensor_name=sensor_name,
            width=w,
            height=h,
            fx=fx_v,
            fy=fy_v,
            cx=cx_v,
            cy=cy_v,
            k=k_tuple,
            d=tuple(float(v) for v in d),
            distortion_model=str(distortion_model),
            stamp_s=float(stamp_s),
            wall_mono=time.monotonic() if wall_mono is None else float(wall_mono),
            frame_id=frame_id,
        )
        with self._lock:
            self._camera_infos[sensor_name] = sample

    def push_scan(
        self,
        ranges: np.ndarray | list[float],
        *,
        angle_min: float = 0.0,
        angle_increment: float | None = None,
        range_min: float = 0.02,
        range_max: float = 12.0,
        stamp_s: float = 0.0,
        wall_mono: float | None = None,
    ) -> None:
        arr = np.asarray(ranges, dtype=np.float64).copy()
        inc = (2.0 * math.pi / arr.size) if (angle_increment is None and arr.size > 0) else float(angle_increment or 0.0)
        sample = ScanSample(
            ranges=arr,
            angle_min=float(angle_min),
            angle_max=float(angle_min) + max(0, arr.size - 1) * inc,
            angle_increment=inc,
            range_min=float(range_min),
            range_max=float(range_max),
            stamp_s=float(stamp_s),
            wall_mono=time.monotonic() if wall_mono is None else float(wall_mono),
        )
        with self._lock:
            self._scan = sample

    def push_range_down(
        self,
        range_m: float,
        *,
        min_range_m: float = 0.005,
        max_range_m: float = 2.5,
        stamp_s: float = 0.0,
        wall_mono: float | None = None,
        frame_id: str = "tof_down_link",
    ) -> None:
        sample = RangeSample(
            range_m=float(range_m),
            min_range_m=float(min_range_m),
            max_range_m=float(max_range_m),
            stamp_s=float(stamp_s),
            wall_mono=time.monotonic() if wall_mono is None else float(wall_mono),
            frame_id=frame_id,
        )
        with self._lock:
            self._range_down = sample

    def push_odom(
        self,
        x: float,
        y: float,
        yaw: float,
        vx: float,
        vy: float,
        wz: float,
        *,
        stamp_s: float,
        wall_mono: float | None = None,
        z: float = 0.0,
        vz: float = 0.0,
    ) -> None:
        sample = OdomSample(
            x=float(x),
            y=float(y),
            yaw=float(yaw),
            vx=float(vx),
            vy=float(vy),
            wz=float(wz),
            stamp_s=float(stamp_s),
            wall_mono=time.monotonic() if wall_mono is None else float(wall_mono),
            z=float(z),
            vz=float(vz),
        )
        with self._lock:
            self._odom = sample
            cb = self._on_odom
        if cb is not None:
            cb(sample)

    def push_imu(
        self,
        wx: float,
        wy: float,
        wz: float,
        ax: float = 0.0,
        ay: float = 0.0,
        az: float = 9.81,
        *,
        stamp_s: float = 0.0,
        wall_mono: float | None = None,
    ) -> None:
        sample = ImuSample(
            qx=0.0,
            qy=0.0,
            qz=0.0,
            qw=1.0,
            wx=float(wx),
            wy=float(wy),
            wz=float(wz),
            ax=float(ax),
            ay=float(ay),
            az=float(az),
            stamp_s=float(stamp_s),
            wall_mono=time.monotonic() if wall_mono is None else float(wall_mono),
        )
        with self._lock:
            self._imu = sample

    def push_joints(
        self,
        names: list[str] | tuple[str, ...],
        positions: list[float] | tuple[float, ...],
        velocities: list[float] | tuple[float, ...],
        *,
        stamp_s: float = 0.0,
        wall_mono: float | None = None,
    ) -> None:
        sample = JointSample(
            names=tuple(names),
            positions=tuple(float(v) for v in positions),
            velocities=tuple(float(v) for v in velocities),
            stamp_s=float(stamp_s),
            wall_mono=time.monotonic() if wall_mono is None else float(wall_mono),
        )
        with self._lock:
            self._joints = sample

    def publish_cmd_vel(self, vx: float, vy: float, wz: float, vz: float = 0.0) -> None:
        with self._lock:
            if not self._connected:
                raise RuntimeError("InMemoryRos2Transport is not started")
            now = time.monotonic()
            self.cmd_vel_history.append((now, float(vx), float(vy), float(wz)))
            self.cmd_vel_3d_history.append((now, float(vx), float(vy), float(vz), float(wz)))
            hook = self.on_cmd_vel
        if hook is not None:
            try:
                hook(float(vx), float(vy), float(wz), float(vz))
            except TypeError:
                hook(float(vx), float(vy), float(wz))

    def publish_arm_targets(
        self, joint_names: Sequence[str], positions_rad: Sequence[float]
    ) -> None:
        if len(joint_names) != len(positions_rad):
            raise ValueError("joint_names and positions_rad must have the same length")
        names = tuple(str(n) for n in joint_names)
        pos = tuple(float(p) for p in positions_rad)
        if not all(math.isfinite(p) for p in pos):
            raise ValueError("arm joint target positions must be finite")
        with self._lock:
            if not self._connected:
                raise RuntimeError("InMemoryRos2Transport is not started")
            now = time.monotonic()
            self.arm_targets_history.append((now, names, pos))
            hook = self.on_arm_targets
        if hook is not None:
            hook(names, pos)

    def latest_camera(self, sensor_name: str) -> CameraFrame | None:
        with self._lock:
            return self._cameras.get(sensor_name)

    def latest_depth(self, sensor_name: str) -> DepthFrame | None:
        with self._lock:
            return self._depths.get(sensor_name)

    def latest_camera_info(self, sensor_name: str) -> CameraInfoSample | None:
        with self._lock:
            return self._camera_infos.get(sensor_name)

    def latest_scan(self) -> ScanSample | None:
        with self._lock:
            return self._scan

    def latest_range_down(self) -> RangeSample | None:
        with self._lock:
            return self._range_down

    def latest_odom(self) -> OdomSample | None:
        with self._lock:
            return self._odom

    def latest_imu(self) -> ImuSample | None:
        with self._lock:
            return self._imu

    def latest_joints(self) -> JointSample | None:
        with self._lock:
            return self._joints

    def has_nav2_server(self) -> bool:
        return self.nav2_available

    def send_nav2_goal(
        self, x_m: float, y_m: float, yaw_rad: float, stop_event: threading.Event, timeout_s: float
    ) -> dict[str, Any]:
        with self._lock:
            self.nav2_goals.append((float(x_m), float(y_m), float(yaw_rad)))
        if stop_event.wait(min(0.05, float(timeout_s))):
            return {"reached": False, "reason": "stopped"}
        return {"reached": True, "reason": "goal_reached"}
