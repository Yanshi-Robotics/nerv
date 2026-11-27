# nerv-runtime-ros2

ROS 2 Jazzy runtime provider (`ros2`, NERV Protocol `3.1`) and unified MuJoCo-to-ROS 2
world bridge (`nerv-world-ros2`) for NERV. Enables a single ROS 2 Jazzy interface across
simulation (`mode=sim`, replacing Gazebo with MuJoCo) and real hardware (`mode=real`,
e.g. LeKiwi on Raspberry Pi 5).

## Components

- `nerv_runtime_ros2.provider.Ros2Provider` (`nerv.runtime_providers` entry point `ros2`):
  metadata-only Protocol `3.1` provider; defers importing `rclpy` and `mujoco` until runtime preparation.
- `nerv_runtime_ros2.runtime.Ros2Runtime`: NERV Protocol `3.1` runtime with `DispatchAuthority`,
  `ManagedExecutions`, monotonic external supervision receipts (`observe` -> `supervise`),
  lossless `rgb8` PNG camera observations, 12-sector LiDAR clearance summaries (zero world-frame truth),
  directional LiDAR obstacle braking, and measured quiet-window `stop_confirmed` on `hold()` / `cancel_current()`.
- `nerv_bridge_mujoco_ros2.world_bridge` (`nerv-world-ros2`, packaged in `sim-mujoco`): standalone or NERV SharedWorld-managed
  MuJoCo physics and sensor bridge with 3-wheel holonomic kinematics, 12-arg `mujoco.mj_multiRay`
  planar LiDAR (`lidar.py`), dynamic traffic lights and regulatory road signs (`traffic_light.py`),
  and wheel-encoder odometry (`kinematics.py`).
- `examples/lekiwi_city_bringup.py` + `examples/rviz/lekiwi_city.rviz`: TurtleBot-style one-click
  `sim` / `real` bringup launcher and pre-configured RViz2 profile (`Fixed Frame: odom`).
- `examples/city_autonomous_driver.py`: pure ROS 2 Camera + LiDAR closed-loop autonomous driving
  example (pure NumPy + Pillow; zero `cv2` / `cv_bridge`, zero ground-truth reads).

## Standard ROS 2 Jazzy Interface (Identical in `sim` and `real`)

| Direction | Topic / Service | Type | Notes |
| --- | --- | --- | --- |
| Pub | `/clock` | `rosgraph_msgs/Clock` | `sim` only (`use_sim_time=true`), monotonic across resets |
| Pub | `/scan` | `sensor_msgs/LaserScan` | 360 deg x 450 rays, `0.02-12.0 m`, `frame_id: laser_frame` |
| Pub | `/front_camera/image_raw`, `/front_camera/camera_info` | `sensor_msgs/Image`, `CameraInfo` | Lossless `640x480 rgb8`, `front_camera_optical_frame` |
| Pub | `/wrist_camera/image_raw`, `/wrist_camera/camera_info` | `sensor_msgs/Image`, `CameraInfo` | Present on `full` (`mobile-manipulator-lekiwi`) variant |
| Pub | `/base_controller/odom` (+ `/odom` compat) | `nav_msgs/Odometry` | Wheel-encoder odometry (`odom -> base_footprint`) |
| Pub | `/tf`, `/tf_static`, `/robot_description` | `tf2_msgs/TFMessage`, `std_msgs/String` | Full tree from `odom` via `robot_state_publisher` |
| Pub | `/joint_states`, `/imu/data` | `sensor_msgs/JointState`, `Imu` | Wheel/arm encoders and 6-axis chassis IMU (`imu_link`) |
| Sub | `/base_controller/cmd_vel` (+ `/cmd_vel` compat) | `geometry_msgs/TwistStamped` (`Twist`) | `0.5 s` deadman timeout stops wheels cleanly |
| Srv | `/city/reset`, `/city/set_junction_sign_right`, `/city/set_traffic_light_green`, `/city/set_traffic_light_auto` | `Trigger` / `SetBool` | `sim` scene controls (synced with ROS 2 parameters `traffic_light_mode`, `junction_sign`) |

## One-Click `sim` / `real` Bringup

```bash
# Simulation mode: launches nerv-world-ros2 + robot_state_publisher (use_sim_time=true) + RViz2
"$NERV_PYTHON" packages/nerv-runtime-ros2/examples/lekiwi_city_bringup.py \
  --mode sim --variant base --domain-id 42 --rviz --no-http

# Simulation mode with pure-ROS-2 Camera + LiDAR autonomous driver
"$NERV_PYTHON" packages/nerv-runtime-ros2/examples/lekiwi_city_bringup.py \
  --mode sim --variant base --domain-id 42 --traffic-light-mode auto --junction-sign straight --no-http --with-driver

# Real robot mode: NO simulator started; attaches robot_state_publisher / RViz2 with use_sim_time=false
"$NERV_PYTHON" packages/nerv-runtime-ros2/examples/lekiwi_city_bringup.py \
  --mode real --variant base --domain-id 42 --rviz
```

CLI options: `--mode sim|real`, `--variant base|full`, `--domain-id INT`, `--rviz`,
`--traffic-light-mode auto|red|yellow|green`, `--junction-sign straight|right_turn`,
`--no-http`, `--with-driver`. `SIGINT` / `SIGTERM` cleanly terminates all child process groups.

## Autonomous Driving Example (`city_autonomous_driver.py`)

Subscribes only to `/front_camera/image_raw`, `/front_camera/camera_info`, `/scan`, and
`/base_controller/odom`, and publishes only `/base_controller/cmd_vel` (`TwistStamped`):

- Yellow-outer / white-inner pinhole lane keeping around straights and `R = 0.90 m` corners;
- South red stop line + HSV traffic-light wait (stops cleanly on RED, proceeds on GREEN);
- West T-junction blue sign classification (`straight` arrow vs `right_turn` arrow);
- North construction Camera + LiDAR fusion (amber warning sign + `/scan` cones -> `-Y` holonomic
  bypass -> left-LiDAR clearance check -> `+Y` merge back);
- Central cross-street blue `P` sign pinhole alignment -> `-Y` strafe into `0.60 x 0.60 m` bay and stop.

## Safety & Real-Hardware Boundary

- `bodies/mobile-lekiwi/body.yaml` and `bodies/mobile-manipulator-lekiwi/body.yaml` keep
  `buses.real.verified: false` until physical hardware bench verification (E-stop cut, real LiDAR,
  and live camera checks) is executed by an operator.
- Switching NERV Projects from `sim` to `real` requires stopping and disarming the simulation Run
  first; real motion always requires explicit operator arming and fresh observation supervision.

## Verification (CPU Software EGL + Isolated `ROS_DOMAIN_ID`)

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
MUJOCO_GL=egl LIBGL_ALWAYS_SOFTWARE=1 CUDA_VISIBLE_DEVICES=-1 \
AMENT_PREFIX_PATH=/opt/ros/jazzy ROS_DISTRO=jazzy ROS_PYTHON_VERSION=3 \
LD_LIBRARY_PATH=/opt/ros/jazzy/lib:/opt/ros/jazzy/lib/x86_64-linux-gnu \
PYTHONPATH="/opt/ros/jazzy/lib/python3.12/site-packages:$PWD/src:$PWD/packages/nerv-runtime-sdk/src:$PWD/packages/nerv-runtime-ros2/src" \
"$NERV_PYTHON" -m pytest packages/nerv-runtime-ros2/tests -q
```
