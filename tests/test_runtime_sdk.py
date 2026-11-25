"""Runtime protocol fixtures are software tests, not robot demonstrations."""
import subprocess
import sys
import threading
import time

import pytest

from nerv_runtime_sdk.contracts import RuntimeManifest
from nerv_runtime_sdk.control import DispatchAuthority, ManagedExecutions
from nerv.platform.registry.schema import BodySpec


def test_dispatch_generation_rejects_late_action():
    dispatch = DispatchAuthority()
    dispatch.enable(True)
    token = dispatch.token()
    dispatch.revoke()
    sent = []
    with pytest.raises(InterruptedError):
        dispatch.write(token, lambda: sent.append("late"))
    assert sent == []


def test_cancel_during_inference_stops_dispatch_and_holds_once():
    dispatch = DispatchAuthority()
    dispatch.enable(True)
    manager = ManagedExecutions(dispatch, supervision_timeout_s=1, cancel_timeout_s=0.01, poll_s=0.01)
    entered, finish = threading.Event(), threading.Event()
    writes = []
    manager.on_stop = lambda: writes.append("hold")

    def operation(token, _stop):
        entered.set()
        assert finish.wait(2)
        dispatch.write(token, lambda: writes.append("late-policy-action"))

    state = manager.start("fixture", operation)
    assert entered.wait(1)
    assert manager.cancel(state["execution_id"])["dispatch_stopped"]
    with pytest.raises(RuntimeError, match="another execution"):
        manager.start("second", operation)
    finish.set()
    manager.wait(state["execution_id"], 1)
    assert writes == ["hold"]


def test_preparation_cannot_start_after_cancel():
    dispatch = DispatchAuthority()
    dispatch.enable(True)
    token = dispatch.token()
    dispatch.revoke()
    manager = ManagedExecutions(dispatch, supervision_timeout_s=1, cancel_timeout_s=0.01, poll_s=0.01)
    with pytest.raises(InterruptedError):
        manager.start("stale-start", lambda *_: {}, expected_token=token)


def test_watchdog_terminates_without_cloud_or_camera_requests():
    dispatch = DispatchAuthority()
    dispatch.enable(True)
    manager = ManagedExecutions(dispatch, supervision_timeout_s=0.04, cancel_timeout_s=0.02, poll_s=0.005)
    manager.start("fixture", lambda token, stop: stop.wait(1))
    deadline = time.monotonic() + 1
    while manager.status()["running"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert manager.status()["stop_reason"] == "supervision_lost"
    assert not manager.status()["running"]


def test_provider_discovery_imports_no_native_robot_or_tensor_sdk():
    code = "from nerv_runtime_sdk.worker import discover; import sys; print(discover()); assert 'lerobot' not in sys.modules; assert 'torch' not in sys.modules; assert 'mujoco' not in sys.modules"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "lerobot0.6.1" in result.stdout


def test_external_family_and_protocol_negotiation():
    profile = BodySpec(name="external", family="warehouse-cart", buses={"real": {"kind": "vendor", "provider": "external"}})
    assert profile.family == "warehouse-cart"
    with pytest.raises(ValueError, match="incompatible"):
        RuntimeManifest(id="bad", version="1", protocol_major=99).check_protocol()


@pytest.mark.parametrize(("cors_payload", "allowed_origin"), [
    ({"cors_origins": ["http://localhost:8175", "http://127.0.0.1:8175"]}, "http://127.0.0.1:8175"),
    ({"cors_origin": "http://localhost:8170"}, "http://localhost:8170"),
])
def test_worker_cors_origins_list_and_legacy_fallback(tmp_path, monkeypatch, cors_payload, allowed_origin):
    import json
    import uvicorn
    from fastapi.testclient import TestClient
    from nerv_runtime_sdk import worker

    class _DummyRuntime:
        name = "dummy"
        family = "arm"
        version = "0.1"
        held = False

        def actions(self):
            return []

        def observe(self):
            return {}, []

        def invoke(self, name, *, _progress=None, **args):
            return {"ok": True}

        def status(self):
            return {"family": "arm", "held": False}

        def stream_jpeg(self):
            return None

        def sensor_names(self):
            return []

        def config_options(self):
            return []

        def set_option(self, key, value):
            return {}

        def hold(self, reason="operator"):
            return {"held": True}

        def release(self):
            return {"held": False}

        def close(self):
            pass

    class _DummyProvider:
        def describe(self):
            return RuntimeManifest(id="dummy", version="0.1")

        def create(self, profile, binding):
            return _DummyRuntime()

    class _Entry:
        def load(self):
            return _DummyProvider

    cfg = tmp_path / "worker.json"
    cfg.write_text(json.dumps({
        "profile": {"id": "dummy", "name": "dummy", "family": "arm"},
        "binding": {"id": "bind-1", "profile_id": "dummy", "provider": "dummy", "mode": "sim", "world": "demo"},
        "stream_fps": 10.0,
        **cors_payload,
    }))
    captured = []
    monkeypatch.setattr(worker, "providers", lambda: {"dummy": _Entry()})
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured.append(app))
    assert worker.main(["serve", "--provider", "dummy", "--configuration", str(cfg), "--host", "127.0.0.1", "--port", "0"]) == 0
    with TestClient(captured[0]) as client:
        allowed = client.options("/health", headers={
            "Origin": allowed_origin, "Access-Control-Request-Method": "GET"})
        assert allowed.status_code == 200
        assert allowed.headers["access-control-allow-origin"] == allowed_origin
        denied = client.options("/health", headers={
            "Origin": "http://unapproved.example", "Access-Control-Request-Method": "GET"})
        assert denied.status_code == 400
