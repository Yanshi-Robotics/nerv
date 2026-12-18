"""The trust store is bound to what a node says, not to where it answers from."""
from nerv.nerve.body import KIND_PRIMITIVE, ToolSpec
from nerv.platform import trust


def _tools(desc="move"):
    return [ToolSpec("go", desc, {"type": "object", "properties": {}}, KIND_PRIMITIVE)]


def test_same_node_on_another_port_stays_trusted(tmp_path, monkeypatch):
    monkeypatch.delenv(trust.TRUST_ALL_ENV, raising=False)
    store = trust.TrustStore(str(tmp_path / "trust.json"))
    assert store.check("body:x", _tools(), "hi", url="http://127.0.0.1:8114").state == trust.UNKNOWN
    store.approve("body:x", _tools(), "hi", "x", url="http://127.0.0.1:8114")
    again = trust.TrustStore(str(tmp_path / "trust.json"))          # reloaded from disk
    d = again.check("body:x", _tools(), "hi", url="http://127.0.0.1:8117")   # the launcher moved it
    assert d.state == trust.TRUSTED, d
    d = again.check("body:x", _tools("MOVE FAST"), "hi", url="http://127.0.0.1:8117")
    assert d.state == trust.CHANGED and any("description changed" in c for c in d.changes)
    assert again.check("tool:x", _tools(), "hi").state == trust.UNKNOWN   # identity includes the kind


def test_url_keyed_v1_store_is_dropped_not_misread(tmp_path, monkeypatch):
    monkeypatch.delenv(trust.TRUST_ALL_ENV, raising=False)
    p = tmp_path / "trust.json"
    p.write_text('{"version": 1, "nodes": {"http://127.0.0.1:8114": {"hash": "x", "manifest": {}}}}')
    store = trust.TrustStore(str(p))
    assert store.list_approved() == {}
    assert store.check("body:x", _tools(), "hi").state == trust.UNKNOWN


def test_access_permission_matches_the_viewed_manifest(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from nerv.platform.client import RemoteBody
    monkeypatch.delenv(trust.TRUST_ALL_ENV, raising=False)
    client = RemoteBody("fixture", "http://unused")
    store = trust.TrustStore(str(tmp_path / "trust.json"))
    reviewed = trust.manifest_hash(trust.manifest("http://unused", _tools(), "hi"))
    monkeypatch.setattr(client, "raw_capabilities", lambda: SimpleNamespace(operations=_tools("changed"), guidance="hi"))
    import pytest
    with pytest.raises(ValueError, match="changed"):
        client.approve(store, expected_hash=reviewed)
    assert not store.list_approved()


def test_managed_runtime_uses_profile_mode_trust_key_while_attached_keeps_instance_key(tmp_path, monkeypatch):
    from nerv.platform.hub import Nerv
    from nerv.platform.launcher import NodeHandle
    from nerv.platform.session import SessionStore

    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    hub.launcher.nodes["body:robot_abc"] = NodeHandle(
        kind="body",
        name="body:robot_abc",
        url="http://127.0.0.1:8115",
        attached=False,
        meta={"robot_profile": "mobile-lekiwi", "mode": "sim"},
    )
    hub.launcher.nodes["body:robot_ext"] = NodeHandle(
        kind="body",
        name="body:robot_ext",
        url="http://127.0.0.1:8116",
        attached=True,
        meta={"robot_profile": "mobile-lekiwi", "mode": "sim"},
    )
    managed = hub.body_client("robot_abc")
    attached = hub.body_client("robot_ext")
    assert managed.key == "body:robot_abc"
    assert managed.trust_key == "body:mobile-lekiwi:sim"
    assert attached.key == "body:robot_ext"
    assert attached.trust_key == "body:robot_ext"


def test_trust_store_concurrent_approvals_do_not_drop_entries(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.delenv(trust.TRUST_ALL_ENV, raising=False)
    path = str(tmp_path / "trust.json")

    def approve_one(idx: int) -> None:
        store = trust.TrustStore(path)
        store.approve(f"body:robot_{idx}:sim", _tools(f"move-{idx}"), f"guide-{idx}", f"robot_{idx}")

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(approve_one, range(12)))

    final = trust.TrustStore(path).list_approved()
    assert len(final) == 12
    assert set(final) == {f"body:robot_{idx}:sim" for idx in range(12)}


def test_supervised_acceptance_matches_robot_profile_for_instance_named_body(tmp_path, monkeypatch):
    import sys
    from nerv import paths
    from nerv.platform.launcher import Launcher, NodeHandle
    from nerv.platform.registry.schema import BodySpec
    from nerv_runtime_sdk.contracts import CONTROL_TRANSPORT, PROTOCOL_MAJOR

    monkeypatch.setattr(paths, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(paths, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(paths, "node_coordination_dir", lambda: str(tmp_path / "coord"))
    monkeypatch.delenv("NERV_ALLOW_UNVERIFIED", raising=False)

    launcher = Launcher(None)
    launcher.supervised_acceptance = {("arm-lerobot-so101", "real")}
    body = BodySpec(
        name="robot_instance_1",
        family="arm",
        buses={"real": {"kind": "lerobot", "provider": "lerobot0.6.1", "verified": False, "python": sys.executable}},
    )
    spawned = NodeHandle(
        "body",
        "body:robot_instance_1",
        "http://127.0.0.1:8120",
        meta={"protocol_major": PROTOCOL_MAJOR, "control_transport": CONTROL_TRANSPORT},
    )
    monkeypatch.setattr(launcher, "_free_port", lambda: 8120)
    monkeypatch.setattr(launcher, "_spawn", lambda *a, **k: spawned)
    handle = launcher.ensure_runtime(body, "real", robot_profile="arm-lerobot-so101")
    assert handle.meta["robot_profile"] == "arm-lerobot-so101"
    assert handle.meta["mode"] == "real"


def test_wait_health_preserves_host_assigned_profile_mode_and_scene_metadata(monkeypatch):
    import httpx
    from nerv.platform.launcher import Launcher, NodeHandle

    launcher = Launcher(None)
    handle = NodeHandle(
        kind="body",
        name="body:robot_1",
        url="http://127.0.0.1:8120",
        attached=False,
        launch_token="tok-1",
        meta={"robot_profile": "arm-lerobot-so101", "mode": "real", "scene": "apt", "shared_owner": "shared_world:w1"},
    )
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *_a, **_kw: httpx.Response(200, json={"ok": True, "launch_token": "tok-1", "world": ""}),
    )
    launcher._wait_health(handle)
    assert handle.meta["robot_profile"] == "arm-lerobot-so101"
    assert handle.meta["mode"] == "real"
    assert handle.meta["scene"] == "apt"
    assert handle.meta["shared_owner"] == "shared_world:w1"


def test_trust_store_same_instance_threads_and_multiprocess_do_not_drop_entries(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.delenv(trust.TRUST_ALL_ENV, raising=False)
    path = str(tmp_path / "nested" / "trust.json")
    worker_code = (
        "import sys\n"
        "from nerv.platform import trust\n"
        "from nerv.nerve.body import KIND_PRIMITIVE, ToolSpec\n"
        "path, pidx = sys.argv[1], int(sys.argv[2])\n"
        "for i in range(4):\n"
        "    trust.TrustStore(path).approve(f'body:p{pidx}_{i}:sim', "
        "[ToolSpec('go', f'd{pidx}_{i}', {}, KIND_PRIMITIVE)], f'g{pidx}_{i}')\n"
    )
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    procs = [subprocess.Popen([sys.executable, "-c", worker_code, path, str(p)], env=env) for p in range(4)]
    for pr in procs:
        assert pr.wait(timeout=30) == 0

    shared = trust.TrustStore(path)

    def approve_thread(idx: int) -> None:
        shared.approve(f"body:th_{idx}:real", _tools(f"t-{idx}"), f"gt-{idx}")

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(approve_thread, range(12)))

    approved = trust.TrustStore(path).list_approved()
    assert len(approved) == 28


def test_trust_store_cache_hits_avoid_filelock_and_json_load_and_handle_same_mtime(tmp_path, monkeypatch):
    import json
    import os
    from filelock import FileLock

    monkeypatch.delenv(trust.TRUST_ALL_ENV, raising=False)
    path = str(tmp_path / "trust.json")
    writer = trust.TrustStore(path)
    writer.approve("body:cached:sim", _tools("v1"), "guide")

    lock_calls = 0
    json_load_calls = 0
    orig_acquire = FileLock.acquire
    orig_json_load = json.load

    def spy_acquire(self, *a, **kw):
        nonlocal lock_calls
        lock_calls += 1
        return orig_acquire(self, *a, **kw)

    def spy_json_load(*a, **kw):
        nonlocal json_load_calls
        json_load_calls += 1
        return orig_json_load(*a, **kw)

    monkeypatch.setattr(FileLock, "acquire", spy_acquire)
    monkeypatch.setattr(json, "load", spy_json_load)

    reader = trust.TrustStore(path)
    for _ in range(5):
        assert reader.check("body:cached:sim", _tools("v1"), "guide").state == trust.TRUSTED
        assert reader.approved_record("body:cached:sim") is not None
        assert "body:cached:sim" in reader.list_approved()
        assert trust.TrustStore(path).check("body:cached:sim", _tools("v1"), "guide").state == trust.TRUSTED

    assert lock_calls == 0
    assert json_load_calls == 0

    # Even if stat signature appears unchanged, approve()/revoke() bump generation and invalidate instantly.
    monkeypatch.setattr(trust, "_stat_sig", lambda _p: (101, 1000, 123))
    writer.approve("body:cached:sim", _tools("v2"), "guide")
    assert reader.check("body:cached:sim", _tools("v2"), "guide").state == trust.TRUSTED
    assert reader.check("body:cached:sim", _tools("v1"), "guide").state == trust.CHANGED
    assert writer.revoke("body:cached:sim") is True
    assert reader.check("body:cached:sim", _tools("v2"), "guide").state == trust.UNKNOWN

    # Unpatched external file replacement with distinct stat triggers reload.
    monkeypatch.undo()
    monkeypatch.delenv(trust.TRUST_ALL_ENV, raising=False)
    ext_payload = {
        "version": trust.STORE_VERSION,
        "nodes": {
            "body:ext:sim": {
                "hash": trust.manifest_hash(trust.manifest("", _tools("ext"), "g-ext")),
                "label": "ext",
                "manifest": trust.manifest("", _tools("ext"), "g-ext"),
            }
        },
    }
    ext_tmp = str(tmp_path / "ext.tmp")
    with open(ext_tmp, "w", encoding="utf-8") as fh:
        json.dump(ext_payload, fh)
    os.replace(ext_tmp, path)
    assert reader.check("body:ext:sim", _tools("ext"), "g-ext").state == trust.TRUSTED
