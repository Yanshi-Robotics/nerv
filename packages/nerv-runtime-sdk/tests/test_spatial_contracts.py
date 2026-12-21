"""Failure-first unit and adversarial tests for 3D-first spatial and Real2Sim contracts."""
from __future__ import annotations

import math

import numpy as np
import pytest
from pydantic import ValidationError

from nerv_runtime_sdk.spatial import (
    DEFAULT_TEMPORAL_TTL_S,
    UINT64_MAX,
    MetricFrameHeader,
    OccupancyGrid3D,
    PointCloud3D,
    Pose3D,
    Real2SimInputKind,
    Real2SimMode,
    Real2SimWorldManifest,
    SceneObjectNode,
    TemporalClass,
    validate_real2sim_input_kind,
)


def test_pose3d_flu_wxyz_and_se3_matrix():
    # 90 deg yaw about +Z (FLU): w=cos(pi/4), z=sin(pi/4)
    pose = Pose3D(
        frame_id="map_local",
        position_m=(1.5, -0.5, 0.85),
        orientation_wxyz=(2.0, 0.0, 0.0, 2.0),  # unnormalized -> normalized to unit length
    )
    assert pose.convention == "flu"
    assert pose.orientation_wxyz == pytest.approx((math.sqrt(0.5), 0.0, 0.0, math.sqrt(0.5)))

    mat = pose.to_matrix()
    assert mat.shape == (4, 4)
    assert np.allclose(mat[:3, :3].T @ mat[:3, :3], np.eye(3), atol=1e-12)
    assert np.isclose(np.linalg.det(mat[:3, :3]), 1.0)
    # Rotating +X forward by +90 deg about +Z gives +Y left.
    assert np.allclose(mat[:3, :3] @ np.array([1.0, 0.0, 0.0]), [0.0, 1.0, 0.0], atol=1e-12)
    assert np.allclose(mat[:3, 3], [1.5, -0.5, 0.85])

    with pytest.raises(ValidationError):
        Pose3D(orientation_wxyz=(0.0, 0.0, 0.0, 0.0))
    with pytest.raises(ValidationError):
        Pose3D(position_m=(math.nan, 0.0, 0.0))
    with pytest.raises(ValidationError):
        Pose3D(convention="ned")


def test_metric_frame_header_uint64_bounds_and_gt_rejection():
    h_min = MetricFrameHeader(frame_id="map_local", timestamp_ns=0)
    h_max = MetricFrameHeader(frame_id="lidar_link", timestamp_ns=UINT64_MAX)
    assert h_min.timestamp_ns == 0 and h_max.timestamp_ns == UINT64_MAX

    with pytest.raises(ValidationError, match="uint64"):
        MetricFrameHeader(frame_id="map_local", timestamp_ns=-1)
    with pytest.raises(ValidationError, match="uint64"):
        MetricFrameHeader(frame_id="map_local", timestamp_ns=UINT64_MAX + 1)
    with pytest.raises(ValidationError):
        MetricFrameHeader(frame_id="map_local", timestamp_ns=True)
    with pytest.raises(ValidationError, match="Ground-truth frame_id"):
        MetricFrameHeader(frame_id="/gt/world_state", timestamp_ns=100)


def test_pointcloud3d_and_occupancy_grid_3d():
    hdr = MetricFrameHeader(frame_id="lidar_link", timestamp_ns=1_000_000)
    cloud = PointCloud3D(
        header=hdr,
        sensor_id="lidar:mid360",
        points_xyz_m=[(1.0, 0.0, 0.5), (1.2, -0.3, 0.8)],
    )
    assert cloud.point_count == 2

    with pytest.raises(ValidationError, match="must match inline points"):
        PointCloud3D(header=hdr, sensor_id="lidar:mid360", points_xyz_m=[(1.0, 0.0, 0.5)], point_count=5)
    with pytest.raises(ValidationError, match="max_range_m"):
        PointCloud3D(header=hdr, sensor_id="lidar:mid360", min_range_m=5.0, max_range_m=5.0)

    grid = OccupancyGrid3D(
        header=MetricFrameHeader(frame_id="map_local", timestamp_ns=1_000_000),
        resolution_m=0.05,
        dimensions_xyz=(100, 100, 40),
        occupied_voxels=[(0, 0, 0), (99, 99, 39)],
    )
    assert grid.world_to_voxel((0.12, 0.26, 0.51)) == (2, 5, 10)
    assert grid.is_in_bounds((2, 5, 10)) is True
    assert grid.is_in_bounds((100, 0, 0)) is False

    with pytest.raises(ValidationError, match="out of bounds"):
        OccupancyGrid3D(
            header=hdr,
            resolution_m=0.05,
            dimensions_xyz=(10, 10, 10),
            occupied_voxels=[(10, 0, 0)],
        )
    with pytest.raises(ValidationError, match="positive integer"):
        OccupancyGrid3D(header=hdr, resolution_m=0.05, dimensions_xyz=(10, 0, 10))


def test_temporal_class_default_ttls_and_scene_object_staleness():
    assert DEFAULT_TEMPORAL_TTL_S[TemporalClass.STATIC] is None
    assert DEFAULT_TEMPORAL_TTL_S[TemporalClass.SEMI_STATIC] == 600.0
    assert DEFAULT_TEMPORAL_TTL_S[TemporalClass.DYNAMIC_AGENT] == 8.0

    pose = Pose3D(frame_id="map_local", position_m=(2.0, 1.0, 0.3))
    cat = SceneObjectNode(
        entity_id="cat_01",
        class_label="cat",
        temporal_class=TemporalClass.DYNAMIC_AGENT,
        pose=pose,
        bbox_size_m=(0.45, 0.20, 0.28),
        first_seen_ts_ns=10_000_000_000,
        last_seen_ts_ns=10_000_000_000,
    )
    assert cat.ttl_s == 8.0
    assert cat.is_stale(17_900_000_000) is False
    assert cat.is_stale(18_000_000_000) is False
    assert cat.is_stale(18_000_000_001) is True

    # Clock reversal must raise ValueError.
    with pytest.raises(ValueError, match="cannot precede"):
        cat.is_stale(9_000_000_000)

    # Dynamic agent cannot opt out of finite TTL.
    with pytest.raises(ValidationError, match="finite positive ttl_s"):
        SceneObjectNode(
            entity_id="cat_bad",
            class_label="cat",
            temporal_class=TemporalClass.DYNAMIC_AGENT,
            pose=pose,
            bbox_size_m=(0.4, 0.2, 0.2),
            ttl_s=None,
            first_seen_ts_ns=1,
            last_seen_ts_ns=1,
        )

    # Static fixture never expires from wall/sim time alone, but does become stale after >=2 misses.
    fridge = SceneObjectNode(
        entity_id="fridge_01",
        class_label="refrigerator",
        temporal_class=TemporalClass.STATIC,
        pose=pose,
        bbox_size_m=(0.75, 0.70, 1.80),
        first_seen_ts_ns=0,
        last_seen_ts_ns=0,
    )
    assert fridge.ttl_s is None
    assert fridge.is_stale(1_000_000_000_000_000) is False
    fridge.miss_count = 2
    assert fridge.is_stale(1_000_000_000) is True


def test_real2sim_mature_3d_only_and_explicit_2d_lidar_rejection():
    assert {k.value for k in Real2SimInputKind} == {
        "iphone_lidar_roomplan",
        "rgbd_2dgs_pgsr",
        "lidar3d_fast_livo2",
    }

    for kind in Real2SimInputKind:
        manifest = Real2SimWorldManifest(
            world_id=f"home-{kind.value.replace('_', '-')}",
            input_kind=kind,
            mode=Real2SimMode.COUSINS,
            source_sensor_hardware="iPhone 15 Pro LiDAR",
            floor_area_m2=90.0,
            cousin_variant_count=4,
            spdx_license="CC-BY-4.0",
            provenance_sha256={"scene.xml": "a" * 64, "meshes/wall.obj": "b" * 64},
            created_at_ns=1_700_000_000_000_000_000,
        )
        assert manifest.pure_data_only is True

    # Adversarial: ALL 2D LiDAR sensor variants explicitly rejected.
    for forbidden in (
        "lidar_2d",
        "2d_lidar",
        "lidar2d",
        "2dlidar",
        "LIDAR-2D",
        "rplidar",
        "rplidar_c1",
        "ld19",
        "laser_scan_2d",
        "single_line_lidar",
    ):
        with pytest.raises(ValueError, match="2D LiDAR"):
            validate_real2sim_input_kind(forbidden)
        with pytest.raises(ValidationError, match="2D LiDAR"):
            Real2SimWorldManifest(
                world_id="bad-2d-home",
                input_kind=forbidden,
                mode=Real2SimMode.TWIN,
                source_sensor_hardware="RPLIDAR C1",
                floor_area_m2=50.0,
                spdx_license="CC0-1.0",
                created_at_ns=10,
            )

    # Pure-Data World Pack forbids Python scripts.
    with pytest.raises(ValidationError, match="Python files"):
        Real2SimWorldManifest(
            world_id="bad-py-pack",
            input_kind=Real2SimInputKind.RGBD_2DGS_PGSR,
            mode=Real2SimMode.TWIN,
            source_sensor_hardware="Orbbec Gemini 335L",
            floor_area_m2=50.0,
            spdx_license="CC0-1.0",
            provenance_sha256={"operator.py": "a" * 64},
            created_at_ns=10,
        )

    # Twin mode forbids cousin_variant_count > 1.
    with pytest.raises(ValidationError, match="cousin_variant_count == 1"):
        Real2SimWorldManifest(
            world_id="bad-twin-count",
            input_kind=Real2SimInputKind.LIDAR3D_FAST_LIVO2,
            mode=Real2SimMode.TWIN,
            source_sensor_hardware="Livox Mid-360",
            floor_area_m2=120.0,
            cousin_variant_count=3,
            spdx_license="Apache-2.0",
            created_at_ns=10,
        )
