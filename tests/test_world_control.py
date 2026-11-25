"""World control contract and real MJCF generation, without GPU or model calls."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import mujoco
import pytest
from jsonschema import ValidationError

from nerv.platform.registry.loader import Registry
from nerv.platform.world_controls import WorldControls
from nerv.world.configuration import build_instance, resolve_configuration
from nerv.world.control import WorldController


def test_instance_assets_use_selected_physics_and_keep_defaults(tmp_path):
    world = Registry().world("so101-pick-place")
    shared = Path(world.assets_root) / world.supports["arm-lerobot-so101"]
    before = shared.read_bytes()
    fingerprints = set()
    counts = {}
    for object_type in ("snack_rigid", "soft_snack", "cloth"):
        directory = tmp_path / object_type
        directory.mkdir()
        request = directory / "configuration.json"
        request.write_text(json.dumps({"values": {"snack": object_type}}))
        arena, receipt = build_instance(world, request)
        model = mujoco.MjModel.from_xml_path(arena)
        counts[object_type] = (model.nflex, model.nflexvert)
        assert receipt["configuration"] == {"snack": object_type}
        assert receipt["source_sha256"]
        fingerprints.add(receipt["arena_sha256"])
    assert counts == {"snack_rigid": (0, 0), "soft_snack": (1, 60), "cloth": (1, 42)}
    assert len(fingerprints) == 3
    if before is not None:
        assert shared.read_bytes() == before


def test_unknown_slots_and_types_fail_without_fallback():
    registry = Registry()
    for invalid in ({"snack": "unknown"}, {"weather": "rain"}):
        with pytest.raises(ValidationError):
            resolve_configuration(registry.world("so101-pick-place").configuration, invalid)
    with pytest.raises(ValidationError):
        resolve_configuration(registry.world("so101-hanoi-five").configuration, {"snack": "cloth"})
    values = resolve_configuration(registry.world("so101-sort-snacks").configuration, {"chips": "cloth"})
    assert values == {"chips": "cloth", "cookies": "cookie_box", "drink": "drink_can"}


def test_reset_is_revisioned_idempotent_and_instance_bound():
    sim = SimpleNamespace(epoch="current", scene_operator=None, reset=Mock(), instance_receipt={"configuration": {"snack": "cloth"}})
    controller = WorldController(sim)
    request = {"instance_id": "current", "revision": 0, "request_id": "once", "command": "reset", "arguments": {}}
    result = controller.invoke(request)
    assert controller.invoke(request) == result
    sim.reset.assert_called_once()
    assert result["revision"] == 1
    assert controller.describe()["state"]["configuration"]["snack"] == "cloth"
    for fields in ({"instance_id": "old", "request_id": "old"}, {"request_id": "stale"}, {"arguments": {"foo": 1}}):
        with pytest.raises(ValueError):
            controller.invoke({**request, **fields})
    sim.reset.assert_called_once()


def test_real_world_control_rejected_before_any_io():
    hub = SimpleNamespace(store=SimpleNamespace(get=lambda _: SimpleNamespace(mode="real", world=None)), world_client=Mock())
    with pytest.raises(ValueError, match="simulation"):
        WorldControls(hub).invoke("session", "reset", {})
    hub.world_client.assert_not_called()


def test_world_controls_resolves_shared_world_instance_and_filters_multi_robot_reset():
    from nerv.platform.hub import resolve_world_spec
    from nerv.platform.registry.schema import WorldSpec

    apt_spec = WorldSpec(name="apt", kind="sim", engine="mujoco")
    city_spec = WorldSpec(name="city-sandbox", kind="sim", engine="mujoco", command=["nerv-world-ros2"])
    registry = SimpleNamespace(worlds={"apt": apt_spec, "city-sandbox": city_spec})
    worlds = {
        "world_apt1": {"world_instance_id": "world_apt1", "world": "apt", "roster": [{"robot_instance_id": "r1"}]},
        "world_city1": {"world_instance_id": "world_city1", "world": "city-sandbox",
                        "topology_policy": {"max_robots": 1}, "roster": [{"robot_instance_id": "r2"}]},
    }
    world_client = Mock()
    world_client.control_get.side_effect = lambda: {
        "instance_id": "ep1",
        "revision": 0,
        "commands": [
            {"name": "reset", "parameters": {"type": "object", "properties": {}}},
            {"name": "set_traffic_light", "parameters": {"type": "object", "properties": {}}},
        ],
        "state": {},
    }
    sessions = {
        "s_apt": SimpleNamespace(mode="sim", world="world_apt1", world_instance_id="world_apt1", body="r1"),
        "s_city": SimpleNamespace(mode="sim", world="world_city1", world_instance_id="world_city1", body="r2"),
    }
    hub = SimpleNamespace(
        registry=registry,
        project_service=SimpleNamespace(worlds=SimpleNamespace(get=lambda wid: worlds[wid])),
        launcher=SimpleNamespace(nodes={}),
        store=SimpleNamespace(get=lambda sid: sessions[sid]),
        _control_error=lambda _s: None,
        world_client=lambda _w, _b: world_client,
    )
    assert resolve_world_spec(hub, "world_apt1") is apt_spec
    assert resolve_world_spec(hub, "world_city1") is city_spec
    assert resolve_world_spec(hub, "apt") is apt_spec

    apt_caps = WorldControls(hub).capabilities("s_apt")
    assert [c["name"] for c in apt_caps["commands"]] == ["set_traffic_light"]

    city_caps = WorldControls(hub).capabilities("s_city")
    assert [c["name"] for c in city_caps["commands"]] == ["reset", "set_traffic_light"]


def test_hub_reset_world_refuses_multi_robot_shared_world_without_cancelling(tmp_path):
    from nerv.platform.hub import Nerv
    from nerv.platform.launcher import NodeHandle
    from nerv.platform.session import SessionStore

    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    hub.launcher.nodes["shared_world:world_apt1"] = NodeHandle(
        kind="world", name="shared_world:world_apt1", url="http://127.0.0.1:9999",
        meta={"world": "world_apt1", "scene": "apt"},
    )
    hub.launcher.nodes["world:world_apt1/r1"] = NodeHandle(
        kind="world", name="world:world_apt1/r1", url="http://127.0.0.1:9999/robots/r1",
        attached=True, meta={"world": "world_apt1", "scene": "apt", "shared_owner": "shared_world:world_apt1"},
    )
    s, _ = hub.store.new("operator", "r1", "world_apt1", epoch="ep1", mode="sim")
    s.world_instance_id = "world_apt1"
    hub.store.save(s)

    wc = Mock()
    wc.base = "http://127.0.0.1:9999/robots/r1"
    wc.health.return_value = {"ok": True, "epoch": "ep1"}
    hub._worlds["world_apt1/r1"] = wc
    cancel_mock = Mock()
    hub.tasks.cancel = cancel_mock

    res = hub.reset_world(s.id)
    assert res["ok"] is False
    assert "shared multi-robot world" in res["message"].lower()
    cancel_mock.assert_not_called()
    wc.control_post.assert_not_called()
