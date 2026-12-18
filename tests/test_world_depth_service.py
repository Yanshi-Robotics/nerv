"""Unit and live-subprocess tests for World Metric Depth Service and Launcher world_url IPC."""
from __future__ import annotations

import base64
import importlib.util
import io
import math
import os
from pathlib import Path
import sys
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import numpy as np
from PIL import Image
import pytest

from nerv import config, paths
from nerv.body.workspace_calibration import from_tabletop_workbench_config
from nerv.platform.launcher import Launcher, NodeHandle
from nerv.platform.registry import Registry
from nerv.platform.registry.schema import BodySpec
from nerv.world.__main__ import build_app_with_depth
from nerv.world.composition import SharedWorld
from nerv.world.shared_node import robot_app
from nerv_runtime_sdk.kinematics import invert_transform, pinhole_deproject_pixel, pinhole_intrinsics_from_fovy

ROOT = Path(__file__).resolve().parents[1]
WORLD = ROOT / "nerv-assets"


def _load_workbench_generator():
    spec = importlib.util.spec_from_file_location(
        "nerv_workbench_assets_depth",
        WORLD / "scenes/tabletop_workbench/__init__.py",
        submodule_search_locations=[str(WORLD / "scenes/tabletop_workbench")],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    from nerv_workbench_assets_depth.generate import build  # noqa: E402

    return build


# ---------------------------------------------------------------------------
# 1. WorldSim + build_app_with_depth (single-node tabletop-workbench)
# ---------------------------------------------------------------------------
@pytest.mark.skipif(os.environ.get("MUJOCO_GL") == "disable", reason="rendering disabled explicitly")
def test_world_depth_service_raw_json_errors_and_rgb_preservation(tmp_path, monkeypatch):
    mujoco = pytest.importorskip("mujoco")
    from nerv.world.mujoco_node import WorldSim

    monkeypatch.chdir(tmp_path)
    build = _load_workbench_generator()
    xml_path = tmp_path / "pick-place.xml"
    meta = build("pick-place", xml_path, replacements={"snack": "snack_rigid"})
    model = mujoco.MjModel.from_xml_path(str(xml_path))
    sim = WorldSim(
        str(xml_path),
        physics={"dt": model.opt.timestep},
        spawn={"initial_joints": meta["initial_joints"]},
    )
    try:
        app = build_app_with_depth(sim, [])
        with TestClient(app) as client:
            rgb_before_resp = client.get("/sensors/camera:top")
            assert rgb_before_resp.status_code == 200
            rgb_before = np.asarray(Image.open(io.BytesIO(rgb_before_resp.content)))
            assert rgb_before.shape == (480, 640, 3) and rgb_before.dtype == np.uint8 and rgb_before.std() > 20

            depth_resp = client.get("/sensors/camera:top/depth")
            assert depth_resp.status_code == 200
            assert depth_resp.headers["content-type"].startswith("application/octet-stream")
            assert depth_resp.headers["x-depth-encoding"] == "32FC1"
            assert depth_resp.headers["x-image-width"] == "640"
            assert depth_resp.headers["x-image-height"] == "480"
            assert float(depth_resp.headers["x-camera-fovy-deg"]) == pytest.approx(55.0)
            assert "x-timestamp-s" in depth_resp.headers
            assert len(depth_resp.content) == 480 * 640 * 4

            depth = np.frombuffer(depth_resp.content, dtype="<f4").reshape(480, 640)
            assert depth[380, 500] == pytest.approx(0.700, abs=0.002)

            # Deproject table and snack target with < 5 mm error and zero world leakage
            wb = from_tabletop_workbench_config()
            t_base_top = np.asarray(wb["transform_base_from_camera"], dtype=np.float64)
            fx, fy, cx, cy = pinhole_intrinsics_from_fovy(640, 480, float(depth_resp.headers["x-camera-fovy-deg"]))
            snack = meta["objects"][0]
            snack_xy = snack["xy"]
            snack_top_z_base = snack["size_m"][2] + meta["validation"]["surface_tolerance_m"]
            p_gl = invert_transform(t_base_top) @ np.array([snack_xy[0], snack_xy[1], snack_top_z_base, 1.0])
            ui = int(round(cx + fx * p_gl[0] / (-p_gl[2])))
            vi = int(round(cy - fy * p_gl[1] / (-p_gl[2])))
            deproj = pinhole_deproject_pixel(
                ui,
                vi,
                float(depth[vi, ui]),
                width=640,
                height=480,
                fovy_deg=float(depth_resp.headers["x-camera-fovy-deg"]),
                T_base_from_camera=t_base_top,
                camera="camera:top",
            )
            assert deproj["valid"] is True and deproj["frame"] == "base"
            assert math.dist(
                [deproj["x_base"], deproj["y_base"], deproj["z_base"]],
                [snack_xy[0], snack_xy[1], snack_top_z_base],
            ) < 0.005

            # RGB rendering must be completely unaffected after depth query
            rgb_after_resp = client.get("/sensors/camera:top")
            assert rgb_after_resp.status_code == 200
            rgb_after = np.asarray(Image.open(io.BytesIO(rgb_after_resp.content)))
            assert rgb_after.shape == (480, 640, 3) and rgb_after.dtype == np.uint8 and rgb_after.std() > 20
            assert float(np.mean(np.abs(rgb_after.astype(float) - rgb_before.astype(float)))) < 2.0

            # JSON format mode (zero world-frame fields)
            json_resp = client.get("/sensors/camera:top/depth?format=json")
            assert json_resp.status_code == 200
            jdata = json_resp.json()
            assert jdata["ok"] is True
            assert jdata["encoding"] == "32FC1"
            assert jdata["width"] == 640 and jdata["height"] == 480
            for forbidden in ("cam_xpos", "cam_xmat", "world", "table_height_m"):
                assert forbidden not in jdata
            decoded = np.frombuffer(base64.b64decode(jdata["depth_b64"]), dtype="<f4").reshape(480, 640)
            assert np.array_equal(decoded, depth)

            # Error cases
            assert client.get("/sensors/camera:missing/depth").status_code == 404
            assert client.get("/sensors/camera:top/depth?format=xml").status_code == 400
    finally:
        sim.stop()


# ---------------------------------------------------------------------------
# 2. SharedWorld + shared_node.robot_app depth mounting & _access locking
# ---------------------------------------------------------------------------
@pytest.mark.skipif(os.environ.get("MUJOCO_GL") == "disable", reason="rendering disabled explicitly")
def test_shared_world_robot_app_exposes_isolated_depth(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    arena = tmp_path / "arena.xml"
    arena.write_text(
        """<mujoco><option gravity="0 0 0"/><worldbody>
        <geom type="plane" size="10 10 .1"/>
        <body name="base" pos="0 0 1"><freejoint/><geom type="sphere" size=".2" mass="1"/>
          <camera name="eye" pos="0 0 0.3" xyaxes="1 0 0 0 1 0" fovy="60"/>
          <body name="foot" pos="0 0 -.3"><joint name="joint"/>
          <geom type="sphere" size=".1" mass="1"/></body></body></worldbody>
        <actuator><motor joint="joint"/></actuator></mujoco>""",
        encoding="utf-8",
    )
    owner = SharedWorld(
        str(arena),
        [dict(robot_instance_id=name, spawn={"x": x, "y": 0, "z": 1, "yaw": 0}) for name, x in [("A", 0), ("B", 2)]],
    )
    try:
        app = FastAPI()
        app.mount("/robots/A", robot_app(owner.endpoint("A"), owner=owner, rid="A"))
        app.mount("/robots/B", robot_app(owner.endpoint("B"), owner=owner, rid="B"))
        with TestClient(app) as client:
            resp = client.get("/robots/A/sensors/camera:eye/depth")
            assert resp.status_code == 200
            assert resp.headers["x-depth-encoding"] == "32FC1"
            w = int(resp.headers["x-image-width"])
            h = int(resp.headers["x-image-height"])
            arr = np.frombuffer(resp.content, dtype="<f4").reshape(h, w)
            assert np.isfinite(arr).all()
            assert owner._readers == 0

            # Missing camera on robot A returns 404
            assert client.get("/robots/A/sensors/camera:B_only/depth").status_code == 404

            # Topology change in progress returns 503 safely
            owner._changing = True
            try:
                assert client.get("/robots/A/sensors/camera:eye/depth").status_code == 503
            finally:
                owner._changing = False
    finally:
        owner.stop()


# ---------------------------------------------------------------------------
# 3. Launcher generic world_url IPC & _spawn PYTHONPATH inheritance
# ---------------------------------------------------------------------------
def test_launcher_ensure_runtime_passes_world_url_and_spawn_pythonpath(tmp_path, monkeypatch):
    from nerv_runtime_sdk.contracts import CONTROL_TRANSPORT, PROTOCOL_MAJOR

    monkeypatch.setattr(paths, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(paths, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(paths, "DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(paths, "node_coordination_dir", lambda: str(tmp_path / "coord"))

    launcher = Launcher(Registry(roots=[ROOT]))
    monkeypatch.setattr(launcher, "_free_port", lambda: 19511)
    captured: dict = {}

    def fake_spawn(key, kind, py, args, url, extra_env=None, **kwargs):
        captured["args"] = args
        captured["extra_env"] = dict(extra_env or {})
        cfg_idx = args.index("--configuration") + 1
        captured["config_payload"] = Path(args[cfg_idx]).read_text(encoding="utf-8")
        h = NodeHandle(
            kind=kind,
            name=key,
            url=url,
            meta={"protocol_major": PROTOCOL_MAJOR, "control_transport": CONTROL_TRANSPORT},
        )
        launcher.nodes[key] = h
        return h

    monkeypatch.setattr(launcher, "_spawn", fake_spawn)
    body = BodySpec(
        name="custom-bot",
        family="arm",
        buses={"sim": {"kind": "zmq", "provider": "builtin", "verified": True, "python": sys.executable}},
    )
    wh = NodeHandle(kind="world", name="world:demo", url="http://127.0.0.1:19505/robots/r1/", bus_url="tcp://127.0.0.1:19506")
    launcher.ensure_runtime(body, "sim", world_handle=wh, defer_prepare=True)

    import json

    cfg = json.loads(captured["config_payload"])
    assert cfg["binding"]["configuration"]["world_url"] == "http://127.0.0.1:19505/robots/r1"
    assert captured["extra_env"]["NERV_WORLD_HTTP_URL"] == "http://127.0.0.1:19505/robots/r1"

    # Without world_handle: world_url == "" and NERV_WORLD_HTTP_URL omitted
    launcher.nodes.clear()
    captured.clear()
    body_real = BodySpec(
        name="custom-bot",
        family="arm",
        buses={"real": {"kind": "serial", "provider": "builtin", "verified": True, "python": sys.executable}},
    )
    launcher.ensure_runtime(body_real, "real", defer_prepare=True)
    cfg_real = json.loads(captured["config_payload"])
    assert cfg_real["binding"]["configuration"]["world_url"] == ""
    assert "NERV_WORLD_HTTP_URL" not in captured["extra_env"]


def test_launcher_spawn_inherits_pythonpath_only_for_same_interpreter(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(paths, "DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(paths, "node_coordination_dir", lambda: str(tmp_path / "coord"))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(ROOT / "src"), str(ROOT / "packages/nerv-runtime-sdk/src")]))

    launcher = Launcher(Registry(roots=[ROOT]))
    monkeypatch.setattr("nerv.platform.runtime_management.check_interpreter", lambda _py: None)
    monkeypatch.setattr(launcher, "_wait_health", lambda h: h.meta)

    spawned_envs: list[dict[str, str]] = []

    class DummyProc:
        pid = 99999

        def poll(self):
            return None

    def fake_popen(cmd, stdout=None, stderr=None, env=None, cwd=None):
        spawned_envs.append(dict(env or {}))
        return DummyProc()

    monkeypatch.setattr("nerv.platform.launcher.subprocess.Popen", fake_popen)

    # Case 1: lease_py == sys.executable with empty extra_env -> inherits resolved PYTHONPATH
    launcher._spawn("k1", "world", sys.executable, ["-c", "pass"], "http://127.0.0.1:19512", extra_env={})
    assert str((ROOT / "src").resolve()) in spawned_envs[-1]["PYTHONPATH"]
    assert str((ROOT / "packages/nerv-runtime-sdk/src").resolve()) in spawned_envs[-1]["PYTHONPATH"]

    # Case 2: lease_py != sys.executable -> does NOT leak host PYTHONPATH
    other_py = tmp_path / "other_venv" / "bin" / "python"
    other_py.parent.mkdir(parents=True)
    other_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher._spawn("k2", "world", str(other_py), ["-c", "pass"], "http://127.0.0.1:19513", extra_env={})
    assert "PYTHONPATH" not in spawned_envs[-1]


# ---------------------------------------------------------------------------
# 4. Live subprocess tabletop-workbench HTTP depth + < 5 mm deprojection
# ---------------------------------------------------------------------------
@pytest.mark.skipif(os.environ.get("MUJOCO_GL") == "disable", reason="rendering disabled explicitly")
def test_live_subprocess_workbench_depth_http_and_deprojection(tmp_path, monkeypatch):
    pytest.importorskip("mujoco")
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path))
    monkeypatch.setattr(paths, "DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(paths, "CACHE_DIR", str(tmp_path / ".cache"))
    monkeypatch.setattr(paths, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(paths, "node_coordination_dir", lambda: str(tmp_path / "coord"))
    monkeypatch.setattr(config, "NODE_PORTS", os.environ.get("NERV_NODE_PORTS", "19500-19599"))

    reg = Registry(roots=[ROOT])
    world = reg.world("tabletop-workbench")
    body = reg.body("arm-lerobot-so101")
    launcher = Launcher(reg)

    try:
        wh = launcher.ensure_single_managed_world(
            world,
            body,
            wid="live-depth-test",
            rid="so101-1",
            configuration={"preset": "pick-place", "snack": "snack_rigid"},
        )
        bh = launcher.ensure_runtime(body, "sim", world=world, world_handle=wh)
        assert bh.alive()

        # Verify world_url configuration and live HTTP depth endpoint on spawned nerv.world subprocess
        cfg_file = Path(paths.CACHE_DIR) / "runtime-config" / f"{body.name}.json"
        import json

        cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert cfg_data["binding"]["configuration"]["world_url"] == wh.url.rstrip("/")

        # Wait briefly for spawned rigid snack to settle onto the tabletop (drops surface_tolerance_m = 4 mm in ~30 ms).
        settle_deadline = time.monotonic() + 5.0
        resp = None
        while time.monotonic() < settle_deadline:
            resp = httpx.get(f"{wh.url.rstrip('/')}/sensors/camera:top/depth", timeout=10.0)
            assert resp.status_code == 200
            if float(resp.headers.get("x-timestamp-s", "0")) >= 0.25:
                break
            time.sleep(0.05)
        assert resp is not None and resp.status_code == 200
        assert float(resp.headers.get("x-timestamp-s", "0")) >= 0.25
        assert resp.headers["x-depth-encoding"] == "32FC1"
        w = int(resp.headers["x-image-width"])
        h = int(resp.headers["x-image-height"])
        fovy_deg = float(resp.headers["x-camera-fovy-deg"])
        depth = np.frombuffer(resp.content, dtype="<f4").reshape(h, w)

        wb = from_tabletop_workbench_config()
        t_base_top = np.asarray(wb["transform_base_from_camera"], dtype=np.float64)
        fx, fy, cx, cy = pinhole_intrinsics_from_fovy(w, h, fovy_deg)

        # Known tabletop calibration target settled on table: snack_rigid top at [0.20, 0.09, snack_sz_z] in base frame
        # (spawned surface_tolerance_m = 0.004 m above table, then gravity settles it to z_top = snack_sz_z = 0.018 m).
        objects_data = json.loads((WORLD / "scenes/tabletop_workbench/objects.json").read_text(encoding="utf-8"))
        snack_sz_z = float(objects_data["snack_rigid"]["size_m"][2])
        wb_cfg = json.loads((WORLD / "scenes/tabletop_workbench/config.json").read_text(encoding="utf-8"))
        snack_xy = wb_cfg["presets"]["pick-place"]["objects"][0]["xy"]
        expected_z_base = snack_sz_z

        p_gl = invert_transform(t_base_top) @ np.array([snack_xy[0], snack_xy[1], expected_z_base, 1.0])
        ui = int(round(cx + fx * p_gl[0] / (-p_gl[2])))
        vi = int(round(cy - fy * p_gl[1] / (-p_gl[2])))

        deproj = pinhole_deproject_pixel(
            ui, vi, float(depth[vi, ui]), width=w, height=h, fovy_deg=fovy_deg, T_base_from_camera=t_base_top, camera="camera:top"
        )
        assert deproj["valid"] is True and deproj["frame"] == "base"
        err_m = math.dist(
            [deproj["x_base"], deproj["y_base"], deproj["z_base"]],
            [snack_xy[0], snack_xy[1], expected_z_base],
        )
        assert err_m < 0.005, f"live subprocess deprojection error {err_m * 1000:.2f} mm >= 5 mm"
        assert "world" not in deproj and "cam_xpos" not in deproj
    finally:
        launcher.stop_all()
