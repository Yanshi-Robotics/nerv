"""Unit and MuJoCo cross-check tests for BodyNode delegation, pure-NumPy kinematics, and calibration."""
from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient
import numpy as np
import pytest

from nerv.body.arm_ik import arm_kinematics_for, solve_arm_delta, solve_arm_pose
from nerv.body.skills import StopFlag
from nerv.body.workspace_calibration import (
    T_base_from_wrist,
    camera_transform_base_from_camera,
    from_tabletop_workbench_config,
    load_robot_calibration,
    validate_robot_calibration,
)
from nerv_runtime_sdk.kinematics import (
    LeKiwiArmKinematics,
    SO101Kinematics,
    fk_reachability_mask,
    invert_transform,
    make_transform,
    matrix_to_quat_wxyz,
    pinhole_deproject_pixel,
    pinhole_intrinsics_from_fovy,
    quat_wxyz_to_matrix,
    ros_optical_to_opengl_transform,
    solve_delta_ik,
    solve_ik,
)
from nerv_runtime_sdk.node import BodyNode, build_app

ROOT = Path(__file__).resolve().parents[1]
WORLD = ROOT / "nerv-assets"


def _load_workbench_generator():
    spec = importlib.util.spec_from_file_location(
        "nerv_workbench_assets_m2a1",
        WORLD / "scenes/tabletop_workbench/__init__.py",
        submodule_search_locations=[str(WORLD / "scenes/tabletop_workbench")],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    from nerv_workbench_assets_m2a1.generate import build  # noqa: E402

    return build


# ---------------------------------------------------------------------------
# 1. BodyNode delegation through BuiltinRuntime-like wrapper (_impl)
# ---------------------------------------------------------------------------
def test_body_node_delegates_protocol_32_through_builtin_like_impl():
    state = {"running": False, "runner_running": False, "preempted": [], "setpoints": []}

    class InnerArm:
        held = False

        def setpoint(self, *, execution_id, seq, ttl_ms, target, latest_frame_seq=None):
            state["running"] = True
            state["setpoints"].append((execution_id, seq, ttl_ms, target, latest_frame_seq))
            return {"ok": True}

        def preempt(self, *, mode="early_stop", reason="preempt"):
            state["running"] = False
            state["preempted"].append((mode, reason))
            return {"ok": True, "stop_confirmed": True, "stop_evidence": {"stop_confirmed": True}}

        def execution_status(self):
            return {"running": state["running"], "execution": "setpoint" if state["running"] else ""}

    class BuiltinWrapper:
        name = "so101-builtin-wrapper"
        family = "arm"
        version = "1.2.0"

        def __init__(self, impl):
            self._impl = impl
            self.held = False

        def actions(self):
            return [{"name": "stream_joints", "kind": "primitive", "description": "s", "parameters": {}}]

        def observe(self):
            return {}, []

        def invoke(self, name, **kwargs):
            return {"ok": True}

        def status(self):
            return {"held": self.held, "stop_evidence": {"stop_confirmed": not state["running"]}}

        def execution_status(self):
            return {"running": state["runner_running"], "execution": "skill" if state["runner_running"] else ""}

        def stream_jpeg(self):
            return None

        def sensor_names(self):
            return []

        def config_options(self):
            return []

        def set_option(self, k, v):
            return {"ok": True}

        def hold(self, reason="operator"):
            self.held = True
            state["running"] = False
            return {"ok": True, "held": True, "stop_confirmed": True}

        def release(self):
            self.held = False
            return {"ok": True, "held": False}

        def cancel_current(self, reason="cancelled"):
            state["running"] = False
            return {"ok": True, "stop_confirmed": True}

        def close(self):
            return None

    inner = InnerArm()
    wrapper = BuiltinWrapper(inner)
    stop = StopFlag()
    node = BodyNode(wrapper, guidance="arm", stop=stop, armed=True, require_control=True)
    app = build_app(node, [])

    with TestClient(app) as client:
        claim = client.post(
            "/control/claim",
            json={
                "token": "tok-arm",
                "owner": "agent-arm",
                "generation": 1,
                "allowed_actions": ["stream_joints"],
                "max_runtime_s": 30.0,
                "action_budget": 10,
            },
        )
        assert claim.status_code == 200 and claim.json()["ok"] is True

        sp = client.post(
            "/executions/setpoint",
            json={
                "token": "tok-arm",
                "generation": 1,
                "execution_id": "exec-1",
                "seq": 1,
                "ttl_ms": 500,
                "target": {"joints": {"shoulder_pan": 10.0}},
            },
        )
        assert sp.status_code == 200 and sp.json()["ok"] is True
        assert len(state["setpoints"]) == 1
        assert state["setpoints"][0][0] == "exec-1"

        st = client.post("/executions/status").json()
        assert st["running"] is True
        assert st["execution"] == "setpoint"

        # Claim must be rejected while delegated inner execution is active.
        blocked_claim = client.post(
            "/control/claim",
            json={
                "token": "tok-arm-2",
                "owner": "agent-arm",
                "generation": 2,
                "allowed_actions": ["stream_joints"],
                "max_runtime_s": 30.0,
                "action_budget": 10,
            },
        )
        assert blocked_claim.json()["ok"] is False

        pre = client.post(
            "/executions/preempt",
            json={"token": "tok-arm", "generation": 1, "mode": "early_stop", "reason": "target_reached"},
        )
        assert pre.status_code == 200
        pre_body = pre.json()
        assert pre_body["ok"] is True
        assert pre_body["stop_confirmed"] is True
        assert state["preempted"] == [("early_stop", "target_reached")]
        assert not stop.is_set()  # preempt delegated cleanly without premature StopFlag trip
        assert client.post("/executions/status").json()["running"] is False


def test_body_node_delegates_through_real_builtin_runtime():
    from nerv.body.families.arm import ArmBody
    from nerv.runtime.builtin import BuiltinRuntime

    arm_state = {"running": False, "setpoints": [], "preempts": []}
    arm = ArmBody.__new__(ArmBody)
    arm.name = "arm-lerobot-so101"
    arm.version = "1.2.0"
    arm.joints = ["shoulder_pan", "shoulder_lift"]
    arm._held = False
    arm.runner = SimpleNamespace(running="", stop=StopFlag())
    arm.sensor_names = lambda: ["camera:top"]
    arm.actions = lambda: [{"name": "stream_joints", "kind": "primitive", "description": "s", "parameters": {}}]
    arm.tools = arm.actions
    arm.status = lambda: {"held": False, "stop_evidence": {"stop_confirmed": not arm_state["running"]}}
    arm._read = lambda: (SimpleNamespace(t=0.0, joint_pos=[0.0, 0.0]), {"shoulder_pan": 0.0, "shoulder_lift": 0.0})
    arm.bus = SimpleNamespace(write=lambda *a, **kw: None)

    def _sp(**kw):
        arm_state["running"] = True
        arm_state["setpoints"].append(kw)
        return {"ok": True}

    def _pre(**kw):
        arm_state["running"] = False
        arm_state["preempts"].append(kw)
        return {"ok": True, "stop_confirmed": True, "stop_evidence": {"stop_confirmed": True}}

    arm.setpoint = _sp
    arm.preempt = _pre
    arm.execution_status = lambda: {"running": arm_state["running"], "execution": "setpoint" if arm_state["running"] else ""}

    runtime = BuiltinRuntime(SimpleNamespace(id="arm-lerobot-so101", family="arm", configuration={"sensors": []}), None)
    runtime._impl = arm
    runtime.stop = arm.runner.stop
    node = BodyNode(runtime, guidance="arm", stop=runtime.stop, armed=True, require_control=False)

    assert node.execution_status()["running"] is False
    code, sp_res = node.setpoint(execution_id="e1", seq=1, ttl_ms=200, target={"joints": {"shoulder_pan": 5.0}})
    assert code == 200 and sp_res["ok"] is True
    assert len(arm_state["setpoints"]) == 1
    assert node.execution_status()["running"] is True
    code, pre_res = node.preempt(mode="early_stop", reason="done")
    assert code == 200 and pre_res["ok"] is True and pre_res["stop_confirmed"] is True
    assert len(arm_state["preempts"]) == 1
    assert node.execution_status()["running"] is False
    assert not runtime.stop.is_set()
    node.close_timers()


# ---------------------------------------------------------------------------
# 2. Pure-NumPy SE(3), FK, Analytical Jacobian vs MuJoCo (< 1e-12)
# ---------------------------------------------------------------------------
def test_se3_and_quaternion_roundtrip():
    rng = np.random.default_rng(12345)
    for _ in range(10):
        q = rng.normal(size=4)
        q /= np.linalg.norm(q)
        r = quat_wxyz_to_matrix(q)
        assert np.allclose(r.T @ r, np.eye(3), atol=1e-12)
        assert abs(np.linalg.det(r) - 1.0) < 1e-12
        q2 = matrix_to_quat_wxyz(r)
        assert np.allclose(quat_wxyz_to_matrix(q2), r, atol=1e-12)

        t = make_transform(rng.normal(size=3), q)
        t_inv = invert_transform(t)
        assert np.allclose(t @ t_inv, np.eye(4), atol=1e-12)


def test_so101_fk_and_jacobian_match_mujoco():
    mujoco = pytest.importorskip("mujoco")
    xml_path = WORLD / "robots/so101/so101.xml"
    model = mujoco.MjModel.from_xml_path(str(xml_path))
    data = mujoco.MjData(model)
    kin = SO101Kinematics()

    base_bid = model.body("base").id
    ee_sid = model.site("gripperframe").id
    cam_cid = model.camera("wrist_cam").id
    q_adrs = [model.jnt_qposadr[model.joint(n).id] for n in kin.JOINT_NAMES]
    d_adrs = [model.jnt_dofadr[model.joint(n).id] for n in kin.JOINT_NAMES]

    rng = np.random.default_rng(2026)
    configs = [np.zeros(5)] + [rng.uniform(kin.LIMITS_RAD[:, 0], kin.LIMITS_RAD[:, 1]) for _ in range(6)]
    for q in configs:
        for adr, val in zip(q_adrs, q):
            data.qpos[adr] = val
        mujoco.mj_forward(model, data)

        base_pos = data.xpos[base_bid]
        base_rot = data.xmat[base_bid].reshape(3, 3)
        t_wb = np.eye(4)
        t_wb[:3, :3] = base_rot
        t_wb[:3, 3] = base_pos
        t_bw = invert_transform(t_wb)

        t_ee_mj = np.eye(4)
        t_ee_mj[:3, :3] = data.site_xmat[ee_sid].reshape(3, 3)
        t_ee_mj[:3, 3] = data.site_xpos[ee_sid]
        t_be_mj = t_bw @ t_ee_mj

        t_be_np = kin.fk(q)
        assert np.max(np.abs(t_be_np[:3, 3] - t_be_mj[:3, 3])) < 1e-12
        assert np.max(np.abs(t_be_np[:3, :3] - t_be_mj[:3, :3])) < 1e-12

        t_cam_mj = np.eye(4)
        t_cam_mj[:3, :3] = data.cam_xmat[cam_cid].reshape(3, 3)
        t_cam_mj[:3, 3] = data.cam_xpos[cam_cid]
        t_bc_mj = t_bw @ t_cam_mj
        t_bc_np = kin.wrist_camera_pose(q)
        assert np.max(np.abs(t_bc_np[:3, 3] - t_bc_mj[:3, 3])) < 1e-12
        assert np.max(np.abs(t_bc_np[:3, :3] - t_bc_mj[:3, :3])) < 1e-12

        jacp = np.zeros((3, model.nv))
        jacr = np.zeros((3, model.nv))
        mujoco.mj_jacSite(model, data, jacp, jacr, ee_sid)
        j_mj = np.vstack([jacp[:, d_adrs], jacr[:, d_adrs]])
        j_np = kin.jacobian(q)
        assert np.max(np.abs(j_np - j_mj)) < 1e-12


def test_lekiwi_fk_cameras_and_jacobian_match_mujoco():
    mujoco = pytest.importorskip("mujoco")
    xml_path = WORLD / "robots/lekiwi/mujoco/lekiwi_full/model.xml"
    model = mujoco.MjModel.from_xml_path(str(xml_path))
    data = mujoco.MjData(model)
    kin = LeKiwiArmKinematics()

    base_bid = model.body("lekiwi_full").id
    arm_base_bid = model.body("arm_base").id
    ee_sid = model.site("arm_gripper_frame_site").id
    wrist_cid = model.camera("wrist_camera").id
    front_cid = model.camera("front_camera").id
    q_adrs = [model.jnt_qposadr[model.joint(n).id] for n in kin.JOINT_NAMES]
    d_adrs = [model.jnt_dofadr[model.joint(n).id] for n in kin.JOINT_NAMES]

    rng = np.random.default_rng(77)
    configs = [np.zeros(5)] + [rng.uniform(kin.LIMITS_RAD[:, 0], kin.LIMITS_RAD[:, 1]) for _ in range(5)]
    for q in configs:
        for adr, val in zip(q_adrs, q):
            data.qpos[adr] = val
        mujoco.mj_forward(model, data)

        t_wb = np.eye(4)
        t_wb[:3, :3] = data.xmat[base_bid].reshape(3, 3)
        t_wb[:3, 3] = data.xpos[base_bid]
        t_bw = invert_transform(t_wb)

        t_ee_mj = np.eye(4)
        t_ee_mj[:3, :3] = data.site_xmat[ee_sid].reshape(3, 3)
        t_ee_mj[:3, 3] = data.site_xpos[ee_sid]
        t_be_mj = t_bw @ t_ee_mj

        t_be_np = kin.fk(q, frame="base")
        assert np.max(np.abs(t_be_np[:3, 3] - t_be_mj[:3, 3])) < 1e-12
        assert np.max(np.abs(t_be_np[:3, :3] - t_be_mj[:3, :3])) < 1e-12

        # arm_base frame check
        t_wa = np.eye(4)
        t_wa[:3, :3] = data.xmat[arm_base_bid].reshape(3, 3)
        t_wa[:3, 3] = data.xpos[arm_base_bid]
        t_ae_mj = invert_transform(t_wa) @ t_ee_mj
        assert np.max(np.abs(kin.fk(q, frame="arm_base") - t_ae_mj)) < 1e-12

        # front & wrist cameras
        for cid, pose_np in (
            (wrist_cid, kin.wrist_camera_pose(q, frame="base")),
            (front_cid, kin.front_camera_pose(frame="base")),
        ):
            t_cam_mj = np.eye(4)
            t_cam_mj[:3, :3] = data.cam_xmat[cid].reshape(3, 3)
            t_cam_mj[:3, 3] = data.cam_xpos[cid]
            t_bc_mj = t_bw @ t_cam_mj
            assert np.max(np.abs(pose_np[:3, 3] - t_bc_mj[:3, 3])) < 1e-12
            assert np.max(np.abs(pose_np[:3, :3] - t_bc_mj[:3, :3])) < 1e-12

        jacp = np.zeros((3, model.nv))
        jacr = np.zeros((3, model.nv))
        mujoco.mj_jacSite(model, data, jacp, jacr, ee_sid)
        j_mj = np.vstack([jacp[:, d_adrs], jacr[:, d_adrs]])
        assert np.max(np.abs(kin.jacobian(q, frame="base") - j_mj)) < 1e-12


# ---------------------------------------------------------------------------
# 3. DLS IK, Delta IK, Rejections, & Reachability Mask
# ---------------------------------------------------------------------------
def test_ik_roundtrip_and_rejections():
    so101 = arm_kinematics_for("arm-lerobot-so101")
    lekiwi = arm_kinematics_for(["arm_shoulder_pan", "arm_shoulder_lift"])
    assert isinstance(so101, SO101Kinematics)
    assert isinstance(lekiwi, LeKiwiArmKinematics)

    q_init = np.array([0.0, -1.2, 0.6, 1.5, 0.0])
    # Known workbench targets in base frame (snack, basket clearance)
    for target in ([0.20, 0.09, 0.009], [0.29, -0.10, 0.09]):
        res = solve_ik(so101, target, q_init)
        assert res["ok"] is True, res
        assert res["error_m"] < 0.005
        assert res["sigma_min"] >= 1e-3
        assert so101.in_limits(res["q_rad"])
        fk_pos = so101.fk(res["q_rad"])[:3, 3]
        assert np.linalg.norm(fk_pos - np.asarray(target)) < 0.005

    # Delta IK
    dres = solve_arm_delta(so101, 0.0, 0.0, 0.02, q_init)
    assert dres["ok"] is True
    assert dres["error_m"] < 0.005

    # Out-of-workspace envelope rejection
    far = solve_arm_pose(so101, 1.5, 0.0, 0.2, q_init)
    assert far["ok"] is False
    assert far["reason"] == "outside_workspace_envelope"

    # Unreachable tolerance rejection (beyond exact physical link reach while inside relaxed envelope)
    edge = solve_ik(so101, [0.50, 0.0, 0.06], q_init, envelope_m={"max_reach_m": 0.6})
    assert edge["ok"] is False
    assert edge["reason"] in ("unreachable_tolerance", "near_singularity")

    # Near-singularity rejection via strict min_sigma threshold
    sing = solve_ik(so101, [0.20, 0.09, 0.009], q_init, min_sigma=0.5)
    assert sing["ok"] is False
    assert sing["reason"] == "near_singularity"

    # LeKiwi IK roundtrip
    q_lk = np.array([0.1, -0.9, 0.7, 1.1, 0.0])
    p_lk = lekiwi.fk(q_lk, frame="base")[:3, 3] + np.array([0.02, -0.02, 0.01])
    lk_res = solve_delta_ik(lekiwi, [0.02, -0.02, 0.01], q_lk, frame="base")
    assert lk_res["ok"] is True
    assert np.linalg.norm(lekiwi.fk(lk_res["q_rad"], frame="base")[:3, 3] - p_lk) < 0.005


def test_pinhole_deprojection_and_reachability_mask_zero_leak():
    wb = from_tabletop_workbench_config()
    assert wb["frame"] == "base"
    assert "world" not in wb and "table_height_m" not in wb
    t_base_top = np.asarray(wb["transform_base_from_camera"], dtype=np.float64)
    assert np.allclose(t_base_top[:3, :3], np.eye(3), atol=1e-12)
    assert np.allclose(t_base_top[:3, 3], [0.22, 0.0, 0.70], atol=1e-12)

    # Roundtrip projection -> deprojection in both opengl and ros_optical conventions
    fx, fy, cx, cy = pinhole_intrinsics_from_fovy(640, 480, 55.0)
    assert cx == pytest.approx(319.5)
    assert cy == pytest.approx(239.5)

    p_base = np.array([0.20, 0.09, 0.025, 1.0])
    p_gl = invert_transform(t_base_top) @ p_base
    d = -p_gl[2]
    u = cx + fx * p_gl[0] / d
    v = cy - fy * p_gl[1] / d

    deproj_gl = pinhole_deproject_pixel(
        u, v, d, width=640, height=480, fovy_deg=55.0, T_base_from_camera=t_base_top, convention="opengl", camera="camera:top"
    )
    assert deproj_gl["ok"] is True and deproj_gl["valid"] is True and deproj_gl["frame"] == "base"
    assert np.linalg.norm([deproj_gl["x_base"] - 0.20, deproj_gl["y_base"] - 0.09, deproj_gl["z_base"] - 0.025]) < 1e-9

    # ROS optical convention equivalent transform
    t_base_ros = t_base_top @ ros_optical_to_opengl_transform()
    deproj_ros = pinhole_deproject_pixel(
        u, v, d, width=640, height=480, fovy_deg=55.0, T_base_from_camera=t_base_ros, convention="ros_optical", camera="camera:top"
    )
    assert deproj_ros["valid"] is True
    assert np.allclose(
        [deproj_ros["x_base"], deproj_ros["y_base"], deproj_ros["z_base"]],
        [deproj_gl["x_base"], deproj_gl["y_base"], deproj_gl["z_base"]],
        atol=1e-9,
    )

    # Rejection cases
    assert pinhole_deproject_pixel(-1, 240, 0.7, width=640, height=480, fovy_deg=55.0)["valid"] is False
    assert pinhole_deproject_pixel(640, 240, 0.7, width=640, height=480, fovy_deg=55.0)["valid"] is False
    assert pinhole_deproject_pixel(320, 240, 0.0, width=640, height=480, fovy_deg=55.0)["valid"] is False
    assert pinhole_deproject_pixel(320, 240, float("nan"), width=640, height=480, fovy_deg=55.0)["valid"] is False
    assert pinhole_deproject_pixel(320, 240, 66.1, width=640, height=480, fovy_deg=55.0)["valid"] is False

    # Reachability mask deterministic check
    so101 = SO101Kinematics()
    m1 = fk_reachability_mask(so101, t_base_top, width=640, height=480, fovy_deg=55.0, camera="camera:top")
    m2 = fk_reachability_mask(so101, t_base_top, width=640, height=480, fovy_deg=55.0, camera="camera:top")
    assert m1 == m2
    assert m1["frame"] == "base"
    assert len(m1["reachable_cells"]) > 10
    assert m1["pixel_bounds"] is not None


# ---------------------------------------------------------------------------
# 4. Live MuJoCo Depth Deprojection < 5 mm & Workspace Calibration Schema
# ---------------------------------------------------------------------------
@pytest.mark.skipif(
    __import__("os").environ.get("MUJOCO_GL") == "disable",
    reason="rendering disabled explicitly",
)
def test_tabletop_mujoco_depth_deprojection_under_5mm(tmp_path):
    mujoco = pytest.importorskip("mujoco")
    from nerv.world.rendering import configure_software_egl

    configure_software_egl()
    build = _load_workbench_generator()
    xml_path = tmp_path / "pick-place.xml"
    meta = build("pick-place", xml_path, replacements={"snack": "snack_rigid"})
    model = mujoco.MjModel.from_xml_path(str(xml_path))
    data = mujoco.MjData(model)
    mujoco.mj_forward(model, data)

    wb = from_tabletop_workbench_config()
    t_base_top = np.asarray(wb["transform_base_from_camera"], dtype=np.float64)
    w, h = 640, 480
    fx, fy, cx, cy = pinhole_intrinsics_from_fovy(w, h, wb["fovy_deg"])

    with mujoco.Renderer(model, h, w) as renderer:
        renderer.update_scene(data, camera="top")
        renderer.enable_depth_rendering()
        try:
            depth = renderer.render().copy()
        finally:
            renderer.disable_depth_rendering()

    # Check table interior pixel (500, 380): table surface is z_base = 0.0
    d_table = float(depth[380, 500])
    res_table = pinhole_deproject_pixel(
        500, 380, d_table, width=w, height=h, fovy_deg=wb["fovy_deg"], T_base_from_camera=t_base_top, camera="camera:top"
    )
    assert res_table["valid"] is True
    assert abs(res_table["z_base"] - 0.0) < 0.002

    # Check snack top surface in base frame
    snack = meta["objects"][0]
    snack_xy = snack["xy"]
    snack_top_z_base = snack["size_m"][2] + meta["validation"]["surface_tolerance_m"]
    p_top_gl = invert_transform(t_base_top) @ np.array([snack_xy[0], snack_xy[1], snack_top_z_base, 1.0])
    ui = int(round(cx + fx * p_top_gl[0] / (-p_top_gl[2])))
    vi = int(round(cy - fy * p_top_gl[1] / (-p_top_gl[2])))
    d_snack = float(depth[vi, ui])
    res_snack = pinhole_deproject_pixel(
        ui, vi, d_snack, width=w, height=h, fovy_deg=wb["fovy_deg"], T_base_from_camera=t_base_top, camera="camera:top"
    )
    assert res_snack["valid"] is True
    err_3d = math.dist(
        [res_snack["x_base"], res_snack["y_base"], res_snack["z_base"]],
        [snack_xy[0], snack_xy[1], snack_top_z_base],
    )
    assert err_3d < 0.005, f"expected < 5 mm error, got {err_3d * 1000:.2f} mm"
    assert "world" not in res_snack and "cam_xpos" not in res_snack


def test_robot_calibration_schema_and_wrist_fk(tmp_path):
    # Sim wrist calibration
    q_zero = np.zeros(5)
    t_wrist, optics = camera_transform_base_from_camera("camera:wrist", q_rad=q_zero, robot="arm-lerobot-so101")
    assert optics["frame"] == "base" and optics["mount"] == "wrist_link"
    assert np.allclose(t_wrist, T_base_from_wrist(q_zero))
    with pytest.raises(ValueError, match="q_rad"):
        camera_transform_base_from_camera("camera:wrist")

    # Hardware calibration file roundtrip (fixed + wrist_link)
    cal_path = tmp_path / ".robot_calibration.json"
    cal_payload = {
        "schema_version": 1,
        "frame": "base",
        "cameras": {
            "camera:top": {
                "mount": "fixed",
                "convention": "ros_optical",
                "width": 640,
                "height": 480,
                "fx": 605.0,
                "fy": 605.0,
                "cx": 319.5,
                "cy": 239.5,
                "transform_base_from_camera": np.eye(4).tolist(),
            },
            "camera:wrist": {
                "mount": "wrist_link",
                "convention": "ros_optical",
                "width": 640,
                "height": 480,
                "fovy_deg": 60.0,
                "transform_ee_from_camera": np.eye(4).tolist(),
            },
        },
    }
    cal_path.write_text(json.dumps(cal_payload), encoding="utf-8")
    loaded = load_robot_calibration(cal_path)
    assert loaded["frame"] == "base"
    t_cal_top, opt_top = camera_transform_base_from_camera("camera:top", calibration=cal_path)
    assert np.allclose(t_cal_top, np.eye(4))
    assert opt_top["convention"] == "ros_optical"

    t_cal_wrist, _ = camera_transform_base_from_camera("camera:wrist", q_rad=q_zero, calibration=cal_path)
    assert np.allclose(t_cal_wrist, SO101Kinematics().fk(q_zero))

    # Reject non-base frame, world-frame leakage, bad SE(3)
    with pytest.raises(ValueError, match="base"):
        validate_robot_calibration({**cal_payload, "frame": "world"})
    with pytest.raises(ValueError, match="forbidden world-frame"):
        validate_robot_calibration({**cal_payload, "table_height_m": 0.7})
    bad_rot = np.eye(4)
    bad_rot[0, 0] = 2.0
    bad_cal = json.loads(json.dumps(cal_payload))
    bad_cal["cameras"]["camera:top"]["transform_base_from_camera"] = bad_rot.tolist()
    with pytest.raises(ValueError, match="orthonormal"):
        validate_robot_calibration(bad_cal)

    # M2A-H1: Reject boolean coercion (bool & np.bool_) on schema_version and optical scalars
    for bad_bool in (True, np.bool_(True)):
        with pytest.raises(ValueError, match="schema_version"):
            validate_robot_calibration({**cal_payload, "schema_version": bad_bool})
    for bad_field in ("fx", "fy", "cx", "cy"):
        for bad_bool in (True, False, np.bool_(True), np.bool_(False)):
            bad_opt = json.loads(json.dumps(cal_payload))
            bad_opt["cameras"]["camera:top"][bad_field] = bad_bool
            with pytest.raises(ValueError, match="not bool"):
                validate_robot_calibration(bad_opt)
    for bad_bool in (True, np.bool_(True)):
        bad_fov = json.loads(json.dumps(cal_payload))
        bad_fov["cameras"]["camera:wrist"]["fovy_deg"] = bad_bool
        with pytest.raises(ValueError, match="not bool"):
            validate_robot_calibration(bad_fov)
        bad_dim = json.loads(json.dumps(cal_payload))
        bad_dim["cameras"]["camera:top"]["width"] = bad_bool
        with pytest.raises(ValueError, match="width and height"):
            validate_robot_calibration(bad_dim)


def test_m2a_h1_kinematics_rejects_bool_and_non_numeric_without_raising():
    for bad_val in ("bad", None, True, False, np.bool_(True), np.bool_(False)):
        res = pinhole_deproject_pixel(bad_val, 240, 0.7, width=640, height=480, fovy_deg=55.0)
        assert res["ok"] is False and res["valid"] is False and res["frame"] == "base"
        res_d = pinhole_deproject_pixel(320, 240, bad_val, width=640, height=480, fovy_deg=55.0)
        assert res_d["ok"] is False and res_d["valid"] is False and res_d["frame"] == "base"

    for bad_dim in (True, False, np.bool_(True), np.bool_(False), None, "bad", float("inf"), float("-inf"), float("nan")):
        res_w = pinhole_deproject_pixel(320, 240, 0.7, width=bad_dim, height=480, fovy_deg=55.0)
        assert res_w["ok"] is False and res_w["valid"] is False and res_w["frame"] == "base"
        res_h = pinhole_deproject_pixel(320, 240, 0.7, width=640, height=bad_dim, fovy_deg=55.0)
        assert res_h["ok"] is False and res_h["valid"] is False and res_h["frame"] == "base"
        res_fov = pinhole_deproject_pixel(320, 240, 0.7, width=640, height=480, fovy_deg=bad_dim)
        assert res_fov["ok"] is False and res_fov["valid"] is False and res_fov["frame"] == "base"

    for bad_scalar in (np.bool_(True), np.bool_(False)):
        res_fx = pinhole_deproject_pixel(320, 240, 0.7, width=640, height=480, fx=bad_scalar, fy=500.0)
        assert res_fx["ok"] is False and res_fx["valid"] is False
        res_cx = pinhole_deproject_pixel(320, 240, 0.7, width=640, height=480, fovy_deg=55.0, cx=bad_scalar)
        assert res_cx["ok"] is False and res_cx["valid"] is False

    for bad_bool in (True, np.bool_(True)):
        with pytest.raises(ValueError, match="not bool"):
            pinhole_intrinsics_from_fovy(bad_bool, 480, 55.0)
        with pytest.raises(ValueError, match="not bool"):
            pinhole_intrinsics_from_fovy(640, 480, bad_bool)

    so101 = SO101Kinematics()
    for bad_grid in (0, -1, 65, True, np.bool_(True), 16.5):
        with pytest.raises(ValueError):
            fk_reachability_mask(so101, np.eye(4), width=640, height=480, fovy_deg=55.0, grid_rows=bad_grid, grid_cols=16)
        with pytest.raises(ValueError):
            fk_reachability_mask(so101, np.eye(4), width=640, height=480, fovy_deg=55.0, grid_rows=16, grid_cols=bad_grid)


def test_sdk_has_zero_nerv_or_mujoco_imports():
    import ast

    sdk_root = ROOT / "packages" / "nerv-runtime-sdk" / "src"
    for py_file in sdk_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("nerv.") and alias.name != "nerv"
                    assert not alias.name.startswith("mujoco")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("nerv.") and mod != "nerv"
                assert not mod.startswith("mujoco")
