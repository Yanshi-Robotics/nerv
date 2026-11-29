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
    world = Registry().world("tabletop-workbench")
    shared = Path(world.assets_root) / world.supports["arm-lerobot-so101"]
    before = shared.read_bytes()
    fingerprints = set()
    counts = {}
    for object_type in ("snack_rigid", "soft_snack", "cloth"):
        directory = tmp_path / object_type
        directory.mkdir()
        request = directory / "configuration.json"
        request.write_text(json.dumps({
            "values": {"preset": "pick-place", "snack": object_type},
            "body": "arm-lerobot-so101",
        }))
        arena, receipt = build_instance(world, request)
        model = mujoco.MjModel.from_xml_path(arena)
        counts[object_type] = (model.nflex, model.nflexvert)
        assert receipt["configuration"] == {
            "preset": "pick-place", "snack": object_type, "table_size": "compact"
        }
        assert receipt["source_sha256"]
        assert receipt["scene_controls"]["scatterable_props"] == ["snack"]
        fingerprints.add(receipt["arena_sha256"])
    assert counts == {"snack_rigid": (0, 0), "soft_snack": (1, 60), "cloth": (1, 42)}
    assert len(fingerprints) == 3

    for extra_name, values, expected_scatter in (
        ("sort-snacks", {"preset": "sort-snacks", "chips": "cloth", "table_size": "large"}, ["chips", "cookies", "drink"]),
        ("hanoi-five", {"preset": "hanoi-five"}, []),
        ("empty", {"preset": "empty", "table_size": "standard"}, []),
    ):
        directory = tmp_path / extra_name
        directory.mkdir()
        request = directory / "configuration.json"
        request.write_text(json.dumps({"values": values, "body": "arm-lerobot-so101"}))
        arena, receipt = build_instance(world, request)
        model = mujoco.MjModel.from_xml_path(arena)
        assert model.nu == 6
        assert receipt["scene_controls"]["scatterable_props"] == expected_scatter

    if before is not None:
        assert shared.read_bytes() == before


def test_unknown_slots_and_types_fail_without_fallback():
    registry = Registry()
    world = registry.world("tabletop-workbench")
    for invalid in (
        {"snack": "unknown"},
        {"weather": "rain"},
        {"preset": "hanoi-five", "snack": "cloth"},
        {"preset": "empty", "snack": "cloth"},
        {"preset": "pick-place", "chips": "cloth"},
        {"preset": "unknown-preset"},
        {"table_size": "giant"},
    ):
        with pytest.raises(ValidationError):
            resolve_configuration(world.configuration, invalid)
    values = resolve_configuration(world.configuration, {"preset": "sort-snacks", "chips": "cloth"})
    assert values == {
        "preset": "sort-snacks",
        "chips": "cloth",
        "cookies": "cookie_box",
        "drink": "drink_can",
        "table_size": "compact",
    }
    hanoi_values = resolve_configuration(world.configuration, {"preset": "hanoi-five"})
    assert hanoi_values == {"preset": "hanoi-five", "table_size": "compact"}
    empty_values = resolve_configuration(world.configuration, {"preset": "empty", "table_size": "large"})
    assert empty_values == {"preset": "empty", "table_size": "large"}


def test_world_controls_rebuild_rejects_invalid_x_when_before_cancelling_or_disarming():
    import threading

    registry = Registry()
    session = SimpleNamespace(mode="sim", world="tabletop-workbench", body="arm-lerobot-so101")
    tasks = SimpleNamespace(cancel=Mock())
    store = SimpleNamespace(get=lambda _: session, set_armed=Mock())
    wc = Mock()
    wc.control_get.return_value = {"instance_id": "ep1", "revision": 0, "commands": [], "state": {}}
    hub = SimpleNamespace(
        registry=registry,
        store=store,
        tasks=tasks,
        launcher=SimpleNamespace(nodes={}),
        project_service=None,
        _node_lock=threading.RLock(),
        _control_error=lambda _s: None,
        world_client=lambda _w, _b: wc,
        recreate_world=Mock(),
    )
    with pytest.raises(ValidationError):
        WorldControls(hub).invoke("s1", "rebuild", {"preset": "hanoi-five", "snack": "cloth"})
    tasks.cancel.assert_not_called()
    store.set_armed.assert_not_called()
    hub.recreate_world.assert_not_called()


def test_live_move_prop_rigid_and_flex_settle_cleanly_and_rollback_collisions(tmp_path):
    import numpy as np
    from nerv.world.mujoco_node import WorldSim

    world = Registry().world("tabletop-workbench")

    # 1) sort-snacks: move rigid (drink) & flex (chips), randomize, and reject out-of-bounds.
    d_sort = tmp_path / "sort"
    d_sort.mkdir()
    req_sort = d_sort / "configuration.json"
    req_sort.write_text(json.dumps({"values": {"preset": "sort-snacks"}, "body": "arm-lerobot-so101"}))
    arena_sort, receipt_sort = build_instance(world, req_sort)
    sim = WorldSim(arena_sort, spawn=world.spawn)
    sim.instance_receipt = receipt_sort
    try:
        ctrl = WorldController(sim)
        desc = ctrl.describe()
        cmd_names = {c["name"] for c in desc["commands"]}
        assert {"reset", "move_prop", "randomize_props"} <= cmd_names
        assert set(desc["state"]["props"]) == {"chips", "cookies", "drink"}

        # Move rigid drink can (+3 cm, +2 cm, 0, +45 deg)
        r1 = ctrl.invoke({
            "instance_id": sim.epoch, "revision": 0, "request_id": "mv_drink",
            "command": "move_prop",
            "arguments": {"prop": "drink", "dx_cm": 3.0, "dy_cm": 2.0, "dz_cm": 0.0, "yaw_deg": 45.0},
        })
        assert r1["ok"] is True and "drink" in r1["props"]
        for _ in range(round(0.5 / sim.model.opt.timestep)):
            mujoco.mj_step(sim.model, sim.data)
        assert all(w.number == 0 for w in sim.data.warning)

        # Move compliant flex chips (+4 cm, -3 cm, +1 cm, +45 deg)
        r2 = ctrl.invoke({
            "instance_id": sim.epoch, "revision": 1, "request_id": "mv_chips",
            "command": "move_prop",
            "arguments": {"prop": "chips", "dx_cm": 4.0, "dy_cm": -3.0, "dz_cm": 1.0, "yaw_deg": 45.0},
        })
        assert r2["ok"] is True and r2["props"]["chips"]["kind"] == "flex"
        for _ in range(round(0.5 / sim.model.opt.timestep)):
            mujoco.mj_step(sim.model, sim.data)
        assert all(w.number == 0 for w in sim.data.warning)

        # Out-of-bounds move fails cleanly and preserves qpos
        qpos_before = sim.data.qpos.copy()
        with pytest.raises(ValueError, match="bounds"):
            ctrl.invoke({
                "instance_id": sim.epoch, "revision": 2, "request_id": "mv_oob",
                "command": "move_prop",
                "arguments": {"prop": "drink", "dx_cm": 25.0, "dy_cm": 25.0},
            })
        assert np.array_equal(sim.data.qpos, qpos_before)

        # Randomize props deterministically with seed
        r3 = ctrl.invoke({
            "instance_id": sim.epoch, "revision": 2, "request_id": "rand_1",
            "command": "randomize_props",
            "arguments": {"radius_cm": 4.0, "seed": 42},
        })
        assert r3["ok"] is True and set(r3["props"]) == {"chips", "cookies", "drink"}
        for _ in range(round(0.5 / sim.model.opt.timestep)):
            mujoco.mj_step(sim.model, sim.data)
        assert all(w.number == 0 for w in sim.data.warning)
    finally:
        sim.stop()

    # 2) hanoi-five: move_prop present, randomize_props absent; collision into peg triggers atomic rollback.
    d_hanoi = tmp_path / "hanoi"
    d_hanoi.mkdir()
    req_hanoi = d_hanoi / "configuration.json"
    req_hanoi.write_text(json.dumps({"values": {"preset": "hanoi-five"}, "body": "arm-lerobot-so101"}))
    arena_hanoi, receipt_hanoi = build_instance(world, req_hanoi)
    sim_h = WorldSim(arena_hanoi, spawn=world.spawn)
    sim_h.instance_receipt = receipt_hanoi
    try:
        ctrl_h = WorldController(sim_h)
        h_cmds = {c["name"] for c in ctrl_h.describe()["commands"]}
        assert "move_prop" in h_cmds and "randomize_props" not in h_cmds
        qpos_h = sim_h.data.qpos.copy()
        with pytest.raises(ValueError, match="collides"):
            ctrl_h.invoke({
                "instance_id": sim_h.epoch, "revision": 0, "request_id": "hanoi_collide",
                "command": "move_prop",
                "arguments": {"prop": "disk_4", "dx_cm": 1.2, "dy_cm": 0.0, "dz_cm": 0.0},
            })
        assert np.array_equal(sim_h.data.qpos, qpos_h)
    finally:
        sim_h.stop()

    # 3) empty: no movable props -> neither move_prop nor randomize_props exposed.
    d_empty = tmp_path / "empty"
    d_empty.mkdir()
    req_empty = d_empty / "configuration.json"
    req_empty.write_text(json.dumps({"values": {"preset": "empty"}, "body": "arm-lerobot-so101"}))
    arena_empty, receipt_empty = build_instance(world, req_empty)
    sim_e = WorldSim(arena_empty, spawn=world.spawn)
    sim_e.instance_receipt = receipt_empty
    try:
        e_cmds = {c["name"] for c in WorldController(sim_e).describe()["commands"]}
        assert "move_prop" not in e_cmds and "randomize_props" not in e_cmds
    finally:
        sim_e.stop()


def test_live_move_prop_excludes_all_actuated_robots_in_multi_robot_scene(tmp_path):
    from nerv.world.mujoco_node import WorldSim

    xml = tmp_path / "two_robots_and_parcel.xml"
    xml.write_text(
        """<mujoco model="multi_robot_prop_guard">
  <worldbody>
    <geom name="floor" type="plane" size="2 2 0.1"/>
    <body name="robot_a_base" pos="0 0 0.2">
      <freejoint name="robot_a_free"/>
      <geom type="box" size="0.1 0.1 0.1" mass="2"/>
      <body name="robot_a_arm" pos="0 0 0.12">
        <joint name="robot_a_hinge" type="hinge" axis="0 0 1"/>
        <geom type="capsule" size="0.02 0.05" mass="0.2"/>
      </body>
    </body>
    <body name="robot_b_base" pos="1 0 0.2">
      <freejoint name="robot_b_free"/>
      <geom type="box" size="0.1 0.1 0.1" mass="2"/>
      <body name="robot_b_arm" pos="0 0 0.12">
        <joint name="robot_b_hinge" type="hinge" axis="0 0 1"/>
        <geom type="capsule" size="0.02 0.05" mass="0.2"/>
      </body>
    </body>
    <body name="parcel" pos="0.5 0.5 0.05">
      <freejoint name="parcel_free"/>
      <geom name="parcel_geom" type="box" size="0.05 0.05 0.05" mass="0.1"/>
    </body>
  </worldbody>
  <actuator>
    <position name="act_a" joint="robot_a_hinge"/>
    <position name="act_b" joint="robot_b_hinge"/>
  </actuator>
</mujoco>
""",
        encoding="utf-8",
    )
    sim = WorldSim(str(xml), root_name="robot_a_base")
    try:
        ctrl = WorldController(sim)
        desc = ctrl.describe()
        move_cmd = next(c for c in desc["commands"] if c["name"] == "move_prop")
        assert move_cmd["parameters"]["properties"]["prop"]["enum"] == ["parcel"]
    finally:
        sim.stop()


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
