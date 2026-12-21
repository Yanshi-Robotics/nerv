"""Failure-first tests for Zero-ROS 3D Spatial Core (ICP, PoseGraph3D, 3D Voxels, Planner, RGB-D)."""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from nerv_runtime_sdk.dof import CameraFrameMeta, CameraOpticalFrame
from nerv_runtime_sdk.spatial import MetricFrameHeader, PointCloud3D, Pose3D

from nerv_runtime_kernel import (
    ClearanceNavPlanner,
    HardwareDepthUnavailableError,
    HardwareRgbdGeometry,
    KissIcp3DOdometry,
    PoseGraph3D,
    VoxelOccupancyMap3D,
    ZeroRosSpatialCore,
    exp_se3,
    exp_so3,
    invert_se3,
    log_se3,
    log_so3,
    matrix_to_pose3d,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
EMBODIMENTS_DIR = REPO_ROOT / "packages" / "nerv-embodiment-compiler" / "embodiments"


def _make_structured_room_cloud(seed: int = 7) -> np.ndarray:
    """Create a rich 3D L-shaped room + table point cloud (non-degenerate along all 6 DoF)."""
    rng = np.random.default_rng(seed)
    pts: list[np.ndarray] = []
    # Back wall at x = 3.0, y in [-2, 2], z in [0, 2.2]
    y = rng.uniform(-2.0, 2.0, 220)
    z = rng.uniform(0.0, 2.2, 220)
    pts.append(np.stack([np.full(220, 3.0), y, z], axis=1))
    # Left wall at y = 2.0, x in [0, 3.0], z in [0, 2.2]
    x = rng.uniform(0.0, 3.0, 200)
    z = rng.uniform(0.0, 2.2, 200)
    pts.append(np.stack([x, np.full(200, 2.0), z], axis=1))
    # Floor patch z = 0.0
    x = rng.uniform(0.3, 2.8, 160)
    y = rng.uniform(-1.8, 1.8, 160)
    pts.append(np.stack([x, y, np.zeros(160)], axis=1))
    # Table top z = 0.75 + cylindrical pillar for distinct 3D geometry
    x = rng.uniform(1.2, 2.0, 90)
    y = rng.uniform(-0.8, 0.2, 90)
    pts.append(np.stack([x, y, np.full(90, 0.75)], axis=1))
    return np.vstack(pts)


def test_se3_lie_group_roundtrip_including_pi_rotation():
    for vec in (
        np.array([0.0, 0.0, 0.0, 0.0, 0.0, 0.0]),
        np.array([0.4, -0.7, 1.2, 0.2, -0.35, 0.9]),
        np.array([0.1, 0.2, -0.3, 0.0, 0.0, math.pi]),
    ):
        T = exp_se3(vec)
        assert np.allclose(T @ invert_se3(T), np.eye(4), atol=1e-10)
        pose = matrix_to_pose3d(T)
        assert np.allclose(pose.to_matrix(), T, atol=1e-9)
        xi_back = log_se3(T)
        assert np.allclose(exp_se3(xi_back), T, atol=1e-9)
        assert np.allclose(exp_so3(log_so3(T[:3, :3])), T[:3, :3], atol=1e-9)


def test_kiss_icp_3d_odometry_converges_with_outliers_and_rejects_2d_lidar():
    target_map = _make_structured_room_cloud(seed=42)
    # Known rigid ground-truth transform T_target_from_source.
    T_gt = exp_se3(np.array([0.18, -0.12, 0.05, 0.03, -0.02, 0.14]))
    T_src_from_tgt = invert_se3(T_gt)
    source_clean = (target_map @ T_src_from_tgt[:3, :3].T) + T_src_from_tgt[:3, 3]

    # Inject 10% dynamic outlier points (e.g. moving pet/person).
    rng = np.random.default_rng(99)
    outliers = rng.uniform([-1.5, -1.5, 0.1], [2.5, 1.5, 1.6], size=(60, 3))
    source_noisy = np.vstack([source_clean, outliers])

    icp = KissIcp3DOdometry(voxel_size_m=0.04, initial_threshold_m=0.60, max_iterations=50)
    res = icp.register_scan(source_noisy, target_map, downsample=False)
    trans_err = float(np.linalg.norm(res.transform_4x4[:3, 3] - T_gt[:3, 3]))
    rot_err_rad = float(np.linalg.norm(log_so3(res.transform_4x4[:3, :3].T @ T_gt[:3, :3])))
    assert res.converged is True
    assert trans_err < 0.005, f"ICP translation error too high: {trans_err:.4f} m"
    assert math.degrees(rot_err_rad) < 0.5, f"ICP rotation error too high: {math.degrees(rot_err_rad):.3f} deg"

    # Explicit 2D LiDAR sensor_id rejection across hardware/topic variants.
    for bad_id in ("rplidar_c1", "rplidar_a1", "front_rplidar", "ydlidar_g4", "hokuyo_urg_04lx", "scan_flat_2d"):
        bad_cloud = PointCloud3D(
            header=MetricFrameHeader(frame_id="base_link", timestamp_ns=1000),
            sensor_id=bad_id,
            points_xyz_m=[(1.0, 0.0, 0.2), (1.0, 0.5, 0.2), (1.0, -0.5, 0.2)],
        )
        with pytest.raises(ValueError, match="2D LiDAR"):
            icp.process_cloud(bad_cloud)

    # Geometric rejection of flat z=0 2D ring scans and tilted coplanar 2D scans even with neutral sensor_id!
    angles = np.linspace(0.0, 2.0 * math.pi, 36, endpoint=False)
    flat_ring = np.stack([2.0 * np.cos(angles), 2.0 * np.sin(angles), np.zeros_like(angles)], axis=1)
    flat_cloud = PointCloud3D(
        header=MetricFrameHeader(frame_id="base_link", timestamp_ns=1000),
        sensor_id="lidar_main",
        points_xyz_m=[(float(p[0]), float(p[1]), float(p[2])) for p in flat_ring],
    )
    with pytest.raises(ValueError, match="2D planar scan"):
        icp.process_cloud(flat_cloud)

    # Tilted coplanar 2D scan (z_span > 0.03 m due to tilt, but zero out-of-plane thickness!).
    R_tilt = exp_so3(np.array([0.35, 0.0, 0.0]))
    tilted_ring = flat_ring @ R_tilt.T
    with pytest.raises(ValueError, match="Coplanar 2D planar scan"):
        icp.process_cloud(tilted_ring)


def test_pose_graph_3d_loop_closure_reduces_drift_error():
    # Build a 4-corner closed 3D square trajectory (0 -> 1 -> 2 -> 3 -> 4 == 0) with cumulative drift.
    true_poses = [
        exp_se3(np.array([0.0, 0.0, 0.0, 0.0, 0.0, 0.0])),
        exp_se3(np.array([2.0, 0.0, 0.0, 0.0, 0.0, math.pi / 2.0])),
        exp_se3(np.array([2.0, 2.0, 0.05, 0.0, 0.0, math.pi])),
        exp_se3(np.array([0.0, 2.0, 0.05, 0.0, 0.0, -math.pi / 2.0])),
        exp_se3(np.array([0.0, 0.0, 0.0, 0.0, 0.0, 0.0])),
    ]
    # Perturb initial estimates with progressive drift (~0.40 m on node 4).
    drift_steps = [
        np.zeros(6),
        np.array([0.08, -0.05, 0.01, 0.0, 0.0, 0.04]),
        np.array([0.18, -0.11, 0.02, 0.0, 0.0, 0.08]),
        np.array([0.28, -0.15, 0.03, 0.0, 0.0, 0.11]),
        np.array([0.38, -0.20, 0.04, 0.0, 0.0, 0.14]),
    ]
    graph = PoseGraph3D()
    for nid, (T_true, d) in enumerate(zip(true_poses, drift_steps, strict=True)):
        graph.add_node(nid, T_true @ exp_se3(d))

    # Add true relative odometry edges plus strong loop-closure edge (4 -> 0).
    for i in range(4):
        rel_true = invert_se3(true_poses[i]) @ true_poses[i + 1]
        graph.add_edge(i, i + 1, rel_true)
    graph.add_edge(4, 0, np.eye(4), information_diag=(500.0, 500.0, 500.0, 800.0, 800.0, 800.0), is_loop_closure=True)

    opt = graph.optimize(max_iterations=30)
    assert opt.converged is True
    assert opt.initial_error > 10.0
    assert opt.final_error < opt.initial_error * 1e-4
    # Node 4 should relax right back to origin (node 0).
    p4 = np.asarray(opt.poses_by_id[4].position_m)
    assert float(np.linalg.norm(p4)) < 0.01


def test_voxel_occupancy_map_3d_integration_ray_carving_and_sdk_export():
    vmap = VoxelOccupancyMap3D(
        origin_xyz_m=(-1.0, -1.0, 0.0),
        dimensions_xyz=(80, 80, 40),
        resolution_m=0.05,
    )
    sensor_pose = Pose3D(frame_id="map_local", position_m=(0.0, 0.0, 0.5))

    # Dynamic obstacle at world (1.0, 0.0, 0.5) == sensor-frame (1.0, 0.0, 0.0) (hit 3 times for strong log-odds).
    obs_pts = np.array([[1.0, 0.0, 0.0], [1.0, 0.02, 0.0], [1.0, -0.02, 0.0]])
    for _ in range(3):
        vmap.integrate_point_cloud(obs_pts, sensor_pose, ray_carve=False)
    occ_ijk = vmap.world_to_voxel((1.0, 0.0, 0.5))
    assert any(tuple(r) == occ_ijk for r in vmap.occupied_indices())

    # Export to frozen nerv_runtime_sdk.spatial.OccupancyGrid3D.
    grid_msg = vmap.to_occupancy_grid_3d(MetricFrameHeader(frame_id="map_local", timestamp_ns=5000))
    assert occ_ijk in grid_msg.occupied_voxels

    # Obstacle moves away; 3D rays now hit back wall at world (2.2, 0.0, 0.5), carving (1.0, 0.0, 0.5) back to free!
    wall_pts = np.array([[2.2, 0.0, 0.0]])
    for _ in range(10):
        vmap.integrate_point_cloud(wall_pts, sensor_pose, ray_carve=True)
    assert not any(tuple(r) == occ_ijk for r in vmap.occupied_indices())
    wall_ijk = vmap.world_to_voxel((2.2, 0.0, 0.5))
    assert any(tuple(r) == wall_ijk for r in vmap.occupied_indices())


def test_clearance_nav_planner_0p72m_bathroom_doorway_and_mppi_kinematics():
    # Build a 3D wall at x in [1.45, 1.55], z in [0.0, 2.0] with an exact 0.72 m clear doorway y in [-0.36, +0.36].
    vmap = VoxelOccupancyMap3D(
        origin_xyz_m=(0.0, -1.5, 0.0),
        dimensions_xyz=(80, 75, 25),
        resolution_m=0.04,
    )
    vmap.set_box_occupied((1.44, -1.50, 0.0), (1.56, -0.36, 1.80))
    vmap.set_box_occupied((1.44, 0.36, 0.0), (1.56, 1.50, 1.80))
    cgrid = vmap.project_2d_clearance_grid(z_min_m=0.05, z_max_m=1.75)

    start = (0.50, 0.0, 0.0)
    goal = (2.50, 0.0, 0.0)

    # 1. PAL TIAGo Pro (0.50 m base width, diff_drive) -> clears 0.72 m doorway cleanly (+110 mm/side).
    tiago_planner = ClearanceNavPlanner(vmap, kinematics="diff_drive", robot_width_m=0.50, min_margin_per_side_m=0.04)
    tiago_plan = tiago_planner.plan_path(start, goal, clearance_grid=cgrid)
    assert tiago_plan.success is True
    assert tiago_plan.min_path_clearance_m >= tiago_planner.required_clearance_m - 1e-6

    # MPPI local rollout scorer on diff_drive MUST enforce vy == 0.0 and advance forward!
    mppi_diff = tiago_planner.score_mppi_twist(start, tiago_plan.waypoints_xyyaw, clearance_grid=cgrid, seed=1)
    assert mppi_diff.feasible_rollouts > 0
    assert mppi_diff.twist_2d[0] > 0.05
    assert mppi_diff.twist_2d[1] == 0.0

    # 2. Rainbow RBY1 (0.60 m base width, diff_drive) -> clears 0.72 m doorway (+60 mm/side >= 40 mm/side).
    rby1_planner = ClearanceNavPlanner(vmap, kinematics="diff_drive", robot_width_m=0.60, min_margin_per_side_m=0.04)
    rby1_plan = rby1_planner.plan_path(start, goal, clearance_grid=cgrid)
    assert rby1_plan.success is True
    assert rby1_plan.min_path_clearance_m >= rby1_planner.required_clearance_m - 1e-6

    # 3. Wide 0.675 m robot -> margin is 22.5 mm/side < 40 mm/side -> REJECTED as narrow_passage_blocked!
    wide_planner = ClearanceNavPlanner(vmap, kinematics="diff_drive", robot_width_m=0.675, min_margin_per_side_m=0.04)
    wide_plan = wide_planner.plan_path(start, goal, clearance_grid=cgrid)
    assert wide_plan.success is False
    assert wide_plan.reason == "narrow_passage_blocked"

    # 4. Holonomic planner + MPPI permits lateral strafe toward off-axis waypoint.
    holo_planner = ClearanceNavPlanner(vmap, kinematics="holonomic", robot_width_m=0.50, min_margin_per_side_m=0.04)
    mppi_holo = holo_planner.score_mppi_twist((0.50, 0.0, 0.0), [(0.50, 0.60, 0.0)], clearance_grid=cgrid, seed=2)
    assert mppi_holo.feasible_rollouts > 0
    assert mppi_holo.twist_2d[1] > 0.05


def test_hardware_rgbd_geometry_deprojection_and_modality_honesty():
    rig_path = EMBODIMENTS_DIR / "pal-tiago-pro" / "compiled" / "camera_rig.json"
    rig = json.loads(rig_path.read_text(encoding="utf-8"))
    geom = HardwareRgbdGeometry.from_camera_rig(rig)

    # Principal point (cx=319.5, cy=239.5) at depth 2.0 m on head_rgbd:
    # T_parent_from_camera_rdf maps +Z_cam -> +X_parent with translation (0.1, 0.0, 0.08).
    px, py, pz = geom.deproject_pixel("camera:head", 319.5, 239.5, 2.0)
    assert (px, py, pz) == pytest.approx((2.1, 0.0, 0.08), abs=1e-6)

    # Pixel to the right (+u -> +X_cam -> -Y_parent in FLU) and down (+v -> +Y_cam -> -Z_parent in FLU).
    fx = rig["cameras"][0]["intrinsics_px"]["fx"]
    rx, ry, rz = geom.deproject_pixel("head_rgbd", 319.5 + fx * 0.5, 239.5 + fx * 0.25, 2.0)
    assert (rx, ry, rz) == pytest.approx((2.1, -1.0, 0.08 - 0.5), abs=1e-5)

    # Vectorized depth image deprojection produces FLU points cleanly.
    depth_img = np.full((480, 640), 1.5, dtype=np.float32)
    pts = geom.deproject_depth_image("camera:head", depth_img, stride=32)
    assert pts.ndim == 2 and pts.shape[1] == 3 and pts.shape[0] > 100
    assert np.allclose(pts[:, 0], 1.6, atol=1e-4)

    # OpenGL RUB extrinsics conversion via CameraFrameMeta matches OpenCV RDF exactly.
    meta_rub = CameraFrameMeta(
        sensor_id="cam:rub_test",
        stream_key="rub_test",
        optical_frame=CameraOpticalFrame.OPENGL_RUB,
        width=640,
        height=480,
        has_hardware_depth=True,
        depth_present=True,
        intrinsics_k=(415.6922, 415.6922, 319.5, 239.5),
        transform_base_from_camera=rig["cameras"][0]["T_parent_from_camera_rub"]["matrix_4x4"],
    )
    geom.register_camera_meta(meta_rub)
    assert geom.deproject_pixel("cam:rub_test", 319.5, 239.5, 2.0) == pytest.approx((2.1, 0.0, 0.08), abs=1e-6)

    # Modality honesty: RGB-only camera (has_hardware_depth=False) MUST refuse depth queries!
    rgb_only = CameraFrameMeta(
        sensor_id="cam:rgb_only",
        stream_key="rgb_only",
        optical_frame=CameraOpticalFrame.OPENCV_RDF,
        width=640,
        height=480,
        has_hardware_depth=False,
        depth_present=False,
        intrinsics_k=(400.0, 400.0, 320.0, 240.0),
        transform_base_from_camera=np.eye(4).tolist(),
    )
    geom.register_camera_meta(rgb_only)
    with pytest.raises(HardwareDepthUnavailableError, match="has_hardware_depth=False"):
        geom.deproject_pixel("cam:rgb_only", 320.0, 240.0, 1.0)
    with pytest.raises(HardwareDepthUnavailableError, match="has_hardware_depth=False"):
        geom.deproject_depth_image("cam:rgb_only", depth_img, stride=32)

    # ZeroRosSpatialCore integrates updates cleanly with zero ROS dependencies.
    spatial = ZeroRosSpatialCore(rgbd_geometry=geom)
    assert spatial.rgbd_geometry.get_camera("camera:head").has_hardware_depth is True


def test_nearest_neighbors_ckdtree_equivalence_and_numpy_fallback():
    from nerv_runtime_kernel import spatial_core

    rng = np.random.default_rng(123)
    target = rng.uniform(-5.0, 5.0, size=(600, 3))
    query = rng.uniform(-5.0, 5.0, size=(400, 3))

    idx_np, dist_np = spatial_core._nearest_neighbors_chunked(query, target, use_kdtree=False)
    idx_auto, dist_auto = spatial_core._nearest_neighbors_chunked(query, target, use_kdtree=True)
    assert idx_auto.shape == (400,)
    assert dist_auto.shape == (400,)
    np.testing.assert_allclose(dist_auto, dist_np, rtol=1e-10, atol=1e-10)
    np.testing.assert_array_equal(idx_auto, idx_np)

    # Empty query handling stays clean on both paths.
    idx_empty, dist_empty = spatial_core._nearest_neighbors_chunked(np.empty((0, 3)), target, use_kdtree=True)
    assert idx_empty.shape == (0,) and dist_empty.shape == (0,)
