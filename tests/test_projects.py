"""Project persistence and lifecycle checks; no device or model is used."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nerv.platform.projects import ProjectService, ProjectStore
from nerv.platform.session import SessionStore


def test_project_is_configuration_and_revisions_are_immutable(tmp_path):
    store = ProjectStore(tmp_path / "projects")
    project = store.create({"name": "Test", "mode": "sim"})
    updated = store.update(project["id"], {"expected_revision": 1, "name": "Updated"})
    assert updated["revision"] == 2
    assert '"name": "Test"' in (store.root / project["id"] / "revisions/1.json").read_text()
    assert not store.runs(project["id"])
    with pytest.raises(ValueError, match="reload"):
        store.update(project["id"], {"expected_revision": 1, "name": "Stale"})
    with pytest.raises(ValueError, match="separate project"):
        store.update(project["id"], {"expected_revision": 2, "mode": "real"})


@pytest.mark.parametrize("payload", [
    {"name": "Test", "mode": "sim2real"},
    {"name": "Test", "mode": "sim", "execution": "wam"},
    {"name": "Test", "mode": "sim", "path": "/elsewhere"},
    {"name": "Test", "mode": "sim", "view_layout": {"width": float("nan")}},
    {"name": " ", "mode": "real"},
])
def test_invalid_project_has_no_partial_record(tmp_path, payload):
    store = ProjectStore(tmp_path / "projects")
    with pytest.raises(ValueError):
        store.create(payload)
    assert store.list() == []


def test_host_restart_interrupts_metadata_without_device_calls(tmp_path):
    hub = Mock()
    store = ProjectStore(tmp_path / "projects")
    project = store.create({"name": "Test", "mode": "sim"})
    store.save_run(project["id"], {"id": "r_test", "status": "running", "created_at": 1})
    service = ProjectService(hub, store.root)
    assert service.active_run(project["id"]) is None
    assert service.get(project["id"])["runs"][0]["status"] == "interrupted"
    assert not hub.mock_calls


def test_real_start_requires_operator_before_any_side_effect(tmp_path):
    hub = Mock()
    service = ProjectService(hub, tmp_path / "projects")
    project = service.store.create({"name": "Real", "mode": "real", "robot": "fixture"})
    with pytest.raises(ValueError, match="person"):
        service.create_run(project["id"])
    assert service.store.runs(project["id"]) == []
    assert not hub.mock_calls


def test_start_pins_revision_and_repeated_start_reattaches(tmp_path):
    sessions = SessionStore(str(tmp_path / "sessions"))
    hub = Mock(store=sessions)
    hub.launcher.nodes = {}
    hub.registry = SimpleNamespace(bodies={"fixture": object()}, worlds={})
    hub._control_error.return_value = None
    def create(*args, **kwargs):
        session, _ = sessions.new("operator", "fixture", None)
        session.mode = "real"
        sessions.save(session)
        return session.summary()
    hub.new_session.side_effect = create
    service = ProjectService(hub, tmp_path / "projects")
    project = service.store.create({"name": "Real", "mode": "real", "robot": "fixture"})
    started = service.create_run(project["id"], operator=True)
    service.store.update(project["id"], {"expected_revision": 1, "name": "Changed"})
    assert service.create_run(project["id"], operator=True)["run"]["id"] == started["run"]["id"]
    assert started["run"]["snapshot"]["name"] == "Real"
    assert hub.new_session.call_count == 1


def test_bad_ids_cannot_escape_store(tmp_path):
    store = ProjectStore(tmp_path / "projects")
    for value in ("../escape", "/absolute", "a/b"):
        with pytest.raises(ValueError):
            store.get(value)


def test_world_mode_cannot_bypass_real_operator_boundary(tmp_path):
    hub = Mock()
    world = SimpleNamespace(kind="real")
    hub.registry = SimpleNamespace(bodies={"fixture": object()}, worlds={"physical": world}, world=lambda _: world)
    service = ProjectService(hub, tmp_path / "projects")
    project = service.store.create({"name": "Invalid", "mode": "sim", "robot": "fixture", "world": "physical"})
    with pytest.raises(ValueError, match="world_mode_mismatch"):
        service.create_run(project["id"])
    assert not hub.new_session.called
    assert service.store.runs(project["id"]) == []


def test_project_fields_written_in_initial_session_metadata(tmp_path):
    store = SessionStore(str(tmp_path))
    session, _ = store.new("operator", "fixture", None, project_id="p_test", run_id="r_test", project_revision=3, mode="real")
    first = store.memory(session.id).events()[0]["data"]
    assert (first["project_id"], first["run_id"], first["project_revision"], first["mode"]) == ("p_test", "r_test", 3, "real")


def test_project_pins_scheme_revision_and_new_choice_resolves_its_own_version(tmp_path):
    from nerv.platform.control_schemes import SchemeStore
    hub = Mock(schemes=SchemeStore(tmp_path / "schemes"))
    first = hub.schemes.save({"name": "First", "robot": "fixture", "mode": "sim", "template": "external_vlm", "actions": ["move"]})
    first = hub.schemes.save(first.model_dump())
    service = ProjectService(hub, tmp_path / "projects")
    project = service.create({"name": "Pinned", "mode": "sim", "robot": "fixture", "scheme": first.id})
    assert project["scheme_revision"] == 2
    second = hub.schemes.save({"name": "Second", "robot": "fixture", "mode": "sim", "template": "external_vlm", "actions": ["move"]})
    updated = service.update(project["id"], {"expected_revision": 1, "scheme": second.id})
    assert updated["scheme_revision"] == 1
    hub.schemes.save(second.model_dump())
    assert service.store.get(project["id"])["scheme_revision"] == 1
    pinned = service.update(project["id"], {"expected_revision": 2, "scheme_revision": 0})
    assert pinned["scheme_revision"] == 2
    for patch in ({"robot": "different"}, {"execution": "act"}):
        with pytest.raises(ValueError, match="does not match"):
            service.update(project["id"], {"expected_revision": 3, **patch})
    assert service.store.get(project["id"])["revision"] == 3


def test_legacy_stop_ends_project_and_uses_producer_epoch(tmp_path):
    sessions = SessionStore(str(tmp_path / "sessions"))
    hub = Mock(store=sessions)
    hub.tasks.cancel.return_value = {"ok": True}
    hub.launcher.nodes = {"body:fixture": SimpleNamespace(meta={"epoch": "producer-epoch"})}
    service = ProjectService(hub, tmp_path / "projects")
    project = service.store.create({"name": "Stop", "mode": "sim", "robot": "fixture", "world": "world"})
    session, _ = sessions.new("operator", "fixture", "world", epoch="world-epoch",
                              project_id=project["id"], run_id="r_one")
    service.store.save_run(project["id"], {"id": "r_one", "status": "running", "created_at": 1,
                                           "session_id": session.id})
    with pytest.raises(ValueError, match="changed"):
        service.stop_simulation("body:fixture", "world", "old-epoch", session.id)
    hub.tasks.cancel.assert_not_called()
    result = service.stop_simulation("body:fixture", "world", "producer-epoch", session.id)
    assert result["run"]["status"] == "ended" and service.active_run(project["id"]) is None
    hub.stop_simulation.assert_called_once_with("body:fixture", "world", "producer-epoch", session.id)
