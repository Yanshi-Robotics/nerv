# Kite-1（木鸢一号）Indoor Pusher Ducted Micro-Drone (`drone-kite1`)

Self-designed 3-inch indoor Pusher ducted Quad-X micro-drone (`200×200 mm`, `286.4 g` MJF PA12 baseline / Sub-250 g FDM option) combining a 2.0 mm CNC 3K carbon top plate, 18 mm rolled-lip ducts, custom 4-layer `Kite1-Carrier-RevA` dual-5V power/sensor carrier PCB, `MicoAir743-AIO`, `Radxa Zero 3W`, forward 640×480 RGB camera (`camera:front`, 10° downward pitch), downward 2.5 m ToF rangefinder (`range:down`, `MicoAir MTF-02`), downward optical flow (`flow:down`), and 6-axis airframe IMU (`imu:base`).

## Coordinate Frame (REP-103)
- `+X` forward, `+Y` left, `+Z` up; `+yaw` is counter-clockwise.
- `vx_m_s` / `dx_m` move along body forward/backward, `vy_m_s` / `dy_m` strafe left/right,
  `vz_m_s` / `dz_m` climb/descend vertically, and `wz_rad_s` / `dyaw_deg` yaw in place.

## Indoor Safety & Flight Contract
- **Indoor GPS-denied envelope only**: `MicoAir MTF-02` ToF range is capped at 2.5 m and is blinded
  by direct outdoor sunlight. Operate only indoors (or in simulation).
- Always inspect `camera:front`, `range:down`, and 3D odometry before commanding flight.
- Use `takeoff` to lift vertically off a rooftop helipad before horizontal translation, and `land`
  only once centered over a clear landing deck (note: the 10° forward camera sees a front-offset
  landing beacon during approach while terminal descent uses `MTF-02` optical flow + ToF).
- All flight primitives (`takeoff`, `land`, `hover_hold`, `fly_velocity`, `fly_relative`) enforce
  the `2.2 m` altitude ceiling, XY geofence, and 3D quiet-velocity stop confirmation (`vx`, `vy`,
  `vz`, and `wz` all below thresholds over the full quiet window).
- Real hardware (`buses.real`) remains `verified: false` until physical netted bench and ELRS
  kill-switch acceptance is completed by a human operator.
