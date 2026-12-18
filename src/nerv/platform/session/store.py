"""Sessions and their local memory. A session = brain × body × world, plus what happened.

- One active session per body node; creating a new session on the same body freezes the
  old one (read-only). Sessions do not share memory; the brain can be swapped mid-session.
- A session records the world node's epoch. If the world restarts, the session becomes
  `reconnect_required` instead of silently continuing on a different physics.
- Everything is one JSON file per session; perception images land as PNG files next to it.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import time
import threading
import weakref
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field

from ... import config, paths
from ...nerve import operator as op
from ...brain_core.journal import SessionMemory

_ROOT = os.getenv("NERV_SESSION_ROOT", paths.SESSIONS_DIR)
_log = logging.getLogger(__name__)
_PERCEPTION_QUEUE_MAXSIZE = 64
_status_caches: dict[str, dict[str, str]] = {}
_status_caches_guard = threading.Lock()


def detect_image_format(img: dict) -> tuple[bytes, str, str] | None:
    """Detect payload bytes, file extension, and MIME type from a frame dictionary."""
    if not isinstance(img, dict):
        return None
    raw = img.get("data")
    if raw is None:
        raw = img.get("png")
    if not raw:
        return None
    payload = bytes(raw) if not isinstance(raw, bytes) else raw
    if payload.startswith(b"\xff\xd8\xff"):
        return payload, ".jpg", "image/jpeg"
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return payload, ".png", "image/png"
    mime = str(img.get("mime") or img.get("mimeType") or "").strip().lower()
    if mime in ("image/jpeg", "image/jpg"):
        return payload, ".jpg", "image/jpeg"
    return payload, ".png", "image/png"


def _unregister_hooks(token: int, paths_set: set[str]) -> None:
    for path in list(paths_set):
        SessionMemory.unregister_flush_hook(path, token)
    paths_set.clear()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _gen_id() -> str:
    return f"s_{time.time_ns()}"


@dataclass
class Session:
    id: str
    brain: str
    body: str | None            # None = conversation only
    world: str | None
    status: str                 # active | frozen | reconnect_required
    created_at: str
    title: str
    sensors: list = field(default_factory=list)     # ambient streams the brain also sees
    agent_tools: list = field(default_factory=list)       # tool nodes mounted
    armed: bool = False                             # hardware may move only when True
    epoch: str = ""                                 # world node epoch at bind time
    core_task: str = ""
    notes: list = field(default_factory=list)
    messages: list = field(default_factory=list)
    mode: str = "sim"
    binding: str = ""
    control_scheme: str = ""
    control_scheme_revision: int = 0
    task_model: str = ""
    task_effort: str | None = None
    project_id: str = ""
    run_id: str = ""
    project_revision: int = 0
    robot_profile: str = ""
    world_instance_id: str = ""
    robot_instance_id: str = ""
    brain_instance_id: str = ""
    binding_generation: int = 0
    world_generation: int = 0
    robot_epoch: str = ""

    def summary(self) -> dict:
        return {"id": self.id, "brain": self.brain, "body": self.body, "world": self.world,
                "status": self.status, "created_at": self.created_at, "title": self.title,
                "sensors": list(self.sensors), "agent_tools": list(self.agent_tools), "armed": self.armed,
                "epoch": self.epoch, "core_task": self.core_task, "notes": list(self.notes),
                "mode": self.mode, "binding": self.binding,
                "task_model": self.task_model, "task_effort": self.task_effort,
                "control_scheme": self.control_scheme, "control_scheme_revision": self.control_scheme_revision,
                "project_id": self.project_id, "run_id": self.run_id, "project_revision": self.project_revision, "robot_profile": self.robot_profile,
                "world_instance_id": self.world_instance_id, "robot_instance_id": self.robot_instance_id,
                "brain_instance_id": self.brain_instance_id}


def _decode_session(data):
    # The old metadata field denoted auxiliary node IDs, never mixed model calls.
    # Preserve the source journal / .legacy snapshot; new snapshots use agent_tools.
    data = dict(data)
    old = data.pop("tools", None)
    if "agent_tools" not in data:
        data["agent_tools"] = old or []
    return Session(**data)


class SessionStore:
    def __init__(self, root: str | None = None) -> None:
        self.root = os.path.abspath(root or os.environ.get("NERV_SESSION_ROOT") or _ROOT)
        os.makedirs(self.root, exist_ok=True)
        self._lock = threading.RLock()
        with _status_caches_guard:
            self._status_cache = _status_caches.setdefault(self.root, {})
        self._perception_counts: dict[str, int] = {}
        self._queue: queue.Queue = queue.Queue(maxsize=_PERCEPTION_QUEUE_MAXSIZE)
        self._queue_cond = threading.Condition()
        self._pending_by_sid: dict[str, int] = {}
        self._cancelled_sids: set[str] = set()
        self._dirty_sids: set[str] = set()
        self._writer_thread: threading.Thread | None = None
        self._closed = False
        self._registered_hooks: set[str] = set()
        self._hook_token = id(self)
        weakref.finalize(self, _unregister_hooks, self._hook_token, self._registered_hooks)

    def _ensure_flush_hook(self, sid: str) -> None:
        journal_path = os.path.abspath(os.path.join(self.root, sid, "events.jsonl"))
        if journal_path in self._registered_hooks:
            return
        store_ref = weakref.ref(self)

        def _drain_hook() -> None:
            store = store_ref()
            if store is not None:
                store._drain(sid)

        SessionMemory.register_flush_hook(journal_path, self._hook_token, _drain_hook)
        self._registered_hooks.add(journal_path)

    def _ensure_writer(self) -> None:
        if self._closed:
            return
        if self._writer_thread is None or not self._writer_thread.is_alive():
            self._writer_thread = threading.Thread(
                target=self._worker_loop,
                name="nerv-perception-writer",
                daemon=True,
            )
            self._writer_thread.start()

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            sid, file_writes, event_kind, event_data = item
            try:
                with self._queue_cond:
                    cancelled = sid in self._cancelled_sids
                if not cancelled:
                    for path_str, payload in file_writes:
                        os.makedirs(os.path.dirname(path_str), exist_ok=True)
                        with open(path_str, "wb") as f:
                            f.write(payload)
                    SessionMemory(self.root, sid).append(event_kind, event_data, durable=False)
                    with self._queue_cond:
                        self._dirty_sids.add(sid)
            except Exception:
                _log.exception("background perception write failed for session %s", sid)
            finally:
                with self._queue_cond:
                    remaining = self._pending_by_sid.get(sid, 0) - 1
                    if remaining <= 0:
                        self._pending_by_sid.pop(sid, None)
                    else:
                        self._pending_by_sid[sid] = remaining
                    self._queue_cond.notify_all()
                self._queue.task_done()

    def _enqueue_perception(self, sid: str, file_writes: list[tuple[str, bytes]],
                            event_kind: str, event_data: dict) -> None:
        self._ensure_flush_hook(sid)
        with self._queue_cond:
            if self._closed:
                sync_write = True
            else:
                sync_write = False
                self._ensure_writer()
                self._pending_by_sid[sid] = self._pending_by_sid.get(sid, 0) + 1
        if sync_write:
            for path_str, payload in file_writes:
                os.makedirs(os.path.dirname(path_str), exist_ok=True)
                with open(path_str, "wb") as f:
                    f.write(payload)
            SessionMemory(self.root, sid).append(event_kind, event_data, durable=False)
            with self._queue_cond:
                self._dirty_sids.add(sid)
            return
        try:
            self._queue.put((sid, file_writes, event_kind, event_data))
        except Exception:
            with self._queue_cond:
                remaining = self._pending_by_sid.get(sid, 0) - 1
                if remaining <= 0:
                    self._pending_by_sid.pop(sid, None)
                else:
                    self._pending_by_sid[sid] = remaining
                self._queue_cond.notify_all()
            raise

    def _drain(self, sid: str) -> None:
        with self._queue_cond:
            while self._pending_by_sid.get(sid, 0) > 0:
                if self._closed and (self._writer_thread is None or not self._writer_thread.is_alive()) and self._queue.empty():
                    break
                self._queue_cond.wait(timeout=0.05)

    def _drain_all(self) -> None:
        with self._queue_cond:
            while self._pending_by_sid:
                if self._closed and (self._writer_thread is None or not self._writer_thread.is_alive()) and self._queue.empty():
                    break
                self._queue_cond.wait(timeout=0.05)

    def mark_dirty(self, sid: str) -> None:
        with self._queue_cond:
            if not self._closed:
                self._dirty_sids.add(sid)
                return
        self.memory(sid).flush()

    def flush(self, sid: str | None = None) -> None:
        if sid is not None:
            self._drain(sid)
            self.memory(sid).flush()
            with self._queue_cond:
                self._dirty_sids.discard(sid)
            return
        self._drain_all()
        with self._queue_cond:
            dirty = list(self._dirty_sids)
            self._dirty_sids.clear()
        for dirty_sid in dirty:
            self.memory(dirty_sid).flush()

    def close(self, timeout: float = 5.0) -> None:
        with self._queue_cond:
            self._closed = True
            worker = self._writer_thread
        self._drain_all()
        if worker is not None and worker.is_alive():
            try:
                self._queue.put(None, timeout=1.0)
            except queue.Full:
                pass
            worker.join(timeout=timeout)
        with self._queue_cond:
            self._writer_thread = None
            dirty = list(self._dirty_sids)
            self._dirty_sids.clear()
        for dirty_sid in dirty:
            try:
                self.memory(dirty_sid).flush()
            except Exception:
                pass
        _unregister_hooks(self._hook_token, self._registered_hooks)

    def shutdown(self, timeout: float = 5.0) -> None:
        self.close(timeout=timeout)

    def memory(self, sid: str) -> SessionMemory:
        return SessionMemory(self.root, sid)

    @contextmanager
    def transaction(self):
        with self._lock:
            yield

    def _path(self, sid: str) -> str:
        if not sid or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in sid):
            raise ValueError("invalid session id")
        return os.path.join(self.root, f"{sid}.json")

    def _imgs_dir(self, sid: str) -> str:
        d = os.path.join(self.root, sid, "imgs")
        os.makedirs(d, exist_ok=True)
        return d

    def save(self, s: Session) -> None:
        self._drain(s.id)
        memory = self.memory(s.id)
        events = memory.events()
        recorded = [e["data"] for e in events if e["kind"] == "message"]
        clean = [{k: v for k, v in m.items() if k != "seq"} for m in s.messages]
        if clean[:len(recorded)] != recorded:
            raise ValueError("session history is append-only")
        if not events:
            initial = asdict(s)
            initial.pop("messages")
            memory.append("metadata", initial)
        for message in clean[len(recorded):]:
            memory.append("message", message)
        metadata = asdict(s)
        metadata.pop("messages")
        memory.append("metadata", metadata)
        self._status_cache[s.id] = s.status
        tmp = self._path(s.id) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(asdict(s), f, ensure_ascii=False, indent=2)
        os.replace(tmp, self._path(s.id))

    def load(self, sid: str) -> Session:
        self._path(sid)
        self._drain(sid)
        memory = self.memory(sid)
        if memory.path.exists():
            events = memory.events()
            legacy = self._path(sid) + ".legacy"
            if os.path.isfile(legacy) and not any(event["kind"] == "migration_completed" for event in events):
                with open(legacy, encoding="utf-8") as file:
                    original = _decode_session(json.load(file))
                # Resume a migration interrupted between durable events. The
                # retained source remains authoritative until its completion.
                self.save(original)
                memory.append("migration_completed", {"source": "legacy_json", "messages": len(original.messages)})
                events = memory.events()
            metadata = next((e["data"] for e in reversed(events) if e["kind"] == "metadata"), None)
            if metadata is None:
                raise ValueError("session journal has no metadata")
            messages = [{**e["data"], "seq": e["seq"]} for e in events if e["kind"] == "message"]
            session = _decode_session({**metadata, "messages": messages})
            self._status_cache[sid] = session.status
            return session
        with open(self._path(sid), encoding="utf-8") as f:
            s = _decode_session(json.load(f))
        # A migration snapshot is retained and never included in the session list.
        shutil.copy2(self._path(sid), self._path(sid) + ".legacy")
        self.save(s)
        return self.load(sid)

    def exists(self, sid: str) -> bool:
        return os.path.exists(self._path(sid)) or os.path.isfile(os.path.join(self.root, sid, "events.jsonl"))

    def all(self) -> list[Session]:
        self._drain_all()
        out = []
        ids = set()
        for entry in os.scandir(self.root):
            if entry.is_file() and entry.name.endswith(".json"):
                ids.add(entry.name[:-5])
            elif entry.is_dir() and os.path.isfile(os.path.join(entry.path, "events.jsonl")):
                ids.add(entry.name)
        for sid in ids:
            # Corrupt journals must be visible as errors, never silently dropped.
            out.append(self.load(sid))
        out.sort(key=lambda s: s.created_at, reverse=True)
        return out

    def new(self, brain: str, body: str | None, world: str | None, sensors: list | None = None,
            tools: list | None = None, epoch: str = "", *, project_id="", run_id="", project_revision=0, mode="sim") -> tuple[Session, list[str]]:
        frozen: list[str] = []
        if body:
            for s in self.all():
                if s.body == body and s.status == op.SESSION_ACTIVE:
                    s.status = op.SESSION_FROZEN
                    s.armed = False
                    self.save(s)
                    frozen.append(s.id)
        s = Session(id=_gen_id(), brain=brain, body=body, world=world, status=op.SESSION_ACTIVE,
                    created_at=_now(), title="(new session)", sensors=list(sensors or []),
                    agent_tools=list(tools or []), epoch=epoch, mode=mode,
                    project_id=project_id, run_id=run_id, project_revision=project_revision)
        self.save(s)
        return s, frozen

    def delete(self, sid: str) -> bool:
        self._path(sid)
        with self._queue_cond:
            self._cancelled_sids.add(sid)
        try:
            self._drain(sid)
        finally:
            with self._queue_cond:
                self._cancelled_sids.discard(sid)
                self._dirty_sids.discard(sid)
        journal_path = os.path.abspath(os.path.join(self.root, sid, "events.jsonl"))
        SessionMemory.unregister_flush_hook(journal_path, self._hook_token)
        self._registered_hooks.discard(journal_path)
        existed = self.exists(sid)
        try:
            os.remove(self._path(sid))
        except FileNotFoundError:
            pass
        d = os.path.join(self.root, sid)
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)
        SessionMemory.invalidate(journal_path)
        self._status_cache.pop(sid, None)
        self._perception_counts.pop(sid, None)
        return existed

    def get(self, sid: str) -> Session:
        return self.load(sid)

    def list(self) -> list[dict]:
        return [s.summary() for s in self.all()]

    def append(self, sid: str, entry: dict) -> None:
        s = self.load(sid)
        entry.setdefault("ts", _now())
        s.messages.append(entry)
        if s.title == "(new session)" and entry.get("role") == "user":
            s.title = entry["text"][:config.TITLE_MAX_LEN]
        self.save(s)

    def append_perception(self, sid: str, state: dict, images: list[dict]) -> None:
        self._path(sid)
        memory = self.memory(sid)
        if sid not in self._perception_counts:
            with memory.transaction():
                idx = memory._sync_index()
                self._perception_counts[sid] = sum(
                    1 for e in idx.events
                    if e["kind"] == "message" and e["data"].get("role") == "perception"
                )
        n = self._perception_counts[sid]
        self._perception_counts[sid] = n + 1
        imgs_dir = os.path.join(self.root, sid, "imgs")
        refs: list[dict] = []
        file_writes: list[tuple[str, bytes]] = []
        for i, img in enumerate(images or []):
            detected = detect_image_format(img)
            if detected is None:
                continue
            payload, ext, _mime = detected
            nm = (img.get("name") or f"cam{i}").replace("/", "_").replace(":", "_")
            fn = f"{n}_{nm}{ext}"
            file_writes.append((os.path.join(imgs_dir, fn), payload))
            refs.append({"name": img.get("name", ""), "ref": f"{sid}/imgs/{fn}"})
        entry = {
            "role": "perception",
            "image_ref": refs[0]["ref"] if refs else None,
            "images": refs,
            "state": state,
            "ts": _now(),
        }
        self._enqueue_perception(sid, file_writes, "message", entry)

    def set_brain(self, sid: str, brain: str) -> None:
        s = self.load(sid)
        s.brain = brain
        self.save(s)

    def set_status(self, sid: str, status: str) -> None:
        s = self.load(sid)
        s.status = status
        self.save(s)

    def set_armed(self, sid: str, armed: bool) -> None:
        s = self.load(sid)
        s.armed = bool(armed)
        self.save(s)

    def set_core_task(self, sid: str, task: str) -> None:
        s = self.load(sid)
        s.core_task = task
        self.save(s)

    def set_notes(self, sid: str, notes: list) -> None:
        s = self.load(sid)
        s.notes = list(notes)
        self.save(s)

    def is_active(self, sid: str) -> bool:
        status = self._status_cache.get(sid)
        if status is not None:
            return status == op.SESSION_ACTIVE
        return self.load(sid).status == op.SESSION_ACTIVE


def _serialized(method):
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return call


# Read-modify-write operations share one host lock. Journal append also uses a
# file lock; session deletion and snapshot reads cannot race a writer thread.
for _name in ("save", "load", "new", "append", "append_perception", "delete", "set_brain",
              "set_status", "set_armed", "set_core_task", "set_notes", "is_active"):
    setattr(SessionStore, _name, _serialized(getattr(SessionStore, _name)))
