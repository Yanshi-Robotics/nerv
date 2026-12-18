"""Unit and integration tests for Wave 1C native JPEG passthrough & MIME preservation."""
from __future__ import annotations

import base64
import io
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
from PIL import Image

from nerv.body.families.arm import ArmBody
from nerv.body.node import detect_image_format as body_detect_image_format
from nerv.body.node import detect_image_mime as body_detect_image_mime
from nerv.brain_core.core import BrainCore
from nerv.brain_core.execution import ExecutionTurn
from nerv.nerve.body import ActionResult, Capabilities, Observation, ToolSpec
from nerv.nerve.world import BusState
from nerv.platform import observe as observe_mod
from nerv.platform.agent_gateway import AgentGateway
from nerv.platform.client import RemoteBody
from nerv.platform.gate import SafetyGate
from nerv.platform.hub import Nerv
from nerv.platform.session import SessionStore
from nerv.platform.session.store import detect_image_format as store_detect_image_format
from nerv_runtime_sdk.control import StopFlag
from nerv_runtime_sdk.node import BodyNode, build_app, detect_image_format, detect_image_mime


def _make_jpeg(size: tuple[int, int] = (8, 8), color: tuple[int, int, int] = (200, 80, 40), quality: int = 85) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _make_png(size: tuple[int, int] = (8, 8), color: tuple[int, int, int] = (20, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_detect_image_mime_and_format_reexports_and_edge_cases():
    assert body_detect_image_mime is detect_image_mime
    assert body_detect_image_format is detect_image_format
    assert store_detect_image_format is detect_image_format

    jpg = _make_jpeg()
    png = _make_png()

    assert detect_image_mime(jpg) == "image/jpeg"
    assert detect_image_mime(png) == "image/png"
    assert detect_image_mime(b"opaque-bytes", "image/jpeg; charset=binary") == "image/jpeg"
    assert detect_image_mime(b"opaque-bytes", "IMAGE/JPG") == "image/jpeg"
    assert detect_image_mime(b"opaque-bytes", "image/png") == "image/png"
    assert detect_image_mime(b"opaque-bytes", "") == "image/png"

    assert detect_image_format({"name": "cam", "data": jpg}) == (jpg, ".jpg", "image/jpeg")
    assert detect_image_format({"name": "cam", "png": png}) == (png, ".png", "image/png")
    assert detect_image_format({"name": "cam", "data": b"raw", "mimeType": "image/jpg"}) == (b"raw", ".jpg", "image/jpeg")
    assert detect_image_format({"name": "cam"}) is None
    assert detect_image_format(None) is None  # type: ignore[arg-type]

    obs_data_only = Observation({}, [{"name": "cam", "data": jpg, "mime": "image/jpeg"}])
    assert obs_data_only.image_png == jpg


def test_body_node_read_resource_and_named_frame_jpeg_passthrough():
    jpg = _make_jpeg(size=(16, 16), quality=92)
    png = _make_png(size=(16, 16))

    impl = SimpleNamespace(
        name="fixture-body",
        family="arm",
        version="1.2.0",
        held=False,
        actions=lambda: [],
        observe=lambda: ({"t": 0.1}, [("camera:top", jpg), ("camera:wrist", png)]),
        invoke=lambda name, **kw: {"ok": True},
        status=lambda: {"held": False},
        stream_jpeg=lambda: jpg,
        sensor_names=lambda: ["camera:top", "camera:wrist"],
        config_options=lambda: [],
        set_option=lambda k, v: {"ok": True},
        hold=lambda reason="operator": {"ok": True},
        release=lambda: {"ok": True},
        close=lambda: None,
    )
    node = BodyNode(impl, guidance="", stop=StopFlag(), armed=False)
    app = build_app(node, [])

    with TestClient(app) as client:
        r_top = client.get("/snapshots/camera:top")
        assert r_top.status_code == 200
        assert r_top.content == jpg  # zero recompression byte-identity

        r_wrist = client.get("/snapshots/camera:wrist")
        assert r_wrist.status_code == 200
        assert r_wrist.content.startswith(b"\xff\xd8\xff")

        mcp_res = client.post(
            "/mcp/",
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "resources/read",
                "params": {"uri": "nerv://observation"},
            },
        )
        assert mcp_res.status_code == 200
        body_text = mcp_res.text
        assert '"mimeType":"image/jpeg"' in body_text or '"mimeType": "image/jpeg"' in body_text
        assert '"mimeType":"image/png"' in body_text or '"mimeType": "image/png"' in body_text


def test_arm_body_observe_jpeg_passthrough_and_png_to_jpeg_fallback():
    jpg = _make_jpeg(quality=90)
    png = _make_png()
    bad = b"not-an-image"

    def sensor_side_effect(cam_name: str):
        if cam_name == "top":
            return jpg, "image/jpeg"
        if cam_name == "wrist":
            return png, "image/png"
        return bad, "image/png"

    bus = SimpleNamespace(
        spawn=lambda _spec: {"joint_names": ["shoulder_pan", "gripper"], "joint_limits": [(-1.0, 1.0), (0.0, 1.0)]},
        read=lambda: BusState(t=1.0, joint_pos=[0.0, 0.5], joint_vel=[0.0, 0.0]),
        sensor=sensor_side_effect,
        close=lambda: None,
    )
    spec = {
        "name": "arm-test",
        "version": "1.0",
        "actuators": {"joints": ["shoulder_pan", "gripper"], "gripper": "gripper"},
        "sensors": [
            {"name": "camera:top", "camera": "top"},
            {"name": "camera:wrist", "camera": "wrist"},
            {"name": "camera:broken", "camera": "broken"},
        ],
    }
    arm = ArmBody(spec, bus, runner=SimpleNamespace(stop=StopFlag()))
    state, images = arm.observe()

    assert len(images) == 2
    assert images[0][0] == "camera:top" and images[0][1] is jpg
    assert images[1][0] == "camera:wrist" and images[1][1].startswith(b"\xff\xd8\xff")
    assert "camera:broken" in state["sensor_errors"]


def test_remote_body_perceive_and_observe_assemble_preserve_jpeg_byte_identity(monkeypatch):
    jpg_body = _make_jpeg(color=(10, 200, 30), quality=91)
    jpg_ambient = _make_jpeg(color=(210, 10, 120), quality=93)
    png_body = _make_png()
    bmp_buf = io.BytesIO()
    Image.new("RGB", (4, 4), (40, 50, 60)).save(bmp_buf, format="BMP")
    bmp_bytes = bmp_buf.getvalue()

    fake_contents = [
        SimpleNamespace(text='{"frame_seq": 11, "cameras": ["camera:top", "camera:legacy"]}'),
        SimpleNamespace(blob=base64.b64encode(jpg_body).decode(), mimeType="image/jpeg"),
        SimpleNamespace(blob=base64.b64encode(png_body).decode(), mimeType=""),
    ]

    class FakeSession:
        async def read_resource(self, _uri):
            return SimpleNamespace(contents=fake_contents)

    def fake_run_sync(coro, _timeout):
        import asyncio
        return asyncio.run(coro)

    async def fake_with_session(_url, fn, _timeout):
        return await fn(FakeSession())

    monkeypatch.setattr("nerv.platform.client.run_sync", fake_run_sync)
    monkeypatch.setattr("nerv.platform.client.with_session", fake_with_session)

    body = RemoteBody("arm-test", "http://127.0.0.1:0")
    try:
        obs = body.perceive()
        assert len(obs.images) == 2
        assert obs.images[0]["data"] == jpg_body
        assert obs.images[0]["png"] == jpg_body
        assert obs.images[0]["mime"] == "image/jpeg"
        assert obs.images[1]["data"] == png_body
        assert obs.images[1]["mime"] == "image/png"

        world = SimpleNamespace(
            sensors=lambda: ["camera:ambient", "camera:bmp"],
            sensor=lambda name: (jpg_ambient, "image/jpeg") if name == "camera:ambient" else (bmp_bytes, "image/bmp"),
        )
        assembled = observe_mod.assemble(body, world, ["camera:ambient", "camera:bmp"])
        assert assembled is not None
        assert assembled.images[2]["name"] == "camera:ambient"
        assert assembled.images[2]["data"] == jpg_ambient
        assert assembled.images[2]["mime"] == "image/jpeg"
        assert assembled.images[3]["name"] == "camera:bmp"
        assert assembled.images[3]["data"].startswith(b"\x89PNG\r\n\x1a\n")
        assert assembled.images[3]["mime"] == "image/png"
    finally:
        body.close()


def test_execution_turn_data_only_jpeg_and_ev_perception_mime(tmp_path):
    jpg = _make_jpeg()
    store = SessionStore(str(tmp_path / "sessions"))
    session, _ = store.new("operator", "arm-test", "world-test", epoch="ep-1")
    events: list[dict] = []
    fake_body = SimpleNamespace(
        health=lambda: {"supervision_sensors": ["camera:top"]},
        perceive=lambda: Observation({"frame_seq": 5}, [{"name": "camera:top", "data": jpg, "mime": "image/jpeg"}]),
        post=Mock(return_value={"ok": True}),
    )
    turn = ExecutionTurn(store, session, None, fake_body, None, [], SafetyGate(), events.append)
    try:
        obs = turn.observe()
        assert obs is not None
        perc = next(e for e in events if e["type"] == "perception")
        assert perc["image_mime"] == "image/jpeg"
        assert perc["image_b64"] == base64.b64encode(jpg).decode()
        assert perc["images"] == [
            {
                "name": "camera:top",
                "b64": base64.b64encode(jpg).decode(),
                "mime": "image/jpeg",
                "mimeType": "image/jpeg",
            }
        ]
        loaded = store.load(session.id)
        assert loaded.messages[-1]["images"][0]["ref"].endswith(".jpg")
    finally:
        store.close()


def test_agent_gateway_and_brain_core_jpeg_and_png_compat(tmp_path, monkeypatch):
    jpg = _make_jpeg()
    png = _make_png()

    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    hub.schemes = hub.schemes
    session, _ = hub.store.new("operator", "fixture", "fixture-world", epoch="ep-1")
    session.armed = True
    hub.store.save(session)

    robot = SimpleNamespace(
        name="fixture",
        capabilities=lambda: Capabilities(
            "fixture",
            "3.2",
            robot_actions=[ToolSpec("move", "Move", {"type": "object"}, "primitive")],
            sensors=["camera:top", "camera:g1"],
            config={"external_supervision": {"validated": True, "timeout_s": 30, "max_observation_age_s": 2}},
        ),
        health=lambda: {"epoch": "ep-1", "held": False, "supervision_sensors": ["camera:top"]},
        perceive=lambda: Observation(
            {"frame_seq": 3},
            [
                {"name": "camera:top", "data": jpg, "mime": "image/jpeg"},
                {"name": "camera:g1", "png": png},
            ],
        ),
        invoke=Mock(return_value=ActionResult(True, "ok")),
        post=Mock(return_value={"ok": True, "running": False}),
    )
    monkeypatch.setattr(hub, "body_client", lambda _rid: robot)
    monkeypatch.setattr(hub, "world_client", lambda *_a: None)
    monkeypatch.setattr(hub, "_control_error", lambda _s: None)

    projects = SimpleNamespace(
        store=SimpleNamespace(root=tmp_path / "projects" / "store", list=lambda: []),
        get=lambda pid: {"id": pid, "robot": "fixture", "world": "fixture-world", "mode": "sim"},
        active_run=lambda pid: {"id": "run-1", "session_id": session.id, "brain_instance_id": "br-1"},
        require_session=lambda pid: hub.store.get(session.id),
        worlds=SimpleNamespace(
            get=lambda _wid: {"status": "ready", "generation": 1, "epoch": "w-ep", "topology_revision": 1},
            check_health=lambda: [],
        ),
    )
    gw = AgentGateway(hub, projects, tmp_path / "gw")
    core = BrainCore(hub, projects, tmp_path / "bc")
    try:
        paired = gw.create("Agent", ["p1"], ["observe", "control"])
        obs = gw.invoke(paired["token"], "observe", {"project_id": "p1"})
        assert obs["images"][0]["mimeType"] == "image/jpeg"
        assert obs["images"][0]["data"] == base64.b64encode(jpg).decode()
        assert obs["images"][1]["mimeType"] == "image/png"
        assert obs["images"][1]["data"] == base64.b64encode(png).decode()

        core.resources.save(
            {
                "project_id": "p1",
                "status": "ready",
                "mode": "sim",
                "robot_instance_id": "robot_fixture",
                "runtime_epoch": "ep-1",
                "runtime_generation": 1,
                "binding_generation": 1,
                "shared_world": False,
                "world_instance_id": "",
            }
        )
        res = core._read_resource("p1", "observe")
        assert res["images"][0]["mimeType"] == "image/jpeg"
        assert res["images"][0]["data"] == base64.b64encode(jpg).decode()
        assert res["images"][1]["mimeType"] == "image/png"
        assert res["images"][1]["data"] == base64.b64encode(png).decode()
    finally:
        core.shutdown()
        gw.shutdown()
        hub.shutdown()
