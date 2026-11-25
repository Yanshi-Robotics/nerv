# LeKiwi Mobile Base (`mobile-lekiwi`)

Three-wheel holonomic omni-drive mobile robot with a forward 640x480 RGB camera (`camera:front`),
a 360-degree 2D planar LiDAR (`lidar:scan`, LD19), and a 6-axis chassis IMU (`imu:base`).

## Coordinate Frame (REP-103)
- `+X` forward, `+Y` left, `+Z` up; `+yaw` is counter-clockwise.
- Because the base has three 120-degree omni wheels, it can drive forward/backward (`vx_m_s` / `dx_m`),
  strafe laterally left/right (`vy_m_s` / `dy_m`), and rotate in place (`wz_rad_s` / `dyaw_deg`).

## Motion & Safety Contract
- Always observe `camera:front` and the LiDAR 12-sector clearance summary before commanding motion.
- Motion primitives (`drive_velocity`, `move_relative`) enforce velocity and duration caps plus a live
  directional LiDAR obstacle brake. A triggered brake stops the base early and reports the measured
  obstacle clearance; inspect the fresh observation before choosing a lateral bypass or turn.
- Stopping (`stop_base`, cancellation, or emergency hold) publishes a zero-velocity burst and waits
  for a measured quiet odometry velocity window before reporting `stop_confirmed: true`.
- Real hardware (`buses.real`) remains `verified: false` until physical bench and E-stop acceptance
  is completed by a human operator.
