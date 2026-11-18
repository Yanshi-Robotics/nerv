"""Speech dispatch and cancellation use explicit CPU fixtures and no microphone or robot."""
import asyncio
import json
import sys
import threading
import uuid
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from nerv import config
from nerv.platform import speech
from nerv_runtime_lerobot.manage import inspect_checkpoint
from nerv_runtime_lerobot.standard import CHANNELS
from test_lerobot_adapter import runtime_fixture
from test_standard_product import checkpoint


def test_unbound_checkpoint_cannot_be_imported(tmp_path):
    root = checkpoint(tmp_path / "model")
    config_path = root / "config.json"
    config_path.write_text(json.dumps({**json.loads(config_path.read_text()), "type": "smolvla"}))
    catalog = root / "task-instructions.json"
    catalog.write_text(json.dumps([{"instruction": "A", "speech_aliases": ["x"]},
                                  {"instruction": "B", "speech_aliases": ["x"]}]))
    with pytest.raises(ValueError, match="identify one"):
        inspect_checkpoint(root, True)
    catalog.write_text(json.dumps([{"instruction": "A", "speech_aliases": ["x"]}]))
    (root / "vlm-assets").mkdir()
    (root / "vlm-assets/config.json").write_text("{}")
    with pytest.raises(FileNotFoundError, match="handover-contract"):
        inspect_checkpoint(root, True)


def test_confirmed_instruction_remains_bound_and_late_action_is_discarded(monkeypatch):
    monkeypatch.setattr("nerv_runtime_lerobot.policy.artifact_files", lambda _: None)
    runtime, writes = runtime_fixture()
    task = "把南瓜仁酥递给我。"
    name = "evaluated_handover"
    cameras = {"wrist": {"rotation": 180}, "top": {"rotation": 0}}
    runtime._device.preparation["camera_colors"] = dict.fromkeys(cameras, "rgb")
    runtime._device.preparation["camera_convention"] = cameras
    runtime._artifacts[name] = {"task_instructions": [task], "task_aliases": {"南瓜仁酥": task},
                                "sha256": {"model.safetensors": "fixture"}, "camera_convention": cameras,
                                "execution": {"policy_device": "cpu"}}
    started, release = threading.Event(), threading.Event()
    received = []

    def infer(raw, *, task):
        received.append(task)
        started.set()
        assert release.wait(2)
        return dict.fromkeys(CHANNELS, 1.0)

    runtime._runner = SimpleNamespace(action=infer, reset=lambda: None)
    runtime._policy_id = name
    confirm = str(uuid.uuid4())
    with pytest.raises(ValueError, match="registered task"):
        runtime.invoke(name, task="南瓜仁酥")
    with pytest.raises(ValueError, match="does not match"):
        runtime.invoke(name, task=task, confirmation_id=confirm, spoken_text="南瓜人素")
    receipt = runtime.invoke(name, task=task, confirmation_id=confirm, spoken_text="南瓜仁酥。")["data"]
    assert started.wait(1) and received == [task]
    assert receipt["checkpoint_sha256"] == "fixture" and receipt["spoken_text"] == "南瓜仁酥。"
    with pytest.raises(ValueError, match="already used"):
        runtime.invoke(name, task=task, confirmation_id=confirm, spoken_text="南瓜仁酥")
    runtime.cancel_current("operator_takeover")
    release.set()
    runtime.execution.wait(receipt["execution_id"], 1)
    assert writes == [{"joint.pos": 1.0}]
    runtime._device.preparation["camera_convention"] = {}
    with pytest.raises(ValueError, match="camera views"):
        runtime.invoke(name, task=task)


class Request:
    def __init__(self, body):
        self.body = body
        self.headers = {"content-type": "application/octet-stream"}

    async def stream(self):
        yield self.body


@pytest.fixture
def local_asr(tmp_path, monkeypatch):
    (tmp_path / "model.bin").write_bytes(b"fixture")
    monkeypatch.setattr(config, "ASR_MODEL", str(tmp_path))
    monkeypatch.setattr(config, "ASR_PYTHON", sys.executable)


def test_voice_transcribes_only_with_local_worker(local_asr, monkeypatch):
    async def communicate(samples):
        assert samples == b"\0\0"
        return "小麻花。".encode(), b""

    async def worker(executable, isolated, script, model, **kwargs):
        assert (executable, isolated, script) == (sys.executable, "-I", speech.__file__)
        assert model == config.ASR_MODEL and "NERV_ASR_MODEL" not in kwargs["env"]
        return SimpleNamespace(communicate=communicate, returncode=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", worker)
    assert asyncio.run(speech.transcribe_request(Request(b"\0\0"))) == {"transcript": "小麻花。"}


@pytest.mark.parametrize(("payload", "status"), [(b"", 422), (b"x", 422), (b"x" * (speech.MAX_BYTES + 1), 413)])
def test_invalid_audio_never_starts_asr(local_asr, payload, status):
    with pytest.raises(HTTPException) as error:
        asyncio.run(speech.transcribe_request(Request(payload)))
    assert error.value.status_code == status


def test_deadline_crossed_during_inference_never_writes(monkeypatch):
    runtime, writes = runtime_fixture()
    monkeypatch.setattr("nerv_runtime_lerobot.policy.artifact_files", lambda _: None)
    started, release = threading.Event(), threading.Event()
    runtime.settings["max_runtime_s"] = 0.01
    def infer(raw):
        started.set()
        assert release.wait(2)
        return {"joint.pos": 42}
    runtime._runner = SimpleNamespace(action=infer, reset=lambda: None)
    runtime._policy_id = "snack_into_box"
    receipt = runtime.invoke("snack_into_box")["data"]
    assert started.wait(1)
    threading.Event().wait(0.03)
    release.set()
    runtime.execution.wait(receipt["execution_id"], 1)
    assert {"joint.pos": 42} not in writes


def test_duplicate_voice_request_never_triggers_platform_takeover(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from nerv.platform.hub import Nerv
    from nerv.platform.session import SessionStore
    hub = Nerv(store=SessionStore(str(tmp_path)))
    session, _ = hub.store.new("fixture", "robot", None, epoch="fixture")
    task = "把小麻花递给我。"
    spec = SimpleNamespace(parameters={"properties": {"task": {"x-speech-aliases": {"小麻花": task},
                                                                 "enum": [task]},
                                                   "confirmation_id": {"x-operator-transcript": True}}}, kind="skill")
    turn = SimpleNamespace(tools=lambda: None, _routes={"give": ("body", None, spec)})
    monkeypatch.setattr(hub, "_turn", lambda *a, **kw: turn)
    monkeypatch.setattr(hub, "_epoch_ok", lambda s: True)
    cancel = Mock(return_value={"ok": False, "message": "fixture stop rejected"})
    monkeypatch.setattr(hub.tasks, "cancel", cancel)
    args = {"task": task, "spoken_text": "小麻花", "confirmation_id": str(uuid.uuid4())}
    assert list(hub.teleop_stream(session.id, "give", args))[0]["message"] == "fixture stop rejected"
    assert "already received" in list(hub.teleop_stream(session.id, "give", args))[0]["message"]
    assert cancel.call_count == 1


def test_binding_preserves_interpreter_identity_across_venvs(tmp_path):
    from nerv_runtime_lerobot.manage import require_bound_runtime
    manifest = {"format": "lerobot-smolvla"}
    def profile(python):
        return {"buses": {"real": {"python": str(python)}}}
    require_bound_runtime(profile(sys.executable), manifest)
    other = tmp_path / "other-venv-python"
    other.symlink_to(sys.executable)
    with pytest.raises(ValueError, match="Save the selected"):
        require_bound_runtime(profile(other), manifest)


def test_expiry_during_target_validation_prevents_native_send(tmp_path, monkeypatch):
    from nerv_runtime_lerobot.runtime import LeRobotRuntime
    runtime, writes = runtime_fixture()
    monkeypatch.setattr("nerv_runtime_lerobot.policy.artifact_files", lambda _: None)
    runtime.settings["max_runtime_s"] = 0.035
    runtime._action_log = tmp_path / "receipts.jsonl"
    runtime._send_recorded = LeRobotRuntime._send_recorded.__get__(runtime)
    def slow_check(action):
        threading.Event().wait(0.075)
    runtime._device.validate_targets = slow_check
    result = {"joint.pos": 42}
    runtime._runner = SimpleNamespace(action=lambda raw: result, reset=lambda: None)
    runtime._policy_id = "snack_into_box"
    receipt = runtime.invoke("snack_into_box")["data"]
    runtime.execution.wait(receipt["execution_id"], 1)
    assert result not in writes
    records = [json.loads(line) for line in runtime._action_log.read_text().splitlines()]
    assert any(r["sent"] is None and "before the target" in r.get("error", "") for r in records)
