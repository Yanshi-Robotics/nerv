"""CPU regression tests for journal recovery and execution ownership."""
import threading
from types import SimpleNamespace

import pytest

from nerv.nerve.body import KIND_PRIMITIVE, KIND_READ
from nerv.platform.hub import Nerv
from nerv.platform.session import SessionStore
from nerv_runtime_sdk.control import DispatchAuthority, ManagedExecutions, StopFlag
from nerv_runtime_sdk.node import BodyNode


class FakeArm:
    name, family, version = "fake-arm", "arm", "t"

    def __init__(self):
        self.angle = 0.0
        self.calls = []
        self.held = False
        self.hold_reason = ""

    def actions(self):
        return [
            {"name": "read_angle", "kind": KIND_READ, "description": "read",
             "parameters": {"type": "object", "properties": {}}},
            {"name": "set_angle", "kind": KIND_PRIMITIVE, "description": "set",
             "parameters": {"type": "object",
                            "properties": {"deg": {"type": "number", "minimum": -90, "maximum": 90}},
                            "required": ["deg"]}},
        ]

    def invoke(self, name, *, _progress=None, **args):
        self.calls.append((name, args))
        if name == "read_angle":
            return {"ok": True, "message": f"angle {self.angle}", "data": {"angle": self.angle}}
        self.angle = float(args["deg"])
        return {"ok": True, "message": f"set to {self.angle}", "data": {"angle": self.angle}}

    def status(self):
        return {"angle": self.angle}

    def hold(self, reason="operator"):
        self.held, self.hold_reason = True, reason
        return {"ok": True, "message": f"holding ({reason})", "held": True, "reason": reason}


def test_snapshot_failure_does_not_hide_journal(tmp_path, monkeypatch):
    store = SessionStore(str(tmp_path))
    with monkeypatch.context() as patch:
        patch.setattr("nerv.platform.session.store.os.replace", lambda *_: (_ for _ in ()).throw(OSError("disk")))
        with pytest.raises(OSError):
            store.new("test", None, None)
    recovered = store.all()
    assert len(recovered) == 1 and store.exists(recovered[0].id)


def test_old_turn_never_inherits_replacement_token(tmp_path):
    store = SessionStore(str(tmp_path))
    session, _ = store.new("mock", None, None)
    hub = Nerv(store=store)
    old, new = threading.Event(), threading.Event()
    hub._runs[session.id] = new
    turn = hub._turn(session.id, lambda _: None, old, operator=True)
    old.set()
    assert not turn.is_current()


def test_cancel_finalization_blocks_new_start_until_its_hold_is_done():
    dispatch = DispatchAuthority()
    dispatch.enable(True)
    manager = ManagedExecutions(dispatch, supervision_timeout_s=2, cancel_timeout_s=.01, poll_s=.01)
    holding, finish_hold, finish_inference = threading.Event(), threading.Event(), threading.Event()
    holds = []

    def hold():
        holding.set()
        assert finish_hold.wait(2)
        holds.append("held-old")

    manager.on_stop = hold
    old = manager.start("old", lambda *_: finish_inference.wait(2))
    canceller = threading.Thread(target=lambda: manager.cancel(old["execution_id"]), daemon=True)
    canceller.start()
    started: list[dict] = []
    start_done = threading.Event()
    starter = None
    try:
        assert holding.wait(1)
        # status() and supervise() remain non-blocking while hardware on_stop() holds _finalizer_lock.
        assert manager.status()["execution_id"] == old["execution_id"]
        manager.supervise()
        # Let the old worker finish so only the in-flight on_stop() finalizer can block a new start.
        finish_inference.set()
        if manager._worker:
            manager._worker.join(1)
        # A concurrent start() must wait for _finalizer_lock until the old hold finishes.
        def try_start():
            try:
                started.append(manager.start("new", lambda token, stop: stop.wait(1)))
            finally:
                start_done.set()

        starter = threading.Thread(target=try_start, daemon=True)
        starter.start()
        assert not start_done.wait(0.08)
        assert holds == []
        finish_hold.set()
        canceller.join(2)
        assert start_done.wait(2)
        assert len(started) == 1 and started[0]["running"]
        assert holds == ["held-old"]
        manager.on_stop = lambda: holds.append("held-new")
        manager.cancel(started[0]["execution_id"])
    finally:
        finish_hold.set()
        finish_inference.set()
        canceller.join(2)
        if starter is not None:
            starter.join(2)


def test_late_control_request_rejected_after_stop_and_after_new_claim():
    impl = FakeArm()
    node = BodyNode(impl, guidance="fixture", stop=StopFlag(), armed=True, require_control=True)
    node._control_token = "old"
    node.invalidate_control()
    node._control_token = "new"
    with pytest.raises(InterruptedError):
        node.invoke("set_angle", deg=10, _nerv_control="old")
    assert impl.calls == []


def test_builtin_cancel_reaches_its_actual_runner():
    from nerv.runtime.builtin import BuiltinRuntime
    runtime = BuiltinRuntime(SimpleNamespace(id="fixture", family="test"), None)
    reasons = []
    def hold(reason):
        reasons.append(reason)
        return {'ok': False, 'stop_confirmed': False, 'stop_state': 'stop_unconfirmed'}
    runtime._impl = SimpleNamespace(hold=hold)
    runtime.stop = StopFlag()
    result = runtime.cancel_current()
    assert runtime.stop.is_set() and reasons == ['cancelled']
    assert result['accepted'] and result['dispatch_revoked']
    assert not result['ok'] and not result['stop_confirmed']


def test_delayed_control_claim_cannot_replace_new_generation():
    from fastapi.testclient import TestClient
    from nerv_runtime_sdk.node import build_app
    node = BodyNode(FakeArm(), guidance="fixture", stop=StopFlag(), armed=True, require_control=True)
    with TestClient(build_app(node, [])) as client:
        assert client.post("/control/claim", json={"owner":"controller", "generation":2, "token":"new", "allowed_actions":["set_angle"], "max_runtime_s":60, "action_budget":1}).json()["ok"]
        assert not client.post("/control/claim", json={"owner":"controller", "generation":1, "token":"old", "allowed_actions":["set_angle"], "max_runtime_s":60, "action_budget":1}).json()["ok"]
        assert node._control_token == "new"


def test_installed_package_versions_match_source():
    from importlib.metadata import PackageNotFoundError, requires, version
    from pathlib import Path
    import tomllib
    import nerv
    from nerv import __version__
    assert version("nerv") == __version__
    # Host UI/provider releases do not change the independently installed wire SDK.
    dependency = f"nerv-runtime-sdk=={version('nerv-runtime-sdk')}"
    assert dependency in requires("nerv")
    assert dependency in requires("nerv-runtime-lerobot")
    try:
        assert dependency in requires("nerv-runtime-ros2")
    except PackageNotFoundError:
        # Older host builders (<0.9.5) do not install nerv-runtime-ros2 into the
        # host validation venv; fall back to checking the packaged source manifest.
        ros2_manifest = Path(nerv.__file__).resolve().parents[2] / "packages/nerv-runtime-ros2/pyproject.toml"
        if not ros2_manifest.is_file():
            raise
        project = tomllib.loads(ros2_manifest.read_text(encoding="utf-8"))["project"]
        assert project["version"] == __version__
        assert dependency in project["dependencies"]
