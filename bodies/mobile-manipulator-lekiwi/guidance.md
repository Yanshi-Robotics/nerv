# LeKiwi Mobile Manipulator (`mobile-manipulator-lekiwi`)

Three-wheel holonomic omni-drive mobile base equipped with a 6-DoF manipulator arm, forward
chassis camera (`camera:front`), wrist camera (`camera:wrist`), 360-degree 2D LiDAR (`lidar:scan`),
and chassis IMU (`imu:base`).

## Operational Boundaries
- Phase 1 exposes bounded holonomic base navigation primitives (`drive_velocity`, `move_relative`,
  `stop_base`) with live directional LiDAR obstacle braking over ROS 2 Jazzy.
- Keep the manipulator arm folded in its neutral transport posture while driving; verify overhead
  and lateral clearances before moving.
- Real hardware (`buses.real`) remains `verified: false` until physical bench and E-stop acceptance
  is completed by a human operator.
