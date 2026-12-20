"""Wave 1 backend tests: Real World map, orchestration, single_node, spawns, quick-pair, policies, setup, CLI."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nerv import paths
from nerv.platform.control_schemes import ensure_default_scheme, resolve_robot_actions
from nerv.platform.hub import Nerv
from nerv.platform.launcher import NodeHandle
from nerv.platform.project_api import router as project_router
from nerv.platform.project_api import services, shutdown as shutdown_projects
from nerv.platform.registry import Registry
from nerv.platform.registry.schema import BodySpec, BusEndpoint, WorldSpec
from nerv.platform.session import SessionStore
from nerv.platform.spawns import resolve_spawns


# ---------------------------------------------------------------------------
# 1. Real World synthesis & bilingual descriptor metadata
# ---------------------------------------------------------------------------

def test_real_world_synthesized_in_summary_only_and_ordered_first():
    reg = Registry()
    assert "real-world" not in reg.worlds

    summary = reg.summary()
    worlds = summary["worlds"]
    assert worlds[0]["name"] == "real-world"
    assert worlds[0]["kind"] == "real"
    assert worlds[0]["label"] == "Real World"
    assert worlds[0]["label_zh"] == "真实世界"
    assert worlds[0]["engine"] == "hardware"
    assert worlds[0]["max_robots"] == 1
    assert worlds[0]["effective_max_robots"] == 1
    assert worlds[0]["single_node"] is True
    assert worlds[0]["supports_multi_robot"] is False
    assert worlds[0]["explore_ready"] is False
    assert worlds[0]["cover"] == "/worlds/real-world/cover.webp"
    assert worlds[0]["description"] and worlds[0]["description_zh"]
    assert worlds[0]["highlights"] and worlds[0]["highlights_zh"]

    real_matrix = [row for row in summary["matrix"] if row["world"] == "real-world"]
    assert len(real_matrix) == len(reg.bodies)
    # Matrix rows for real-world are prepended ahead of simulation worlds.
    assert [row["world"] for row in summary["matrix"][:len(reg.bodies)]] == ["real-world"] * len(reg.bodies)
    by_body = {row["body"]: row["ok"] for row in real_matrix}
    assert by_body["arm-lerobot-so101"] is True
    assert by_body["mobile-lekiwi"] is True
    assert by_body["mobile-manipulator-lekiwi"] is True
    assert by_body["drone-kite1"] is True
    assert by_body["humanoid-unitree-g1"] is False
    assert by_body["quadruped-unitree-go2"] is False


def test_real_world_omitted_when_no_body_has_real_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path / "home"))
    root = tmp_path / "reg"
    body_dir = root / "bodies" / "sim-only-bot"
    body_dir.mkdir(parents=True)
    body = BodySpec(
        name="sim-only-bot",
        family="arm",
        buses={"sim": BusEndpoint(kind="zmq", enabled=True), "real": BusEndpoint(kind="serial", enabled=False)},
    )
    (body_dir / "body.yaml").write_text(json.dumps(body.model_dump()))
    world_dir = root / "nerv-assets" / "demo-world"
    world_dir.mkdir(parents=True)
    (world_dir / "world.yaml").write_text(
        json.dumps({"name": "demo-world", "kind": "sim", "engine": "mujoco", "supports": {"sim-only-bot": "a.xml"}})
    )
    reg = Registry(roots=[str(root)])
    summary = reg.summary()
    assert [w["name"] for w in summary["worlds"]] == ["demo-world"]
    assert all(row["world"] != "real-world" for row in summary["matrix"])


def test_all_bodies_and_worlds_have_bilingual_metadata_and_g1_profile_sha_intact():
    reg = Registry()
    for name in (
        "arm-lerobot-so101",
        "mobile-lekiwi",
        "mobile-manipulator-lekiwi",
        "drone-kite1",
        "humanoid-unitree-g1",
        "quadruped-unitree-go2",
    ):
        body = reg.body(name)
        assert body.tagline and body.tagline_zh
        assert body.description and body.description_zh
        assert {"model", "view", "poster", "idle"} <= set(body.preview)
        assert body.actions

    components = json.loads((Path(paths.REPO_ROOT) / "release" / "components.json").read_text(encoding="utf-8"))["components"]
    assert "sim-mujoco" in components and "driver-ros2" in components
    assert "so101-sim" not in components
    public_robots = Path(paths.REPO_ROOT) / "frontend" / "public" / "robots" / "kite1"
    for fname in ("model.glb", "view.json", "poster.webp", "NOTICE.md"):
        assert (public_robots / fname).is_file(), f"Missing showroom asset: {fname}"

    # Verify G1 profile_sha256 over {actuators, locomotion, sensors} is 100% intact.
    g1_raw = yaml.safe_load((Path(paths.BODIES_DIR) / "humanoid-unitree-g1" / "body.yaml").read_text())
    expected_sha = g1_raw["buses"]["sim"]["settings"]["skill_transitions"]["profile_sha256"]
    g1_loaded = reg.body("humanoid-unitree-g1").model_dump()
    encoded = json.dumps(
        {k: g1_loaded.get(k, {}) for k in ("actuators", "locomotion", "sensors")},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    assert hashlib.sha256(encoded).hexdigest() == expected_sha

    summary_worlds = {w["name"]: w for w in reg.summary()["worlds"]}
    for retired in ("so101-hanoi-five", "so101-pick-place", "so101-sort-snacks"):
        assert retired not in summary_worlds
    for scene_name, expected_single, expected_max, expected_multi in (
        ("city-sandbox", False, 1, False),
        ("apt", False, 4, True),
        ("house", False, 4, True),
        ("tabletop-workbench", True, 1, False),
    ):
        w = summary_worlds[scene_name]
        assert w["single_node"] is expected_single
        assert w["effective_max_robots"] == expected_max
        assert w["supports_multi_robot"] is expected_multi
        assert w["cover"] == f"/worlds/{scene_name}/cover.webp"
        assert w["description"] and w["description_zh"]
        assert w["highlights"] and w["highlights_zh"]
        assert w["controls_summary"]
    assert summary_worlds["real-world"]["controls_summary"]


# ---------------------------------------------------------------------------
# 2. Pure-Python Spawns with mujoco explicitly blocked
# ---------------------------------------------------------------------------

def test_pure_python_spawns_work_with_mujoco_blocked_and_rank_unoccupied(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "mujoco", None)
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path / "home"))
    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    app = FastAPI()
    app.include_router(project_router(lambda: hub))
    try:
        with TestClient(app) as client:
            apt_resp = client.get("/api/worlds/apt/spawns", params={"robot": "humanoid-unitree-g1"})
            assert apt_resp.status_code == 200
            apt_data = apt_resp.json()
            assert apt_data["world"] == "apt"
            assert apt_data["robot"] == "humanoid-unitree-g1"
            assert len(apt_data["presets"]) >= 2
            assert apt_data["presets"][0]["spawn"]["pos"][2] == pytest.approx(0.8)
            assert all(p["occupied"] is False for p in apt_data["presets"])

            house_resp = client.get("/api/worlds/house/spawns", params={"robot": "humanoid-unitree-g1"})
            assert house_resp.status_code == 200
            assert house_resp.json()["presets"][0]["id"] == "home"

            city_resp = client.get("/api/worlds/city-sandbox/spawns", params={"robot": "mobile-lekiwi"})
            assert city_resp.status_code == 200
            city_presets = city_resp.json()["presets"]
            assert city_presets[0]["spawn"]["pos"] == [0.6, -1.5, 0.0]

            tabletop_resp = client.get("/api/worlds/tabletop-workbench/spawns", params={"robot": "arm-lerobot-so101"})
            assert tabletop_resp.status_code == 200
            assert tabletop_resp.json()["presets"][0]["spawn"]["pos"] == [0.0, 0.0, 0.0]

            # Occupy the first preset on a world instance and confirm ranking puts unoccupied first.
            projects, _ = services(hub)
            world = projects.worlds.create("apt", "humanoid-unitree-g1")
            first_pos = apt_data["presets"][0]["spawn"]["pos"]
            world["roster"] = [
                {
                    "robot_instance_id": "robot_occ",
                    "project_id": "p_occ",
                    "spawn": {"x": first_pos[0], "y": first_pos[1], "z": first_pos[2], "yaw": 0.0},
                }
            ]
            projects.worlds.save(world)

            ranked = client.get(
                "/api/worlds/apt/spawns",
                params={"robot": "humanoid-unitree-g1", "world_instance_id": world["world_instance_id"]},
            ).json()
            assert ranked["presets"][0]["occupied"] is False
            assert any(p["id"] == apt_data["presets"][0]["id"] and p["occupied"] is True for p in ranked["presets"])
            # Unoccupied always precede occupied.
            occ_flags = [p["occupied"] for p in ranked["presets"]]
            assert occ_flags == sorted(occ_flags)
    finally:
        shutdown_projects(hub)


# ---------------------------------------------------------------------------
# 3. Offline Actions & Auto-Default Control Schemes
# ---------------------------------------------------------------------------

def test_robot_actions_precedence_and_default_scheme_inference(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path / "home"))
    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    # Disable provider manage subprocess fallback for deterministic descriptor test.
    monkeypatch.setattr("nerv.platform.control_schemes._provider_scheme_actions", lambda *_a, **_kw: [])

    so_sim = resolve_robot_actions(hub, "arm-lerobot-so101", "sim")
    assert so_sim["source"] == "descriptor"
    assert [a["name"] for a in so_sim["actions"]] == [
        "move_joints",
        "nudge",
        "set_gripper",
        "move_pose",
        "move_delta",
        "stream_joints",
        "stream_pose",
    ]

    so_real = resolve_robot_actions(hub, "arm-lerobot-so101", "real")
    assert [a["name"] for a in so_real["actions"]] == [
        "move_joints",
        "nudge_joints",
        "set_gripper",
        "move_pose",
        "move_delta",
        "snack_into_box",
    ]

    g1_sim = resolve_robot_actions(hub, "humanoid-unitree-g1", "sim")
    assert [a["name"] for a in g1_sim["actions"]] == ["move_forward", "turn_left", "turn_right", "stream_velocity"]
    assert all(a["kind"] == "skill" for a in g1_sim["actions"])

    # Default scheme picks external_vlm for primitives, external_skills for skills-only, and reuses idempotently.
    s_so = ensure_default_scheme(hub, "arm-lerobot-so101", "sim")
    assert s_so is not None and s_so.template == "external_vlm"
    assert s_so.actions == [
        "move_joints",
        "nudge",
        "set_gripper",
        "move_pose",
        "move_delta",
        "stream_joints",
        "stream_pose",
    ]
    assert ensure_default_scheme(hub, "arm-lerobot-so101", "sim").id == s_so.id

    s_g1 = ensure_default_scheme(hub, "humanoid-unitree-g1", "sim")
    assert s_g1 is not None and s_g1.template == "external_skills"
    assert s_g1.actions == ["move_forward", "turn_left", "turn_right", "stream_velocity"]

    # Provider fallback takes precedence over descriptor.
    monkeypatch.setattr(
        "nerv.platform.control_schemes._provider_scheme_actions",
        lambda *_a, **_kw: [{"name": "drive_velocity", "kind": "primitive", "description": "from provider"}],
    )
    prov = resolve_robot_actions(hub, "mobile-lekiwi", "sim")
    assert prov["source"] == "provider"
    assert [a["name"] for a in prov["actions"]] == ["drive_velocity"]

    # Live trusted runtime takes precedence over provider and descriptor; untrusted is ignored.
    handle = NodeHandle(
        kind="body",
        name="body:robot_live",
        url="http://127.0.0.1:9991",
        attached=True,
        meta={"robot_profile": "mobile-lekiwi", "mode": "sim"},
    )
    hub.launcher.nodes["body:robot_live"] = handle
    fake_client = Mock()
    fake_client.trust_decision.return_value = SimpleNamespace(state="untrusted")
    monkeypatch.setattr(hub, "body_client", lambda name: fake_client if name == "robot_live" else None)
    assert resolve_robot_actions(hub, "mobile-lekiwi", "sim")["source"] == "provider"

    fake_client.trust_decision.return_value = SimpleNamespace(state="trusted")
    fake_client.capabilities.return_value = SimpleNamespace(
        operations=[
            SimpleNamespace(name="drive_velocity", kind="primitive", description="live", parameters={}),
            SimpleNamespace(name="read_state", kind="read", description="ignored", parameters={}),
        ]
    )
    live = resolve_robot_actions(hub, "mobile-lekiwi", "sim")
    assert live["source"] == "live"
    assert [a["name"] for a in live["actions"]] == ["drive_velocity"]


# ---------------------------------------------------------------------------
# 4. Orchestration Fixture (inert launcher + mock clients, real BrainCore & HTTP API)
# ---------------------------------------------------------------------------

def _make_orchestration_env(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("nerv.platform.control_schemes._provider_scheme_actions", lambda *_a, **_kw: [])
    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    # Mark G1 policy ready in-memory so apt tests exercise orchestration cleanly.
    if "humanoid-unitree-g1" in hub.registry.bodies:
        hub.registry.bodies["humanoid-unitree-g1"].policy_error = ""

    epoch_seq = {"n": 0}
    calls = {"shared_world": [], "single_world": [], "topology": [], "runtime": []}
    world_clients = {}
    body_clients = {}

    def _next_epoch(prefix):
        epoch_seq["n"] += 1
        return f"{prefix}_ep_{epoch_seq['n']}"

    def fake_ensure_shared_world(spec, body, request):
        wid = request["world_instance_id"]
        calls["shared_world"].append((spec.name, wid))
        ep = _next_epoch("sw")
        h = NodeHandle(
            kind="world",
            name=f"shared_world:{wid}",
            url=f"http://127.0.0.1:{9100 + epoch_seq['n']}",
            attached=True,
            meta={"epoch": ep, "world": wid, "scene": spec.name, "configuration": {"world": spec.name}},
        )
        hub.launcher.nodes[h.name] = h
        for slot in request["roster"]:
            rid = slot["robot_instance_id"]
            alias = f"world:{wid}/{rid}"
            hub.launcher.nodes[alias] = NodeHandle(
                kind="world",
                name=alias,
                url=h.url + "/robots/" + rid,
                bus_url="tcp://127.0.0.1:9999",
                attached=True,
                meta={**h.meta, "shared_owner": h.name, "scene": spec.name},
            )
        return h

    def fake_ensure_single_world(spec, body, wid, rid, configuration=None):
        calls["single_world"].append((spec.name, wid, rid, dict(configuration or {})))
        ep = _next_epoch("sn")
        url = f"http://127.0.0.1:{9200 + epoch_seq['n']}"
        bus = f"tcp://127.0.0.1:{9300 + epoch_seq['n']}"
        owner_key = f"shared_world:{wid}"
        alias_key = f"world:{wid}/{rid}"
        h = NodeHandle(
            kind="world",
            name=owner_key,
            url=url,
            bus_url=bus,
            attached=True,
            meta={
                "epoch": ep,
                "world": spec.name,
                "scene": spec.name,
                "world_instance_id": wid,
                "body": body.name,
                "single_node": True,
                "robot_instance_id": rid,
                "configuration": {"configuration": dict(configuration or {})},
            },
        )
        hub.launcher.nodes[owner_key] = h
        hub.launcher.nodes[alias_key] = NodeHandle(
            kind="world",
            name=alias_key,
            url=url,
            bus_url=bus,
            attached=True,
            meta={
                **h.meta,
                "world": wid,
                "scene": spec.name,
                "body": rid,
                "robot_profile": body.name,
                "shared_owner": owner_key,
                "single_node_alias": True,
            },
        )
        return h

    def fake_change_shared_world(world, *, add=None, remove=None):
        wid = world["world_instance_id"]
        calls["topology"].append((wid, add, remove))
        owner = hub.launcher.nodes[f"shared_world:{wid}"]
        rev = world.get("topology_revision", 1) + 1
        if add is not None:
            rid = add["robot_instance_id"]
            alias = f"world:{wid}/{rid}"
            hub.launcher.nodes[alias] = NodeHandle(
                kind="world",
                name=alias,
                url=owner.url + "/robots/" + rid,
                bus_url="tcp://127.0.0.1:9998",
                attached=True,
                meta={**owner.meta, "shared_owner": owner.name},
            )
        elif remove is not None:
            hub.launcher.nodes.pop(f"world:{wid}/{remove}", None)
        return {"ok": True, "topology_revision": rev, "configuration": owner.meta.get("configuration", {})}

    def fake_ensure_runtime(body, mode, world=None, world_handle=None, **kwargs):
        rid = body.name
        profile = kwargs.get("robot_profile") or rid
        calls["runtime"].append((rid, profile, mode))
        ep = _next_epoch("rt")
        h = NodeHandle(
            kind="body",
            name=f"body:{rid}",
            url=f"http://127.0.0.1:{9400 + epoch_seq['n']}",
            attached=True,
            meta={"epoch": ep, "world": world.name if world else "", "robot_profile": profile, "mode": mode},
        )
        hub.launcher.nodes[h.name] = h
        return h

    def fake_body_client(name):
        h = hub.launcher.nodes.get(f"body:{name}")
        if h is None:
            return None
        if name not in body_clients or body_clients[name]._epoch != h.meta.get("epoch"):
            profile = h.meta.get("robot_profile") or name
            mode = h.meta.get("mode") or "sim"
            spec = hub.registry.bodies.get(profile)
            ops = []
            for act in (getattr(spec, "actions", None) or []):
                modes = act.get("modes")
                if modes is not None and mode not in modes:
                    continue
                ops.append(
                    SimpleNamespace(
                        name=act["name"],
                        kind=act["kind"],
                        description=act.get("description", ""),
                        parameters={},
                    )
                )
            c = Mock()
            c._epoch = h.meta.get("epoch")
            c.health.return_value = {"ok": True, "epoch": h.meta.get("epoch"), "held": False}
            c.status.return_value = {"prepared": True, "stop_evidence": {"stop_confirmed": True}}
            c.capabilities.return_value = SimpleNamespace(operations=ops, sensors=[], prepare_state="ready", manifest_revision="1")
            c.trust_decision.return_value = SimpleNamespace(state="trusted", reason="", changes=[])
            c.set_config.return_value = {"ok": True}
            c.hold.return_value = {"ok": True, "stop_confirmed": True}
            c.post.return_value = {"ok": True, "running": False}
            body_clients[name] = c
        return body_clients[name]

    def fake_world_client(wid, rid):
        h = hub.launcher.nodes.get(f"world:{wid}/{rid}")
        if h is None:
            return None
        key = f"{wid}/{rid}"
        if key not in world_clients or world_clients[key]._epoch != h.meta.get("epoch"):
            c = Mock()
            c._epoch = h.meta.get("epoch")
            c.health.return_value = {"ok": True, "epoch": h.meta.get("epoch")}
            c.sensors.return_value = ["camera:top", "camera:wrist", "camera:front", "camera:head"]
            c.control_get.return_value = {
                "instance_id": h.meta.get("epoch"),
                "revision": 0,
                "commands": [{"name": "reset", "parameters": {"type": "object", "properties": {}}}],
                "state": {},
            }
            c.control_post.return_value = {"ok": True, "message": "ok", "revision": 1}
            world_clients[key] = c
        return world_clients[key]

    def fake_probe(url, expected_epoch, timeout, *, alive=True):
        if not alive or not url:
            return {"state": "failed", "reason": "process_dead", "process_alive": False, "expected_epoch": expected_epoch, "observed_epoch": None}
        return {"state": "healthy", "reason": "same_instance", "process_alive": True, "expected_epoch": expected_epoch, "observed_epoch": expected_epoch}

    monkeypatch.setattr(hub.launcher, "ensure_shared_world", fake_ensure_shared_world)
    monkeypatch.setattr(hub.launcher, "ensure_single_managed_world", fake_ensure_single_world)
    monkeypatch.setattr(hub.launcher, "change_shared_world", fake_change_shared_world)
    monkeypatch.setattr(hub.launcher, "ensure_runtime", fake_ensure_runtime)
    monkeypatch.setattr(hub.launcher, "_prepare_runtime", lambda _h: None)
    monkeypatch.setattr(hub, "body_client", fake_body_client)
    monkeypatch.setattr(hub, "world_client", fake_world_client)
    monkeypatch.setattr("nerv.platform.node_health.probe", fake_probe)

    app = FastAPI()
    app.include_router(project_router(lambda: hub))
    return hub, app, calls


def test_launch_city_sandbox_single_active_guard_and_runs_pure_attach(tmp_path, monkeypatch):
    hub, app, calls = _make_orchestration_env(tmp_path, monkeypatch)
    try:
        with TestClient(app) as client:
            p1 = client.post(
                "/api/projects",
                json={"name": "City Rover 1", "mode": "sim", "robot": "mobile-lekiwi", "world": "city-sandbox"},
            ).json()
            # Pure-attach POST /runs MUST still fail on unallocated sim project!
            pure_attach = client.post(f"/api/projects/{p1['id']}/runs")
            assert pure_attach.status_code == 409
            assert "simulation_resource_required" in pure_attach.text
            assert not calls["shared_world"]

            # 1-click POST /launch orchestrates world + bind in-place + default scheme + standby run!
            launched = client.post(f"/api/projects/{p1['id']}/launch")
            assert launched.status_code == 200, launched.text
            data = launched.json()
            assert data["project"]["id"] == p1["id"]
            assert data["project"]["scheme"] != ""
            assert data["project"]["execution"] == "external_vlm"
            assert data["run"]["status"] == "running"
            assert data["session"]["armed"] is False
            wid = data["world_instance"]["world_instance_id"]
            assert data["world_instance"]["backend"] == "shared_world"
            assert len(client.get("/api/projects").json()) == 1  # No cloned duplicate project!

            # Idempotent re-launch returns same run & world.
            again = client.post(f"/api/projects/{p1['id']}/launch")
            assert again.status_code == 200
            assert again.json()["run"]["id"] == data["run"]["id"]

            # Second city-sandbox project gets structured 409 single_active_world_conflict!
            p2 = client.post(
                "/api/projects",
                json={"name": "City Rover 2", "mode": "sim", "robot": "mobile-lekiwi", "world": "city-sandbox"},
            ).json()
            conflict = client.post(f"/api/projects/{p2['id']}/launch")
            assert conflict.status_code == 409
            body = conflict.json()
            assert body["code"] == "single_active_world_conflict"
            assert body["world_instance_id"] == wid

            # Direct world_create + prepare also enforces the single-active-instance guard.
            w2 = client.post(
                "/api/world-instances",
                json={"scene": "city-sandbox", "robot_profile": "mobile-lekiwi"},
            ).json()
            assert client.post(f"/api/world-instances/{w2['world_instance_id']}/start").status_code == 409
    finally:
        shutdown_projects(hub)


def test_launch_apt_multi_robot_and_add_project_to_world(tmp_path, monkeypatch):
    hub, app, _calls = _make_orchestration_env(tmp_path, monkeypatch)
    try:
        with TestClient(app) as client:
            p1 = client.post(
                "/api/projects",
                json={"name": "G1 Explorer A", "mode": "sim", "robot": "humanoid-unitree-g1", "world": "apt"},
            ).json()
            p2 = client.post(
                "/api/projects",
                json={"name": "G1 Explorer B", "mode": "sim", "robot": "humanoid-unitree-g1", "world": "apt"},
            ).json()
            r1 = client.post(f"/api/projects/{p1['id']}/launch")
            assert r1.status_code == 200, r1.text
            assert r1.json()["project"]["execution"] == "external_skills"
            wid = r1.json()["world_instance"]["world_instance_id"]

            # Add second existing project directly into the running multi-robot world.
            added = client.post(
                f"/api/world-instances/{wid}/robots",
                json={"project_id": p2["id"], "start_run": True},
            )
            assert added.status_code == 200, added.text
            roster = added.json()["world"]["roster"]
            assert len(roster) == 2
            assert {s["project_id"] for s in roster} == {p1["id"], p2["id"]}
            # Auto-picked spawns are distinct (non-overlapping).
            sp0, sp1 = roster[0]["spawn"], roster[1]["spawn"]
            assert (sp0["x"], sp0["y"]) != (sp1["x"], sp1["y"])
            assert added.json()["run"]["status"] == "running"
            assert added.json()["session"]["armed"] is False
    finally:
        shutdown_projects(hub)


def test_launch_single_node_reconfigure_lock_safe_remove_and_delete(tmp_path, monkeypatch):
    hub, app, calls = _make_orchestration_env(tmp_path, monkeypatch)
    try:
        with TestClient(app) as client:
            p = client.post(
                "/api/projects",
                json={
                    "name": "SO101 Pick",
                    "mode": "sim",
                    "robot": "arm-lerobot-so101",
                    "world": "tabletop-workbench",
                    "world_configuration": {"preset": "pick-place", "snack": "soft_snack"},
                },
            ).json()
            launched = client.post(f"/api/projects/{p['id']}/launch")
            assert launched.status_code == 200, launched.text
            data = launched.json()
            wid = data["world_instance"]["world_instance_id"]
            rid = data["run"]["robot_instance_id"]

            # Used ensure_single_managed_world, NOT ensure_shared_world!
            assert len(calls["single_world"]) == 1
            assert len(calls["shared_world"]) == 0
            assert calls["single_world"][0][3] == {"preset": "pick-place", "snack": "soft_snack"}
            assert f"shared_world:{wid}" in hub.launcher.nodes
            assert f"world:{wid}/{rid}" in hub.launcher.nodes
            assert hub.launcher.nodes[f"world:{wid}/{rid}"].meta.get("single_node_alias") is True

            # Invalid reconfiguration (bad value or x-when violation) is rejected BEFORE stopping active run.
            for bad_cfg in ({"snack": "invalid_item"}, {"preset": "hanoi-five", "snack": "cloth"}):
                bad_rec = client.post(
                    f"/api/world-instances/{wid}/reconfigure",
                    json={"world_configuration": bad_cfg},
                )
                assert bad_rec.status_code == 409
                assert client.get(f"/api/projects/{p['id']}").json()["active_run"]["id"] == data["run"]["id"]

            # Valid reconfiguration stops old run/world, updates config, restarts single_node, attaches standby run.
            rebuilt = client.post(
                f"/api/world-instances/{wid}/reconfigure",
                json={"world_configuration": {"preset": "pick-place", "snack": "cloth"}},
            )
            assert rebuilt.status_code == 200, rebuilt.text
            rebuilt_data = rebuilt.json()
            expected_cfg = {"preset": "pick-place", "snack": "cloth", "table_size": "compact"}
            assert rebuilt_data["project"]["world_configuration"] == expected_cfg
            assert rebuilt_data["run"]["id"] != data["run"]["id"]
            assert rebuilt_data["session"]["armed"] is False
            assert calls["single_world"][-1][3] == expected_cfg

            # Verify world_controls.invoke(..., "rebuild", ...) releases projects._lock & hub._node_lock
            # before entering worlds.rebuild_single_world (Lock DAG verification!).
            projects, _ = services(hub)
            observed_lock_state = {}
            orig_rebuild = projects.worlds.rebuild_single_world

            def checked_rebuild(target_wid, cfg, **kw):
                # In Python threading, if we check from a helper thread whether locks are free,
                # acquire(blocking=False) succeeds iff NOT held by calling thread!
                import threading

                results = {}

                def probe():
                    got_proj = projects._lock.acquire(blocking=False)
                    if got_proj:
                        projects._lock.release()
                    got_node = hub._node_lock.acquire(blocking=False)
                    if got_node:
                        hub._node_lock.release()
                    results["projects_lock_free"] = got_proj
                    results["node_lock_free"] = got_node

                t = threading.Thread(target=probe)
                t.start()
                t.join(2)
                observed_lock_state.update(results)
                return orig_rebuild(target_wid, cfg, **kw)

            monkeypatch.setattr(projects.worlds, "rebuild_single_world", checked_rebuild)
            cur_sid = rebuilt_data["session"]["id"]
            cur_epoch = rebuilt_data["session"]["epoch"]
            wc_res = hub.world_controls.invoke(
                cur_sid, "rebuild", {"snack": "cookie_box"}, instance_id=cur_epoch, revision=0
            )
            assert wc_res["ok"] is True
            assert observed_lock_state == {"projects_lock_free": True, "node_lock_free": True}
            assert calls["single_world"][-1][3] == {
                "preset": "pick-place", "snack": "cookie_box", "table_size": "compact"
            }

            # Cannot delete active project or active world (409).
            assert client.delete(f"/api/projects/{p['id']}").status_code == 409
            assert client.delete(f"/api/world-instances/{wid}").status_code == 409

            # Stop run, remove single-node robot (skips /operator/topology!), then delete world & project.
            active_run = client.get(f"/api/projects/{p['id']}").json()["active_run"]
            assert client.post(f"/api/projects/{p['id']}/runs/{active_run['id']}/stop").status_code == 200
            topo_before = len(calls["topology"])
            removed = client.post(f"/api/robot-instances/{rid}/remove")
            assert removed.status_code == 200
            assert len(calls["topology"]) == topo_before  # Skipped /operator/topology!
            assert removed.json()["status"] == "stopped"
            assert f"shared_world:{wid}" not in hub.launcher.nodes
            assert f"world:{wid}/{rid}" not in hub.launcher.nodes

            assert client.delete(f"/api/world-instances/{wid}").status_code == 200
            assert client.get(f"/api/world-instances/{wid}").status_code == 404
            assert client.delete(f"/api/projects/{p['id']}").status_code == 200
            assert client.get(f"/api/projects/{p['id']}").status_code == 404
    finally:
        shutdown_projects(hub)


def test_launch_real_world_requires_explicit_hardware_connect_and_never_auto_connects(tmp_path, monkeypatch):
    hub, app, calls = _make_orchestration_env(tmp_path, monkeypatch)
    try:
        with TestClient(app) as client:
            p = client.post(
                "/api/projects",
                json={
                    "name": "Real SO101",
                    "mode": "real",
                    "robot": "arm-lerobot-so101",
                    "world": "real-world",
                },
            ).json()
            # Readiness accepts world == "real-world" for mode == "real".
            detail = client.get(f"/api/projects/{p['id']}").json()
            assert detail["readiness"]["ready"] is True

            # Launch refuses with structured 409 hardware_connect_required without starting any runtime!
            resp = client.post(f"/api/projects/{p['id']}/launch")
            assert resp.status_code == 409
            err = resp.json()
            assert err["code"] == "hardware_connect_required"
            assert err["robot"] == "arm-lerobot-so101"
            assert not calls["runtime"]

            # Once operator explicitly connects hardware, launch starts a disarmed standby run.
            connected = client.post(f"/api/projects/{p['id']}/runtime/connect")
            assert connected.status_code == 200, connected.text
            launched = client.post(f"/api/projects/{p['id']}/launch")
            assert launched.status_code == 200, launched.text
            assert launched.json()["run"]["status"] == "running"
            assert launched.json()["session"]["armed"] is False
            assert launched.json()["world_instance"] is None
    finally:
        shutdown_projects(hub)


def test_quick_pair_mode_a_and_mode_b_and_agent_allocated_origin(tmp_path, monkeypatch):
    hub, app, _calls = _make_orchestration_env(tmp_path, monkeypatch)
    monkeypatch.setenv("NERV_DEV_MODE", "1")
    try:
        with TestClient(app) as client:
            # Mode A: attach to existing project.
            p = client.post(
                "/api/projects",
                json={"name": "Attach Target", "mode": "sim", "robot": "mobile-lekiwi", "world": "city-sandbox"},
            ).json()
            qa = client.post(
                "/api/agent-connections/quick-pair",
                json={"name": "Claude Code", "mode": "attach", "project_id": p["id"]},
            )
            assert qa.status_code == 200, qa.text
            a_data = qa.json()
            assert a_data["mode"] == "attach"
            assert a_data["host_mode"] == "dev"
            assert a_data["brain_instance_id"].startswith("brain_")
            assert "--home " in a_data["cli_command"]
            assert f"--brain {a_data['brain_instance_id']}" in a_data["cli_command"]
            assert f"--client {a_data['connection']['id']}" in a_data["cli_command"]
            assert a_data["mcp_json"]["mcpServers"]["nerv"]["command"] == "nerv"
            # Auto-assigned default scheme on the project!
            assert client.get(f"/api/projects/{p['id']}").json()["project"]["scheme"] != ""

            # Mode B: grant a shared world with auto-template and auto-spawn slots.
            world = client.post(
                "/api/world-instances",
                json={"scene": "apt", "robot_profile": "humanoid-unitree-g1"},
            ).json()
            assert client.post(f"/api/world-instances/{world['world_instance_id']}/start").status_code == 200
            qb = client.post(
                "/api/agent-connections/quick-pair",
                json={
                    "name": "nerv-harness",
                    "mode": "world",
                    "world_instance_id": world["world_instance_id"],
                    "max_instances": 2,
                },
            )
            assert qb.status_code == 200, qb.text
            b_data = qb.json()
            assert b_data["mode"] == "world"
            assert len(b_data["spawn_slots"]) == 2
            assert (b_data["spawn_slots"][0]["x"], b_data["spawn_slots"][0]["y"]) != (
                b_data["spawn_slots"][1]["x"],
                b_data["spawn_slots"][1]["y"],
            )
            tpl = client.get(f"/api/projects/{b_data['template_project_id']}").json()["project"]
            assert tpl["origin"] == "internal_template"
            assert tpl["execution"] == "external_skills"
            assert tpl["scheme"] != ""
            assert client.get(f"/api/world-instances/{world['world_instance_id']}").json()["topology_policy"]["allow_agent_changes"] is True

            # Second quick-pair on same world reuses existing internal_template!
            qb2 = client.post(
                "/api/agent-connections/quick-pair",
                json={"name": "nerv-harness-2", "mode": "world", "world_instance_id": world["world_instance_id"]},
            )
            assert qb2.status_code == 200
            assert qb2.json()["template_project_id"] == b_data["template_project_id"]

            # Agent dynamic robot_allocate tags cloned project with origin == "agent_allocated".
            _, core = services(hub)
            alloc_resp = client.post(
                "/api/agent/invoke",
                headers={"Authorization": "Bearer " + b_data["token"]},
                json={
                    "operation": "robot_allocate",
                    "arguments": {"world_instance_id": world["world_instance_id"], "request_id": "req-1"},
                },
            )
            assert alloc_resp.status_code == 200
            op_id = alloc_resp.json()["operation_id"]
            import time
            deadline = time.monotonic() + 3.0
            op_state = alloc_resp.json()
            while op_state["status"] in ("pending", "running") and time.monotonic() < deadline:
                time.sleep(0.02)
                op_state = client.post(
                    "/api/agent/invoke",
                    headers={"Authorization": "Bearer " + b_data["token"]},
                    json={"operation": "operation_get", "arguments": {"operation_id": op_id}},
                ).json()
            assert op_state["status"] == "complete", op_state
            cloned = client.get(f"/api/projects/{op_state['resource']['project_id']}").json()["project"]
            assert cloned["origin"] == "agent_allocated"
    finally:
        shutdown_projects(hub)


# ---------------------------------------------------------------------------
# 5. Official 1-Click Motion Policy Install + Per-Body Device + Host Setup
# ---------------------------------------------------------------------------

def test_install_official_motion_policy_endpoint_and_worker_chain(tmp_path, monkeypatch):
    from nerv import installation, motion_policies, policy_sources
    from nerv.asset_credentials import CredentialStore
    from nerv.platform import module_jobs, server

    home = tmp_path / "home"
    monkeypatch.setattr(paths, "NERV_HOME", str(home))
    monkeypatch.setenv("NERV_HOME", str(home))
    monkeypatch.setattr(installation, "home", lambda: home)

    catalog_row = {
        "id": "g1-29dof-turn",
        "name": "G1 29-DoF",
        "version": "0.1.0",
        "format": "onnx-motion",
        "robot": "unitree/g1/dof29",
        "license": "AGPL-3.0-only",
        "repository": "yanshi-robotics/g1-29dof-turn",
        "commit": "1" * 40,
        "files": [{"path": "policy.onnx", "sha256": "a" * 64, "bytes": 12}],
    }
    manifest = {"products": {}, "policy_catalog": {"schema": 1, "policies": [catalog_row]}}
    monkeypatch.setattr(installation, "read_manifest", lambda: (manifest, home / "release.json"))

    spawned = []
    monkeypatch.setattr(module_jobs, "_spawn", lambda jid: spawned.append(jid) or {"ok": True, "id": jid, "pid": 12345})

    with TestClient(server.app) as client:
        # Unknown policy -> 404
        assert client.post("/api/motion-policies/install-official", json={"id": "nonexistent"}).status_code == 404

        resp = client.post("/api/motion-policies/install-official", json={"id": "g1-29dof-turn"})
        assert resp.status_code == 200, resp.text
        job_id = resp.json()["job_id"]
        assert spawned == [job_id]

        # Run worker inline with stubbed download/import/check/select to verify full chain order!
        steps = []
        plan = {"repository": catalog_row["repository"], "commit": catalog_row["commit"], "files": catalog_row["files"]}
        monkeypatch.setattr(CredentialStore, "resolve", lambda self, key: None)
        monkeypatch.setattr(policy_sources, "resolve", lambda *a, **kw: steps.append("resolve") or plan)
        monkeypatch.setattr(
            policy_sources,
            "download",
            lambda *a, **kw: steps.append("download") or {"path": str(tmp_path / "dl"), "validation": "download_verified"},
        )

        def fake_manage(home_arg, op, payload, python=""):
            steps.append(op)
            if op == "import":
                return {"id": payload["id"], "revision": "r" * 64, "path": payload["path"]}
            if op == "check":
                assert python
                return {"state": "loaded", "revision": payload["revision"]}
            if op == "select":
                return {"id": payload["id"], "revision": payload["revision"]}
            raise AssertionError(f"unexpected op {op}")

        monkeypatch.setattr(motion_policies, "manage", fake_manage)
        module_jobs._work(job_id)

        assert steps == ["resolve", "download", "import", "check", "select"]
        status_resp = client.get(f"/api/modules/jobs/{job_id}")
        assert status_resp.status_code == 200
        job_data = status_resp.json()
        assert job_data["state"] == "complete"
        assert job_data["phase"] == "complete"
        assert job_data["result"]["checked"]["state"] == "loaded"


def test_per_body_device_endpoints_and_host_provider_setup(tmp_path, monkeypatch):
    from nerv.platform import server

    home = tmp_path / "home"
    monkeypatch.setattr(paths, "NERV_HOME", str(home))
    with TestClient(server.app) as client:
        # Unknown body -> 404
        assert client.get("/api/robots/no-such-body/device").status_code == 404

        # Unconfigured body -> empty record, legacy /api/robot untouched.
        empty = client.get("/api/robots/mobile-lekiwi/device")
        assert empty.status_code == 200
        assert empty.json() == {"robot": "mobile-lekiwi", "configured": False, "device": {}}

        # MCP bearer rejected (403)
        assert client.patch(
            "/api/robots/mobile-lekiwi/device",
            json={"ros_domain_id": 7},
            headers={"Authorization": "Bearer secret"},
        ).status_code == 403

        # Operator update persists ~/.nerv/devices/mobile-lekiwi.json without touching standard.json.
        saved = client.patch(
            "/api/robots/mobile-lekiwi/device",
            json={"ros_domain_id": 7, "cmd_vel_topic": "/lekiwi/cmd_vel"},
        )
        assert saved.status_code == 200
        assert saved.json()["configured"] is True
        assert saved.json()["device"]["ros_domain_id"] == 7
        assert (home / "devices" / "mobile-lekiwi.json").is_file()
        assert not (home / "devices" / "standard.json").exists()
        assert client.get("/api/robot").json()["registered"] is False

        # Host-installed provider acceptance works WITHOUT ~/.nerv/runtimes/ros2.json!
        assert not (home / "runtimes" / "ros2.json").exists()
        # Case A: managed install where ros2 lives in sibling sim bus python (not in host venv providers()).
        monkeypatch.setattr("nerv_runtime_sdk.worker.providers", lambda: {"builtin": object()})
        lekiwi = server.nerv.registry.body("mobile-lekiwi")
        monkeypatch.setattr(lekiwi.buses["sim"], "python", sys.executable)
        acc = client.post(
            "/api/setup/ros2/acceptance",
            json={"robot": "mobile-lekiwi", "accepted": True},
        )
        assert acc.status_code == 200, acc.text
        assert ("mobile-lekiwi", "real") in server.nerv.launcher.supervised_acceptance

        # Uninstalled provider (lerobot0.6.1) still fails closed with 409!
        uninst = client.post(
            "/api/setup/lerobot0.6.1/acceptance",
            json={"robot": "arm-lerobot-so101", "accepted": True},
        )
        assert uninst.status_code == 409

        # Case B: host-installed provider registered via entry_points with empty bus python.
        monkeypatch.setattr(lekiwi.buses["sim"], "python", "")
        monkeypatch.setattr("nerv_runtime_sdk.worker.providers", lambda: {"builtin": object(), "ros2": object()})
        server.nerv.launcher.supervised_acceptance = set()
        acc_host = client.post(
            "/api/setup/ros2/acceptance",
            json={"robot": "mobile-lekiwi", "accepted": True},
        )
        assert acc_host.status_code == 200, acc_host.text
        assert ("mobile-lekiwi", "real") in server.nerv.launcher.supervised_acceptance

        # Unknown setup op returns 404, while provider-declared configure_ros2 succeeds!
        monkeypatch.setattr(
            "nerv.platform.runtime_management.manage",
            lambda py, prov, op, pl, **kw: (
                {"provider": prov, "operations": ["describe", "environment", "probe_topics", "configure_ros2"]}
                if op == "describe"
                else {"ok": True, "op": op, "payload": pl}
            ),
        )
        assert client.post("/api/setup/ros2/not_a_real_op", json={}).status_code == 404
        cfg_resp = client.post(
            "/api/setup/ros2/configure_ros2",
            json={"robot": "mobile-lekiwi", "ros_domain_id": 12},
        )
        assert cfg_resp.status_code == 200, cfg_resp.text
        assert cfg_resp.json()["op"] == "configure_ros2"


# ---------------------------------------------------------------------------
# 6. Launcher.ensure_single_managed_world handle & alias contract
# ---------------------------------------------------------------------------

def test_launcher_ensure_single_managed_world_registers_owner_and_alias(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(paths, "CACHE_DIR", str(tmp_path / "cache"))
    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    world_spec = hub.registry.world("tabletop-workbench")
    body_spec = hub.registry.body("arm-lerobot-so101")
    spawned = []

    def fake_spawn(key, kind, py, args, url, extra_env=None, bus_url="", resource_paths=(), **_kw):
        spawned.append((key, kind, py, args, url, bus_url))
        h = NodeHandle(
            kind=kind,
            name=key,
            url=url,
            bus_url=bus_url,
            attached=True,
            meta={"ok": True, "epoch": "ep_single_1"},
        )
        hub.launcher.nodes[key] = h
        return h

    monkeypatch.setattr(hub.launcher, "_spawn", fake_spawn)
    owner = hub.launcher.ensure_single_managed_world(
        world_spec, body_spec, "world_abc", "robot_xyz", configuration={"snack": "cloth"}
    )
    assert owner.name == "shared_world:world_abc"
    assert owner.meta["single_node"] is True
    assert owner.meta["scene"] == "tabletop-workbench"
    assert owner.meta["robot_instance_id"] == "robot_xyz"
    assert spawned[0][3][:6] == ["-m", "nerv.world", "--world", "tabletop-workbench", "--body", "arm-lerobot-so101"]
    assert "--instance-config" in spawned[0][3]
    cfg_path = Path(spawned[0][3][spawned[0][3].index("--instance-config") + 1])
    assert json.loads(cfg_path.read_text()) == {
        "values": {"preset": "pick-place", "snack": "cloth", "table_size": "compact"},
        "body": "arm-lerobot-so101",
    }

    alias = hub.launcher.nodes["world:world_abc/robot_xyz"]
    assert alias.proc is None and alias.attached is True
    assert alias.url == owner.url and alias.bus_url == owner.bus_url
    assert alias.meta["single_node_alias"] is True
    assert alias.meta["robot_profile"] == "arm-lerobot-so101"


def test_launcher_free_port_recovers_time_wait_without_stealing_active_listener(tmp_path, monkeypatch):
    import os
    import socket
    from nerv import config as nerv_config

    if os.name != "posix":
        pytest.skip("POSIX SO_REUSEADDR semantics only")

    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path / "home"))
    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))

    # Create a real active LISTEN socket on one port and a real TIME-WAIT socket on another.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listen_port = listener.getsockname()[1]

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    tw_port = srv.getsockname()[1]
    cli = socket.create_connection(("127.0.0.1", tw_port))
    acc, _ = srv.accept()
    acc.close()
    srv.close()
    cli.close()

    try:
        # Pool containing only the active listener must still fail closed.
        monkeypatch.setattr(nerv_config, "port_pool", lambda: (listen_port, listen_port))
        with pytest.raises(RuntimeError, match="no free port"):
            hub.launcher._free_port()

        # Pool containing only the TIME-WAIT port recovers cleanly in Pass 2.
        monkeypatch.setattr(nerv_config, "port_pool", lambda: (tw_port, tw_port))
        assert hub.launcher._free_port() == tw_port
    finally:
        listener.close()


# ---------------------------------------------------------------------------
# 7. CLI: nerv projects list, nerv worlds list, nerv worlds stop <wid>
# ---------------------------------------------------------------------------

def test_cli_projects_and_worlds_local_and_host_paths(tmp_path, monkeypatch, capsys):
    from nerv.platform import cli
    from nerv.platform.projects import ProjectStore

    home = tmp_path / "home"
    monkeypatch.setattr(paths, "NERV_HOME", str(home))
    store = ProjectStore(home / "projects")
    p = store.create({"name": "CLI Project", "mode": "sim", "robot": "arm-lerobot-so101", "world": "tabletop-workbench"})
    worlds_dir = home / "world-instances"
    worlds_dir.mkdir(parents=True, exist_ok=True)
    w_rec = {"world_instance_id": "world_cli1", "world": "apt", "status": "stopped", "roster": []}
    (worlds_dir / "world_cli1.json").write_text(json.dumps(w_rec))

    assert cli.main(["projects", "list"]) == 0
    listed_projects = json.loads(capsys.readouterr().out)
    assert [row["id"] for row in listed_projects] == [p["id"]]

    assert cli.main(["worlds", "list"]) == 0
    listed_worlds = json.loads(capsys.readouterr().out)
    assert [row["world_instance_id"] for row in listed_worlds] == ["world_cli1"]

    # Offline stop on already-stopped world reports ok cleanly; missing world returns 1.
    assert cli.main(["worlds", "stop", "world_cli1"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cli.main(["worlds", "stop", "world_missing"]) == 1
    capsys.readouterr()

    # Live host path: agent-host.json present -> calls HTTP POST /api/world-instances/<wid>/stop.
    (home / "agent-host.json").write_text(
        json.dumps({"url": "http://127.0.0.1:8199", "channel": "preview", "instance_id": "i1", "stopped": False})
    )
    posted = []

    def fake_post(url, **_kw):
        posted.append(url)
        return SimpleNamespace(status_code=200, json=lambda: {"ok": True, "world": {"world_instance_id": "world_cli1", "status": "stopped"}}, text="")

    monkeypatch.setattr("httpx.post", fake_post)
    assert cli.main(["worlds", "stop", "world_cli1"]) == 0
    assert posted == ["http://127.0.0.1:8199/api/world-instances/world_cli1/stop"]
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_edge_cases_hanoi_restart_capacity_origin_and_stopped_world_cleanup(tmp_path, monkeypatch):
    hub, app, calls = _make_orchestration_env(tmp_path, monkeypatch)
    monkeypatch.delenv("NERV_DEV_MODE", raising=False)
    try:
        with TestClient(app) as client:
            # Invalid origin rejected (409).
            assert client.post(
                "/api/projects",
                json={"name": "Bad Origin", "mode": "sim", "origin": "untrusted"},
            ).status_code == 409

            # Sim project pointing at real-world reports world_mode_mismatch cleanly (without duplicate world_missing).
            sim_real = client.post(
                "/api/projects",
                json={"name": "Mismatch", "mode": "sim", "robot": "arm-lerobot-so101", "world": "real-world"},
            ).json()
            issues = [i["code"] for i in client.get(f"/api/projects/{sim_real['id']}").json()["readiness"]["issues"]]
            assert "world_mode_mismatch" in issues and "world_missing" not in issues

            # Launch tabletop-workbench with hanoi-five preset (single_node), stop world, then re-launch cleanly!
            hanoi = client.post(
                "/api/projects",
                json={
                    "name": "Hanoi",
                    "mode": "sim",
                    "robot": "arm-lerobot-so101",
                    "world": "tabletop-workbench",
                    "world_configuration": {"preset": "hanoi-five"},
                },
            ).json()
            r1 = client.post(f"/api/projects/{hanoi['id']}/launch")
            assert r1.status_code == 200, r1.text
            wid = r1.json()["world_instance"]["world_instance_id"]
            assert len(calls["single_world"]) == 1

            # Quick-pair Mode B rejects single_node worlds with 409; Mode A in stable omits --channel preview.
            assert client.post(
                "/api/agent-connections/quick-pair",
                json={"name": "Bad World Pair", "mode": "world", "world_instance_id": wid},
            ).status_code == 409
            qa_stable = client.post(
                "/api/agent-connections/quick-pair",
                json={"name": "Stable Agent", "mode": "attach", "project_id": hanoi["id"]},
            )
            assert qa_stable.status_code == 200, qa_stable.text
            assert qa_stable.json()["host_mode"] == "release"
            assert "--channel" not in qa_stable.json()["cli_command"]
            assert "--home" not in qa_stable.json()["cli_command"]

            # Stop world, then re-launch restarts single_node world and creates fresh standby run.
            assert client.post(f"/api/world-instances/{wid}/stop").status_code == 200
            r2 = client.post(f"/api/projects/{hanoi['id']}/launch")
            assert r2.status_code == 200, r2.text
            assert r2.json()["world_instance"]["world_instance_id"] == wid
            assert r2.json()["run"]["id"] != r1.json()["run"]["id"]
            assert len(calls["single_world"]) == 2

            # Stop world and delete the bound project -> slot pruned & resource removed so _bindings() never breaks!
            assert client.post(f"/api/world-instances/{wid}/stop").status_code == 200
            assert client.delete(f"/api/projects/{hanoi['id']}").status_code == 200
            assert client.get(f"/api/world-instances/{wid}").json()["roster"] == []
            _, core = services(hub)
            assert list(core._bindings()) == []

            # Capacity enforcement on POST /world-instances/{wid}/robots for max_robots=1 city-sandbox.
            c1 = client.post(
                "/api/projects",
                json={"name": "City 1", "mode": "sim", "robot": "mobile-lekiwi", "world": "city-sandbox"},
            ).json()
            c2 = client.post(
                "/api/projects",
                json={"name": "City 2", "mode": "sim", "robot": "mobile-lekiwi", "world": "city-sandbox"},
            ).json()
            cw = client.post(f"/api/projects/{c1['id']}/launch").json()["world_instance"]["world_instance_id"]
            overflow = client.post(f"/api/world-instances/{cw}/robots", json={"project_id": c2["id"]})
            assert overflow.status_code == 409
            assert "capacity" in overflow.text.lower()
    finally:
        shutdown_projects(hub)


# ---------------------------------------------------------------------------
# 9. Review Regressions: Reserved-Run Launch, Stopped Reconfigure, Restart Health,
#    Invalid-Spawn Rollback, Asset Spawns, Overlay Preservation, Concurrency, Live E2E
# ---------------------------------------------------------------------------

def test_quick_pair_mode_a_before_launch_and_stopped_world_rebind(tmp_path, monkeypatch):
    hub, app, _calls = _make_orchestration_env(tmp_path, monkeypatch)
    try:
        with TestClient(app) as client:
            projects, _ = services(hub)
            p = client.post(
                "/api/projects",
                json={"name": "Pair First", "mode": "sim", "robot": "humanoid-unitree-g1", "world": "apt"},
            ).json()

            # Mode A quick-pair BEFORE launch reserves a Brain + unattached 'reserved' run.
            qp = client.post(
                "/api/agent-connections/quick-pair",
                json={"name": "External Bot", "mode": "attach", "project_id": p["id"]},
            )
            assert qp.status_code == 200, qp.text
            reserved_bid = qp.json()["brain_instance_id"]

            # Launching afterwards binds the reserved Brain into a new World and transitions the run to running!
            launched = client.post(f"/api/projects/{p['id']}/launch")
            assert launched.status_code == 200, launched.text
            d1 = launched.json()
            assert d1["run"]["brain_instance_id"] == reserved_bid
            assert d1["run"]["status"] == "running"
            assert d1["session"]["armed"] is False
            wid1 = d1["world_instance"]["world_instance_id"]

            # Stop wid1, create & start wid2, then launch into wid2 -> cleanly rebinds from stopped wid1!
            assert client.post(f"/api/world-instances/{wid1}/stop").status_code == 200
            w2 = projects.worlds.create("apt", "humanoid-unitree-g1")
            wid2 = w2["world_instance_id"]
            assert client.post(f"/api/world-instances/{wid2}/start").status_code == 200
            rebound = client.post(f"/api/projects/{p['id']}/launch", json={"world_instance_id": wid2})
            assert rebound.status_code == 200, rebound.text
            assert rebound.json()["world_instance"]["world_instance_id"] == wid2
            assert all(s["project_id"] != p["id"] for s in client.get(f"/api/world-instances/{wid1}").json()["roster"])
    finally:
        shutdown_projects(hub)


def test_restarted_shared_world_refreshes_health_and_bad_spawn_leaves_no_orphan(tmp_path, monkeypatch):
    hub, app, _calls = _make_orchestration_env(tmp_path, monkeypatch)
    try:
        with TestClient(app) as client:
            projects, _ = services(hub)
            w = projects.worlds.create("apt", "humanoid-unitree-g1")
            wid = w["world_instance_id"]
            # Simulate Host restart leaving status=interrupted and health.state=unknown.
            w["status"] = "interrupted"
            w["health"] = {"state": "unknown", "reason": "host_restarted"}
            projects.worlds.save(w)

            started = client.post(f"/api/world-instances/{wid}/start")
            assert started.status_code == 200, started.text
            assert started.json()["health"]["state"] == "healthy"

            p = client.post(
                "/api/projects",
                json={"name": "Post-Restart G1", "mode": "sim", "robot": "humanoid-unitree-g1", "world": "apt"},
            ).json()
            added = client.post(f"/api/world-instances/{wid}/robots", json={"project_id": p["id"]})
            assert added.status_code == 200, added.text
            assert added.json()["run"]["status"] == "running"

            # Invalid spawn in /launch is rejected BEFORE creating any World (zero orphaned worlds!).
            city = client.post(
                "/api/projects",
                json={"name": "Bad Spawn City", "mode": "sim", "robot": "mobile-lekiwi", "world": "city-sandbox"},
            ).json()
            before_ids = {item["world_instance_id"] for item in client.get("/api/world-instances").json()}
            bad = client.post(f"/api/projects/{city['id']}/launch", json={"spawn": {"bad": 1}})
            assert bad.status_code == 409
            after_ids = {item["world_instance_id"] for item in client.get("/api/world-instances").json()}
            assert after_ids == before_ids
    finally:
        shutdown_projects(hub)


def test_reconfigure_after_stop_run_and_toctou_epoch_guard(tmp_path, monkeypatch):
    hub, app, _calls = _make_orchestration_env(tmp_path, monkeypatch)
    try:
        with TestClient(app) as client:
            projects, _ = services(hub)
            p = client.post(
                "/api/projects",
                json={"name": "Pick Stopped", "mode": "sim", "robot": "arm-lerobot-so101", "world": "tabletop-workbench"},
            ).json()
            d1 = client.post(f"/api/projects/{p['id']}/launch").json()
            wid = d1["world_instance"]["world_instance_id"]
            run_id = d1["run"]["id"]

            # Stop the active run first, then reconfigure -> must still succeed (not crash on require_session)!
            assert client.post(f"/api/projects/{p['id']}/runs/{run_id}/stop").status_code == 200
            r1 = client.post(
                f"/api/world-instances/{wid}/reconfigure",
                json={"world_configuration": {"preset": "pick-place", "snack": "cloth"}},
            )
            assert r1.status_code == 200, r1.text
            assert r1.json()["project"]["world_configuration"] == {
                "preset": "pick-place", "snack": "cloth", "table_size": "compact"
            }

            # Simulate health state unknown before reconfigure -> must still succeed!
            wrec = projects.worlds.get(wid)
            wrec["health"] = {"state": "unknown", "reason": "probe_timeout"}
            projects.worlds.save(wrec)
            r2 = client.post(
                f"/api/world-instances/{wid}/reconfigure",
                json={"world_configuration": {"preset": "pick-place", "snack": "drink_can"}},
            )
            assert r2.status_code == 200, r2.text
            assert r2.json()["project"]["world_configuration"] == {
                "preset": "pick-place", "snack": "drink_can", "table_size": "compact"
            }

            # Direct TOCTOU guards on rebuild_single_world: stale expected_epoch or cancelled current() fail closed.
            with pytest.raises(ValueError, match="changed"):
                projects.worlds.rebuild_single_world(wid, {"snack": "cloth"}, expected_epoch="stale_epoch")
            with pytest.raises(ValueError, match="cancelled"):
                projects.worlds.rebuild_single_world(wid, {"snack": "cloth"}, current=lambda: False)
    finally:
        shutdown_projects(hub)


def test_asset_runtime_xy_spawn_and_registry_overlay_preserves_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path / "home"))
    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    hub.registry.worlds["asset-xy-demo"] = WorldSpec(
        name="asset-xy-demo",
        kind="sim",
        engine="mujoco",
        supports={"arm-lerobot-so101": "scene.xml"},
        spawn={"x": 2.5, "y": -1.5, "yaw": 1.25, "initial_joints": {"shoulder_pan": 0.0}},
    )
    resolved = resolve_spawns(hub, "asset-xy-demo", "arm-lerobot-so101")
    assert resolved["presets"][0]["spawn"]["pos"] == [2.5, -1.5, 0.0]
    assert resolved["presets"][0]["spawn"]["yaw_rad"] == 1.25

    # Later registry root overlaying body.yaml without descriptive metadata preserves source tagline/preview/actions!
    overlay = tmp_path / "overlay"
    bdir = overlay / "bodies" / "arm-lerobot-so101"
    bdir.mkdir(parents=True)
    (bdir / "body.yaml").write_text(
        json.dumps({"name": "arm-lerobot-so101", "family": "arm", "buses": {"sim": {"kind": "zmq", "enabled": True}}}),
        encoding="utf-8",
    )
    reg = Registry([paths.REGISTRY_ROOT, str(overlay)])
    so101 = reg.body("arm-lerobot-so101")
    assert so101.tagline and so101.preview.get("model") == "/robots/so101/so101.glb" and so101.actions


def test_concurrent_reconfigure_and_health_check_no_deadlock(tmp_path, monkeypatch):
    import threading

    hub, app, _calls = _make_orchestration_env(tmp_path, monkeypatch)
    try:
        with TestClient(app) as client:
            projects, _ = services(hub)
            p = client.post(
                "/api/projects",
                json={"name": "Concurrent SO101", "mode": "sim", "robot": "arm-lerobot-so101", "world": "tabletop-workbench"},
            ).json()
            wid = client.post(f"/api/projects/{p['id']}/launch").json()["world_instance"]["world_instance_id"]
            errors = []

            def worker_reconfigure(snack):
                try:
                    projects.worlds.rebuild_single_world(wid, {"snack": snack})
                except Exception as exc:
                    errors.append(exc)

            def worker_health():
                try:
                    for _ in range(3):
                        projects.worlds.check_health(force=True)
                except Exception as exc:
                    errors.append(exc)

            threads = [
                threading.Thread(target=worker_reconfigure, args=("cloth",)),
                threading.Thread(target=worker_health),
                threading.Thread(target=worker_reconfigure, args=("cookie_box",)),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
                assert not t.is_alive(), "Deadlock detected during concurrent reconfigure + health check"
            assert not errors, f"Concurrent errors: {errors}"
            assert projects.worlds.get(wid)["status"] == "ready"
    finally:
        shutdown_projects(hub)


def test_live_single_node_launch_reconfigure_and_clean_teardown(tmp_path, monkeypatch):
    """Real multiprocess E2E: spawns actual mujoco_node.py + BuiltinRuntime (ArmBody) for tabletop-workbench."""
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(paths, "CACHE_DIR", str(tmp_path / "cache"))
    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    app = FastAPI()
    app.include_router(project_router(lambda: hub))
    try:
        with TestClient(app) as client:
            p = client.post(
                "/api/projects",
                json={
                    "name": "Live E2E SO101",
                    "mode": "sim",
                    "robot": "arm-lerobot-so101",
                    "world": "tabletop-workbench",
                    "world_configuration": {"preset": "pick-place", "snack": "soft_snack"},
                },
            ).json()
            launched = client.post(f"/api/projects/{p['id']}/launch")
            assert launched.status_code == 200, launched.text
            d1 = launched.json()
            wid = d1["world_instance"]["world_instance_id"]
            rid = d1["run"]["robot_instance_id"]
            sid1 = d1["session"]["id"]
            ep1 = d1["session"]["epoch"]

            wc = hub.world_client(wid, rid)
            assert wc is not None
            sensors = wc.sensors()
            assert "camera:top" in sensors and "camera:wrist" in sensors

            caps = hub.world_controls.capabilities(sid1)
            cmd_names = [c["name"] for c in caps["commands"]]
            assert {"reset", "move_prop", "randomize_props", "rebuild"} <= set(cmd_names)

            # Live Tier 1 prop move & randomize without restarting the simulation!
            moved = hub.world_controls.invoke(
                sid1, "move_prop", {"prop": "snack", "dx_cm": 2.0, "dy_cm": -1.0, "yaw_deg": 20.0},
                instance_id=ep1, revision=caps["revision"],
            )
            assert moved["ok"] is True and moved["instance_id"] == ep1
            rand_res = hub.world_controls.invoke(
                sid1, "randomize_props", {"radius_cm": 3.0, "seed": 11},
                instance_id=ep1, revision=moved["revision"],
            )
            assert rand_res["ok"] is True and "snack" in rand_res["props"]

            # Cross-preset x-when violation rejected with HTTP 409 before stopping the running world.
            bad = client.post(
                f"/api/world-instances/{wid}/reconfigure",
                json={"world_configuration": {"preset": "hanoi-five", "snack": "cloth"}},
            )
            assert bad.status_code == 409

            projects, _ = services(hub)
            assert projects.worlds.check_health(force=True) == []
            assert projects.worlds.get(wid)["health"]["state"] == "healthy"

            # Reconfigure pick-place -> sort-snacks (with cloth chips + large table)
            rebuilt = client.post(
                f"/api/world-instances/{wid}/reconfigure",
                json={"world_configuration": {"preset": "sort-snacks", "chips": "cloth", "table_size": "large"}},
            )
            assert rebuilt.status_code == 200, rebuilt.text
            ep2 = rebuilt.json()["session"]["epoch"]
            sid2 = rebuilt.json()["session"]["id"]
            assert ep2 != ep1
            assert rebuilt.json()["project"]["world_configuration"] == {
                "preset": "sort-snacks",
                "chips": "cloth",
                "cookies": "cookie_box",
                "drink": "drink_can",
                "table_size": "large",
            }

            # Reconfigure sort-snacks -> hanoi-five via WorldControls rebuild
            caps2 = hub.world_controls.capabilities(sid2)
            wc_res = hub.world_controls.invoke(
                sid2, "rebuild", {"preset": "hanoi-five"}, instance_id=ep2, revision=caps2["revision"]
            )
            assert wc_res["ok"] is True
            ep3 = wc_res["session"]["epoch"]
            sid3 = wc_res["session"]["id"]
            assert ep3 != ep2
            caps3 = hub.world_controls.capabilities(sid3)
            cmd3 = {c["name"] for c in caps3["commands"]}
            assert "move_prop" in cmd3 and "randomize_props" not in cmd3

            # Reconfigure hanoi-five -> empty
            rebuilt_empty = client.post(
                f"/api/world-instances/{wid}/reconfigure",
                json={"world_configuration": {"preset": "empty"}},
            )
            assert rebuilt_empty.status_code == 200, rebuilt_empty.text
            sid4 = rebuilt_empty.json()["session"]["id"]
            cmd4 = {c["name"] for c in hub.world_controls.capabilities(sid4)["commands"]}
            assert "move_prop" not in cmd4 and "randomize_props" not in cmd4

            assert client.post(f"/api/world-instances/{wid}/stop").status_code == 200
            assert not hub.launcher.nodes
            assert client.delete(f"/api/world-instances/{wid}").status_code == 200
            assert client.delete(f"/api/projects/{p['id']}").status_code == 200
    finally:
        shutdown_projects(hub)
        hub.shutdown()


def test_quick_pair_mode_a_on_running_schemeless_session_binds_scheme(tmp_path, monkeypatch):
    """Mode A quick-pair on an already-running session with empty control_scheme must bind the scheme."""
    hub, app, _calls = _make_orchestration_env(tmp_path, monkeypatch)
    try:
        with TestClient(app) as client:
            projects, _ = services(hub)
            p = client.post(
                "/api/projects",
                json={"name": "Running Schemeless", "mode": "sim", "robot": "mobile-lekiwi", "world": "city-sandbox"},
            ).json()
            w = projects.worlds.create("city-sandbox", "mobile-lekiwi")
            wid = w["world_instance_id"]
            assert client.post(f"/api/world-instances/{wid}/start").status_code == 200
            added = client.post(f"/api/world-instances/{wid}/robots", json={"project_id": p["id"], "start_run": False})
            assert added.status_code == 200, added.text

            # Explicitly clear scheme before starting the run to simulate a scheme-less project.
            cur = client.get(f"/api/projects/{p['id']}").json()["project"]
            assert client.patch(
                f"/api/projects/{p['id']}",
                json={"expected_revision": cur["revision"], "scheme": ""},
            ).status_code == 200

            run_resp = client.post(f"/api/projects/{p['id']}/runs")
            assert run_resp.status_code == 200, run_resp.text
            sid = run_resp.json()["session"]["id"]
            assert hub.store.get(sid).control_scheme == ""

            qp = client.post(
                "/api/agent-connections/quick-pair",
                json={"name": "Late Pair Bot", "mode": "attach", "project_id": p["id"]},
            )
            assert qp.status_code == 200, qp.text
            bound_scheme = hub.store.get(sid).control_scheme
            assert bound_scheme, "Expected quick-pair to bind default scheme onto running session"
            assert projects.store.get(p["id"])["scheme"] == bound_scheme

            # Also verify healing when project.scheme is already set but session.control_scheme was blank.
            sess = hub.store.get(sid)
            sess.control_scheme = ""
            hub.store.save(sess)
            qp2 = client.post(
                "/api/agent-connections/quick-pair",
                json={"name": "Second Late Pair Bot", "mode": "attach", "project_id": p["id"]},
            )
            assert qp2.status_code == 200, qp2.text
            assert hub.store.get(sid).control_scheme == bound_scheme
    finally:
        shutdown_projects(hub)


def test_registry_multi_root_merge_preserves_bus_settings_and_world_metadata(tmp_path):
    """Later registry roots overriding a body/world must not drop configured bus settings or world metadata."""
    import yaml

    r1 = tmp_path / "installed"
    r2 = tmp_path / "extra"
    (r1 / "bodies" / "demo-bot").mkdir(parents=True)
    (r2 / "bodies" / "demo-bot").mkdir(parents=True)
    (r1 / "nerv-assets" / "demo-world").mkdir(parents=True)
    (r2 / "nerv-assets" / "demo-world").mkdir(parents=True)

    (r1 / "bodies" / "demo-bot" / "body.yaml").write_text(yaml.safe_dump({
        "name": "demo-bot",
        "family": "arm",
        "label": "Demo Bot",
        "buses": {
            "real": {
                "enabled": True,
                "kind": "serial",
                "python": "/installed/real/python",
                "settings": {"port": "/dev/ttyACM0", "cameras": {"top": 0}},
                "env": {"CUSTOM_VAR": "keep_me"},
            },
            "sim": {"enabled": True, "kind": "mujoco", "python": "/installed/sim/python"},
        },
    }), encoding="utf-8")
    (r2 / "bodies" / "demo-bot" / "body.yaml").write_text(yaml.safe_dump({
        "name": "demo-bot",
        "family": "arm",
        "label": "Demo Bot",
        "tagline": "Added in source",
        "buses": {
            "real": {"enabled": True, "kind": "serial", "settings": {}},
            "sim": {"enabled": True, "kind": "mujoco"},
        },
    }), encoding="utf-8")

    (r1 / "nerv-assets" / "demo-world" / "world.yaml").write_text(yaml.safe_dump({
        "name": "demo-world",
        "kind": "sim",
        "engine": "mujoco",
        "label": "Demo World",
        "label_zh": "示例世界",
        "description": "Rich description",
        "description_zh": "中文介绍",
        "cover": "/worlds/demo/cover.webp",
        "python": "/installed/sim/python",
        "env": {"ROS_DISTRO": "jazzy"},
        "supports": {"demo-bot": "scene.xml"},
    }), encoding="utf-8")
    (r2 / "nerv-assets" / "demo-world" / "world.yaml").write_text(yaml.safe_dump({
        "name": "demo-world",
        "kind": "sim",
        "engine": "mujoco",
        "label": "Demo World",
        "supports": {"demo-bot": "scene.xml"},
    }), encoding="utf-8")

    reg = Registry(roots=[str(r1), str(r2)])
    body = reg.body("demo-bot")
    assert body.tagline == "Added in source"
    assert body.buses["real"].python == "/installed/real/python"
    assert body.buses["real"].settings == {"port": "/dev/ttyACM0", "cameras": {"top": 0}}
    assert body.buses["real"].env == {"CUSTOM_VAR": "keep_me"}
    assert body.buses["sim"].python == "/installed/sim/python"

    world = reg.world("demo-world")
    assert world.python == "/installed/sim/python"
    assert world.label_zh == "示例世界"
    assert world.description == "Rich description"
    assert world.description_zh == "中文介绍"
    assert world.cover == "/worlds/demo/cover.webp"
    assert world.env == {"ROS_DISTRO": "jazzy"}


def test_web_mount_and_launcher_world_python_fallback(tmp_path, monkeypatch):
    """_WebMount must exclude /api/* for both HTTP and WebSocket scopes; _world_python_spec falls back when body is None."""
    from starlette.routing import Match
    from nerv.platform.server import _WebMount

    async def dummy_app(scope, receive, send):
        pass

    mount = _WebMount("/", app=dummy_app, name="web")
    for scope_type in ("http", "websocket"):
        assert mount.matches({"type": scope_type, "path": "/api"}) == (Match.NONE, {})
        assert mount.matches({"type": scope_type, "path": "/api/status"}) == (Match.NONE, {})
        assert mount.matches({"type": scope_type, "path": "/api-docs"})[0] == Match.FULL
        assert mount.matches({"type": scope_type, "path": "/index.html"})[0] == Match.FULL

    monkeypatch.setattr(paths, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(paths, "CACHE_DIR", str(tmp_path / "cache"))
    r1 = tmp_path / "reg"
    (r1 / "bodies" / "sim-bot").mkdir(parents=True)
    (r1 / "nerv-assets" / "sim-world").mkdir(parents=True)
    import yaml
    (r1 / "bodies" / "sim-bot" / "body.yaml").write_text(yaml.safe_dump({
        "name": "sim-bot",
        "family": "arm",
        "buses": {"sim": {"enabled": True, "kind": "mujoco", "python": "/custom/sim/python"}},
    }), encoding="utf-8")
    (r1 / "nerv-assets" / "sim-world" / "world.yaml").write_text(yaml.safe_dump({
        "name": "sim-world",
        "kind": "sim",
        "engine": "mujoco",
        "supports": {"sim-bot": "scene.xml"},
    }), encoding="utf-8")
    reg = Registry(roots=[str(r1)])
    from nerv.platform.launcher import Launcher
    launcher = Launcher(reg)
    assert launcher._world_python_spec(reg.world("sim-world"), None) == "/custom/sim/python"


def test_dev_home_manifest_policy_catalog_valid(tmp_path, monkeypatch):
    """Dev home release.json must embed valid schema-1 policy_catalog so /api/storage/policy-catalog never fails."""
    import importlib.util
    from nerv import policy_catalog
    from nerv.platform.storage_api import router as storage_router

    dev_spec = importlib.util.spec_from_file_location(
        "nerv_dev_script_test",
        Path(__file__).resolve().parents[1] / "scripts" / "dev.py",
    )
    assert dev_spec and dev_spec.loader
    dev_mod = importlib.util.module_from_spec(dev_spec)
    dev_spec.loader.exec_module(dev_mod)

    home = dev_mod.ensure_dev_home(tmp_path)
    manifest = json.loads((home / "release.json").read_text(encoding="utf-8"))
    entries = policy_catalog.entries(manifest)
    assert any(item["id"] == "g1-29dof-turn" for item in entries)

    monkeypatch.setattr(paths, "NERV_HOME", str(home))
    app = FastAPI()
    app.include_router(storage_router)
    client = TestClient(app)
    res = client.get("/api/storage/policy-catalog")
    assert res.status_code == 200
    assert any(p["id"] == "g1-29dof-turn" for p in res.json()["policies"])


def test_quick_pair_attach_persists_allow_control(tmp_path, monkeypatch):
    """Attach-mode quick-pair must persist allow_control onto sim robot_resource for control_acquire."""
    hub, app, _calls = _make_orchestration_env(tmp_path, monkeypatch)
    try:
        with TestClient(app) as client:
            _, core = services(hub)
            p1 = client.post(
                "/api/projects",
                json={"name": "Attach Allow", "mode": "sim", "robot": "arm-lerobot-so101", "world": "tabletop-workbench"},
            ).json()
            qp1 = client.post(
                "/api/agent-connections/quick-pair",
                json={"name": "Ext Allow", "mode": "attach", "project_id": p1["id"], "allow_control": True},
            )
            assert qp1.status_code == 200, qp1.text
            res1 = core.resources.for_project(p1["id"])
            assert res1 is not None and res1["allow_control"] is True

            p2 = client.post(
                "/api/projects",
                json={"name": "Attach Deny", "mode": "sim", "robot": "arm-lerobot-so101", "world": "tabletop-workbench"},
            ).json()
            qp2 = client.post(
                "/api/agent-connections/quick-pair",
                json={"name": "Ext Deny", "mode": "attach", "project_id": p2["id"], "allow_control": False},
            )
            assert qp2.status_code == 200, qp2.text
            res2 = core.resources.for_project(p2["id"])
            assert res2 is not None and res2["allow_control"] is False
    finally:
        shutdown_projects(hub)





