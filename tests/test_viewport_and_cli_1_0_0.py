"""Phase 5.5 regression tests: operator viewport broadcaster, camera follow/pan, CLI policy check, perceive cache."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from nerv.platform import cli as platform_cli
from nerv.platform import server as platform_server
from nerv.platform.robot_tasks import RobotTasks
from nerv.world import rendering
from nerv.world.viewport_stream import OperatorCameraController, SharedFrameBroadcaster, operator_render_profile


def _make_fake_owner():
    class FakeView:
        def __init__(self):
            self._lock = threading.RLock()
            self.chase_body = 0
            self.data = SimpleNamespace(xpos=np.array([[1.0, 2.0, 0.8]]))
            self.spawn_extra = {"chase_back_m": 2.0, "chase_up_m": 1.0}
            self.phys = {"chase_back_m": 2.0, "chase_up_m": 1.0, "chase_min_m": 0.5, "chase_clear_m": 0.15}
            self.spawned = True

        def _base_pose(self):
            return np.array([1.0, 2.0, 0.8]), np.array([1.0, 0.0, 0.0, 0.0]), 0.5

    view = FakeView()
    owner = SimpleNamespace(
        _access=threading.Condition(),
        _changing=False,
        _readers=0,
        view=lambda rid: view,
    )
    return owner, view


def test_operator_camera_follow_orbit_pan_reset():
    owner, _ = _make_fake_owner()
    ctrl = OperatorCameraController(owner, "robot_1")

    st0 = ctrl.update({"delta_yaw": 15.0, "delta_pitch": -10.0, "instant": True})
    assert st0["follow"] is True
    assert ctrl.is_dragging() is False

    # Dragging watchdog pauses secondary PiP producers
    assert ctrl.set_dragging(True)["dragging"] is True
    assert ctrl.is_dragging() is True
    assert ctrl.set_dragging(False)["dragging"] is False

    # Panning automatically switches to Free View (follow=False)
    st_pan = ctrl.update({"pan_right_m": 0.5, "pan_forward_m": 0.25, "instant": True})
    assert st_pan["follow"] is False

    # Preset and reset restore Auto-Follow
    st_top = ctrl.update({"preset": "top"})
    assert st_top["follow"] is True
    assert st_top["pitch"] == -78.0

    st_reset = ctrl.update({"reset": True})
    assert st_reset["follow"] is True
    assert st_reset["zoom"] == 1.0


def test_operator_camera_zero_jump_right_drag_and_bounded_wheel_zoom():
    owner, view = _make_fake_owner()
    view.spawn_extra = {"chase_back_m": 2.6, "chase_up_m": 1.7}
    view.phys = {"chase_back_m": 2.6, "chase_up_m": 1.7, "chase_min_m": 0.8, "chase_clear_m": 0.15}
    ctrl = OperatorCameraController(owner, "robot_1")

    # Initialize camera, then simulate indoor wall raycast clamping displayed distance to 0.85 m
    ctrl.update({"delta_yaw": 0.0})
    ctrl._rendered_dist = 0.85
    assert ctrl._wall_avoid is True

    # Right-drag pan must preserve displayed distance (0.000m jump) instead of snapping to base_dist (3.11m)
    st_pan = ctrl.update({"pan_right_m": 0.05, "pan_forward_m": 0.0, "instant": True})
    assert st_pan["follow"] is False
    assert abs(st_pan["distance"] - 0.85) < 0.01

    # Wheel zoom out immediately grows smoothly from 0.85m and respects max bound
    st_out = ctrl.update({"zoom_factor": 1.2, "instant": True})
    assert 0.95 < st_out["distance"] < 1.15
    for _ in range(40):
        st_max = ctrl.update({"zoom_factor": 1.3, "instant": True})
    assert 13.5 <= st_max["distance"] <= 14.5

    # Wheel zoom in smoothly shrinks and respects min bound (0.45m for humanoid)
    for _ in range(40):
        st_min = ctrl.update({"zoom_factor": 0.7, "instant": True})
    assert 0.44 <= st_min["distance"] <= 0.46

    # Reset restores wall avoidance and Auto-Follow
    st_rst = ctrl.update({"reset": True})
    assert st_rst["follow"] is True and ctrl._wall_avoid is True and st_rst["zoom"] == 1.0


def test_shared_frame_broadcaster_single_producer_and_pause():
    renders = {"count": 0}
    paused = {"value": False}

    def render_fn() -> bytes:
        renders["count"] += 1
        return f"jpeg-{renders['count']}".encode()

    bc = SharedFrameBroadcaster(
        render_fn,
        target_fps=40.0,
        pause_check=lambda: paused["value"],
        name="test-broadcaster",
    )

    async def run():
        async def take_two():
            out = []
            gen = bc.stream_generator()
            try:
                async for chunk in gen:
                    out.append(chunk)
                    if len(out) >= 2:
                        break
            finally:
                await gen.aclose()
            return out

        c1, c2 = await asyncio.gather(take_two(), take_two())
        assert len(c1) == 2 and len(c2) == 2
        assert b"Content-Type: image/jpeg" in c1[0]

    asyncio.run(run())
    # Single producer rendered only a handful of frames for both concurrent clients
    assert 1 <= renders["count"] <= 25


def test_cli_check_onnx_policy_delegates_to_capable_runtime(monkeypatch, tmp_path):
    import json

    fake_py = tmp_path / "sim_python"
    fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
    runtimes_dir = tmp_path / "runtimes"
    runtimes_dir.mkdir()
    (runtimes_dir / "sim-engine.json").write_text(
        json.dumps({
            "provider": "sim-engine",
            "product": "sim-engine",
            "label": "Sim",
            "python": str(fake_py),
            "provides": ["policy:onnx-motion"],
        }),
        encoding="utf-8",
    )

    calls = []

    def fake_manage(home, op, payload, python=""):
        calls.append((str(home), op, payload, python))
        return {"state": "loaded", "revision": payload["revision"]}

    from nerv import motion_policies

    monkeypatch.setattr(motion_policies, "manage", fake_manage)
    res = platform_cli._check_onnx_policy(tmp_path, "demo-policy", "rev123")
    assert res["state"] == "loaded"
    assert calls == [(str(tmp_path), "check", {"id": "demo-policy", "revision": "rev123"}, str(fake_py))]


def test_perceive_endpoint_coalesces_and_respects_images_and_fresh(monkeypatch):
    from fastapi.testclient import TestClient

    calls = {"n": 0}
    fake_obs = SimpleNamespace(
        state={"frame_seq": 42, "held": False},
        images=[{"name": "camera:head", "png": b"\x89PNG\r\n\x1a\n"}],
    )

    monkeypatch.setattr(platform_server.nerv.store, "exists", lambda sid: sid == "s-cache-test")

    def fake_perceive(sid):
        calls["n"] += 1
        return fake_obs

    monkeypatch.setattr(platform_server.nerv, "perceive", fake_perceive)
    platform_server._perceive_cache.pop("s-cache-test", None)

    client = TestClient(platform_server.app)
    r1 = client.get("/api/perceive?session=s-cache-test&images=0")
    assert r1.status_code == 200
    assert r1.json() == {"state": {"frame_seq": 42, "held": False}, "images": []}
    assert calls["n"] == 1

    # Immediate second call reuses short cache without re-rendering cameras
    r2 = client.get("/api/perceive?session=s-cache-test&images=1")
    assert r2.status_code == 200
    assert len(r2.json()["images"]) == 1
    assert r2.json()["images"][0]["mime"] == "image/png"
    assert r2.json()["images"][0]["mimeType"] == "image/png"
    assert calls["n"] == 1

    # Explicit fresh=1 bypasses cache
    r3 = client.get("/api/perceive?session=s-cache-test&fresh=1")
    assert r3.status_code == 200
    assert calls["n"] == 2
    platform_server._perceive_cache.pop("s-cache-test", None)


def test_perceive_and_imgfile_emit_dynamic_jpeg_and_png_mime(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    png_bytes = b"\x89PNG\r\n\x1a\n"
    sess_dir = tmp_path / "sessions"
    (sess_dir / "s-mime" / "imgs").mkdir(parents=True)
    (sess_dir / "s-mime" / "imgs" / "cam.jpg").write_bytes(jpeg_bytes)
    (sess_dir / "s-mime" / "imgs" / "cam.png").write_bytes(png_bytes)

    monkeypatch.setattr(platform_server.nerv.store, "root", str(sess_dir))
    monkeypatch.setattr(platform_server.nerv.store, "exists", lambda sid: sid == "s-mime")
    fake_obs = SimpleNamespace(
        state={"frame_seq": 7, "held": False},
        images=[
            {"name": "camera:top", "data": jpeg_bytes, "mime": "image/jpeg"},
            {"name": "camera:wrist", "png": png_bytes},
        ],
    )
    monkeypatch.setattr(platform_server.nerv, "perceive", lambda _sid: fake_obs)
    platform_server._perceive_cache.pop("s-mime", None)

    client = TestClient(platform_server.app)
    r = client.get("/api/perceive?session=s-mime&fresh=1")
    assert r.status_code == 200
    imgs = r.json()["images"]
    assert len(imgs) == 2
    assert imgs[0]["mime"] == "image/jpeg" and imgs[0]["mimeType"] == "image/jpeg"
    assert imgs[1]["mime"] == "image/png" and imgs[1]["mimeType"] == "image/png"

    rj = client.get("/api/imgfile?ref=s-mime/imgs/cam.jpg")
    assert rj.status_code == 200
    assert rj.headers["content-type"].startswith("image/jpeg")
    assert rj.content == jpeg_bytes

    rp = client.get("/api/imgfile?ref=s-mime/imgs/cam.png")
    assert rp.status_code == 200
    assert rp.headers["content-type"].startswith("image/png")
    assert rp.content == png_bytes
    platform_server._perceive_cache.pop("s-mime", None)


def test_rendering_auto_fallback_to_software_when_no_drm_device(monkeypatch):
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.delenv("NERV_RENDER_MODE", raising=False)
    monkeypatch.delenv("LIBGL_ALWAYS_SOFTWARE", raising=False)
    monkeypatch.delenv("MUJOCO_EGL_DEVICE_ID", raising=False)
    monkeypatch.setattr(
        rendering,
        "_query_egl_device_extensions",
        lambda: ["EGL_MESA_device_software"],
    )
    rendering.configure_software_egl()
    assert rendering.active_gl_backend() == "software_egl"
    assert time.monotonic() > 0


def test_rendering_prefers_hardware_when_drm_present(monkeypatch):
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.delenv("NERV_RENDER_MODE", raising=False)
    monkeypatch.delenv("LIBGL_ALWAYS_SOFTWARE", raising=False)
    monkeypatch.delenv("MUJOCO_EGL_DEVICE_ID", raising=False)
    monkeypatch.setattr(
        rendering,
        "_query_egl_device_extensions",
        lambda: ["EGL_EXT_device_drm", "EGL_MESA_device_software"],
    )
    rendering.configure_software_egl()
    assert rendering.active_gl_backend() == "hardware_egl"
    with pytest.raises(KeyError):
        _ = __import__("os").environ["MUJOCO_EGL_DEVICE_ID"]


def test_rendering_prefers_discrete_cuda_gpu_over_integrated_drm(monkeypatch):
    monkeypatch.setenv("MUJOCO_GL", "egl")
    monkeypatch.delenv("NERV_RENDER_MODE", raising=False)
    monkeypatch.delenv("LIBGL_ALWAYS_SOFTWARE", raising=False)
    monkeypatch.delenv("MUJOCO_EGL_DEVICE_ID", raising=False)
    monkeypatch.setattr(
        rendering,
        "_query_egl_device_extensions",
        lambda: [
            "EGL_EXT_device_drm",
            "EGL_NV_device_cuda EGL_EXT_device_drm",
            "EGL_MESA_device_software",
        ],
    )
    rendering.configure_software_egl()
    assert rendering.active_gl_backend() == "hardware_egl"
    assert __import__("os").environ["MUJOCO_EGL_DEVICE_ID"] == "1"


def test_operator_render_profile_hd_gpu_vs_cpu():
    assert operator_render_profile("hardware_egl") == (1280, 720, 30.0, 90, 0)
    assert operator_render_profile("software_egl") == (800, 450, 15.0, 82, 2)


def test_cancel_only_if_active_skips_spurious_stop_when_idle():
    from unittest.mock import MagicMock

    robot = MagicMock()
    robot.post.return_value = {"ok": True, "running": False}
    hub = MagicMock()
    hub.store.get.return_value = SimpleNamespace(body="test-body", mode="sim")
    hub.body_client.return_value = robot
    tasks = RobotTasks(hub)

    res = tasks.cancel("sid-idle", reason="Manual control takeover", only_if_active=True)
    assert res["ok"] is True
    assert res.get("already_idle") is True
    robot.post.assert_called_once_with("/executions/status")
    hub.stop_robot.assert_not_called()


def test_cancel_only_if_active_stops_when_runtime_reports_running():
    from unittest.mock import MagicMock

    robot = MagicMock()
    robot.post.return_value = {"ok": True, "running": True}
    hub = MagicMock()
    hub.store.get.return_value = SimpleNamespace(body="test-body", mode="sim")
    hub.body_client.return_value = robot
    hub.stop_robot.return_value = {"ok": True, "stop_confirmed": True, "message": "stopped"}
    tasks = RobotTasks(hub)

    res = tasks.cancel("sid-busy", reason="Manual control takeover", only_if_active=True)
    assert res["ok"] is True
    assert res.get("already_idle") is not True
    robot.post.assert_called_once_with("/executions/status")
    hub.stop_robot.assert_called_once()


def test_installer_rebind_works_without_yaml_in_bootstrap(monkeypatch, tmp_path):
    import builtins
    import json
    from nerv import installation

    monkeypatch.setenv("NERV_HOME", str(tmp_path))
    real_import = builtins.__import__

    def no_yaml_import(name, *args, **kwargs):
        if name == "yaml":
            raise ModuleNotFoundError("No module named 'yaml'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_yaml_import)

    # Case 1: no custom bodies/ directory -> succeeds without importing yaml
    installation._rebind(
        {"sim-mujoco": {"python": "/old/py"}},
        {"sim-mujoco": {"python": "/new/py"}, "host": {"python": __import__("sys").executable}},
    )

    # Case 2: JSON-formatted body.yaml -> rebinds cleanly without yaml
    body_dir = tmp_path / "bodies" / "custom-arm"
    body_dir.mkdir(parents=True)
    body_file = body_dir / "body.yaml"
    body_file.write_text(json.dumps({"buses": {"sim": {"python": "/old/py"}}}), encoding="utf-8")
    installation._rebind(
        {"sim-mujoco": {"python": "/old/py"}},
        {"sim-mujoco": {"python": "/new/py"}, "host": {"python": __import__("sys").executable}},
    )
    updated = json.loads(body_file.read_text(encoding="utf-8"))
    assert updated["buses"]["sim"]["python"] == "/new/py"


def test_g1_skill_transition_policy_hashes_match_official_catalog():
    import json
    from pathlib import Path
    import yaml

    root = Path(__file__).resolve().parents[1]
    body = yaml.safe_load((root / "bodies/humanoid-unitree-g1/body.yaml").read_text(encoding="utf-8"))
    catalog = json.loads((root / "release/policy-catalog.json").read_text(encoding="utf-8"))
    g1_cat = next(p for p in catalog["policies"] if p["id"] == "g1-29dof-turn")
    cat_hashes = {f["path"]: f["sha256"] for f in g1_cat["files"]}
    st_hashes = body["buses"]["sim"]["settings"]["skill_transitions"]["policy_sha256"]
    for name, expected in st_hashes.items():
        assert cat_hashes[name] == expected, f"{name} mismatch between body.yaml and policy-catalog.json"


def test_rendering_prefs_gpu_tiers_and_env_override(tmp_path):
    from nerv import rendering_prefs

    discrete_16g = {
        "tier": "discrete_gpu",
        "has_gpu": True,
        "name": "RTX 5070 Ti",
        "vram_mb": 16303,
        "driver": "580.178",
        "devices": [],
    }
    integrated = {
        "tier": "integrated_gpu",
        "has_gpu": True,
        "name": "Hardware DRM GPU",
        "vram_mb": 0,
        "driver": "",
        "devices": [],
    }
    cpu_only = {
        "tier": "cpu_only",
        "has_gpu": False,
        "name": "",
        "vram_mb": 0,
        "driver": "",
        "devices": [],
    }

    assert rendering_prefs.recommended_quality("gpu", discrete_16g) == "1080p"
    assert rendering_prefs.resolve_render_profile("2k", backend="hardware_egl", gpu_info=discrete_16g)[:4] == (
        "2k", 2560, 1440, 24.0
    )
    assert rendering_prefs.resolve_render_profile("1080p", backend="hardware_egl", gpu_info=discrete_16g)[:4] == (
        "1080p", 1920, 1080, 30.0
    )
    # Integrated GPU supports up to 1080p; 2k clamps cleanly to 1080p
    assert rendering_prefs.recommended_quality("gpu", integrated) == "720p"
    assert rendering_prefs.resolve_render_profile("2k", backend="hardware_egl", gpu_info=integrated)[0] == "1080p"
    # Software CPU clamps 2k down to 720p and recommends 450p
    assert rendering_prefs.recommended_quality("cpu", cpu_only) == "450p"
    assert rendering_prefs.resolve_render_profile("2k", backend="software_egl", gpu_info=cpu_only)[0] == "720p"

    # Persistence + subprocess env overrides
    rendering_prefs.save_settings(tmp_path, {"mode": "cpu", "quality": "720p"})
    env = {"MUJOCO_EGL_DEVICE_ID": "0"}
    rendering_prefs.apply_env(env, tmp_path)
    assert env["NERV_RENDER_MODE"] == "cpu"
    assert env["NERV_VIEWPORT_QUALITY"] == "720p"
    assert env["LIBGL_ALWAYS_SOFTWARE"] == "1"
    assert "MUJOCO_EGL_DEVICE_ID" not in env

    rendering_prefs.save_settings(tmp_path, {"mode": "gpu", "quality": "2k"})
    env2 = {"LIBGL_ALWAYS_SOFTWARE": "1", "CUDA_VISIBLE_DEVICES": "-1"}
    rendering_prefs.apply_env(env2, tmp_path)
    assert env2["NERV_RENDER_MODE"] == "gpu"
    assert env2["NERV_VIEWPORT_QUALITY"] == "2k"
    assert "LIBGL_ALWAYS_SOFTWARE" not in env2
    assert "CUDA_VISIBLE_DEVICES" not in env2


def test_rendering_settings_api_roundtrip(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from nerv import paths, rendering_prefs

    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path))
    monkeypatch.setattr(
        rendering_prefs,
        "detect_gpu",
        lambda refresh=False: {
            "tier": "discrete_gpu",
            "has_gpu": True,
            "name": "Test GPU",
            "vram_mb": 12288,
            "driver": "580.0",
            "devices": [],
        },
    )
    client = TestClient(platform_server.app)
    r0 = client.get("/api/rendering/settings")
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["mode"] == "auto" and d0["resolved_quality"] == "1080p"

    r1 = client.put("/api/rendering/settings", json={"mode": "gpu", "quality": "2k"})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["mode"] == "gpu" and d1["quality"] == "2k" and d1["width"] == 2560 and d1["height"] == 1440

    r_bad = client.put("/api/rendering/settings", json={"quality": "8k"})
    assert r_bad.status_code == 400
