"""Durability and session journal invariants, without hardware or APIs."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from nerv.brain_core.journal import SessionMemory
from nerv.platform.session import SessionStore


def test_session_history_is_durable_scoped_and_serialized(tmp_path):
    store = SessionStore(str(tmp_path))
    session, _ = store.new("mock", None, None)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda n: store.append(session.id, {"role": "user", "text": f"entry {n}"}), range(20)))
    restored = SessionStore(str(tmp_path)).get(session.id)
    assert len(restored.messages) == 20
    assert len({m["text"] for m in restored.messages}) == 20
    other, _ = store.new("mock", None, None)
    assert store.memory(other.id).search("entry") == []
    with pytest.raises(ValueError):
        store.memory("../another")


def test_legacy_session_is_migrated_without_losing_notes(tmp_path):
    path = tmp_path / "s_old.json"
    path.write_text(json.dumps(dict(id="s_old", brain="mock", body=None, world=None,
                                   status="active", created_at="2026-10-19", title="old",
                                   notes=["constraint"], messages=[{"role": "user", "text": "original"}])))
    store = SessionStore(str(tmp_path))
    assert store.get("s_old").notes == ["constraint"]
    assert store.memory("s_old").search("original")[0]["data"]["text"] == "original"
    assert (tmp_path / "s_old.json.legacy").exists()


def test_journal_damage_is_not_silently_ignored(tmp_path):
    memory = SessionMemory(tmp_path, "s_test")
    memory.append("message", {"role": "user", "text": "hello"})
    with memory.path.open("ab") as file:
        file.write(b'{"seq":2')
    with pytest.raises(ValueError, match="incomplete"):
        memory.append("message", {})


def test_dispatch_barrier_uses_writable_handle_without_changing_history(tmp_path, monkeypatch):
    import os
    journal = SessionMemory(tmp_path, 'flush-portability')
    journal.append('fixture', {'message': 'preserved'})
    before = journal.path.read_bytes()
    original = os.fsync
    calls = []
    def windows_compatible_fsync(fd):
        # A zero-byte write checks descriptor access on POSIX too, without
        # modifying data; Windows rejects read-only handles at FlushFileBuffers.
        os.write(fd, b'')
        calls.append(fd)
        original(fd)
    monkeypatch.setattr(os, 'fsync', windows_compatible_fsync)
    journal.flush()
    assert len(calls) == 1
    assert journal.path.read_bytes() == before


def test_session_memory_cache_hit_and_external_append_avoid_full_reread(tmp_path, monkeypatch):
    import os
    from nerv.brain_core import journal as journal_mod

    mem = SessionMemory(tmp_path, "s_inc_perf")
    mem.append("note", {"step": 1})

    fsync_calls = 0
    orig_fsync = os.fsync

    def count_fsync(fd):
        nonlocal fsync_calls
        fsync_calls += 1
        return orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", count_fsync)
    mem.append("note", {"step": 2}, durable=False)
    assert fsync_calls == 0

    loads_calls = 0
    orig_loads = json.loads

    def count_loads(s, *a, **kw):
        nonlocal loads_calls
        loads_calls += 1
        return orig_loads(s, *a, **kw)

    monkeypatch.setattr(journal_mod.json, "loads", count_loads)
    assert len(mem.events()) == 2
    assert loads_calls == 0

    # External append reads and parses only the newly appended delta line.
    ext = json.dumps({"seq": 3, "time": 1.0, "kind": "note", "data": {"step": 3}}) + "\n"
    with open(mem.path, "ab") as fh:
        fh.write(ext.encode("utf-8"))
    assert len(mem.events()) == 3
    assert loads_calls == 1

    # Flush hook runs before os.fsync.
    order: list[str] = []
    SessionMemory.register_flush_hook(mem.path, 999999, lambda: order.append("hook"))

    def record_fsync(fd):
        order.append("fsync")
        return orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", record_fsync)
    try:
        mem.flush()
    finally:
        SessionMemory.unregister_flush_hook(mem.path, 999999)
    assert order == ["hook", "fsync"]


def test_session_store_load_single_read_and_is_active_cache_coherence(tmp_path, monkeypatch):
    store = SessionStore(str(tmp_path))
    s, _ = store.new("operator", None, None)

    events_calls = 0
    orig_events = SessionMemory.events

    def count_events(self):
        nonlocal events_calls
        events_calls += 1
        return orig_events(self)

    monkeypatch.setattr(SessionMemory, "events", count_events)
    loaded = store.load(s.id)
    assert loaded.id == s.id
    assert events_calls == 1

    events_calls = 0
    other_store = SessionStore(str(tmp_path))
    assert store.is_active(s.id) is True
    assert other_store.is_active(s.id) is True
    assert events_calls == 0

    store.set_status(s.id, "frozen")
    assert store.is_active(s.id) is False
    assert other_store.is_active(s.id) is False

    store.delete(s.id)
    assert s.id not in store._status_cache
    store.close()
    other_store.close()


def test_session_and_task_store_async_perception_mime_and_drain(tmp_path, monkeypatch):
    import base64
    from nerv.platform.task_store import TaskStore

    png_1x1 = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lfoAAAAASUVORK5CYII="
    )
    jpeg_bytes = b"\xff\xd8\xff\xe0FAKEJPEG\xff\xd9"

    store = SessionStore(str(tmp_path))
    s, _ = store.new("operator", None, None)
    json_path = tmp_path / f"{s.id}.json"
    before_json = json_path.read_text(encoding="utf-8")

    save_calls = 0
    orig_save = store.save

    def count_save(*a, **kw):
        nonlocal save_calls
        save_calls += 1
        return orig_save(*a, **kw)

    monkeypatch.setattr(store, "save", count_save)
    store.append_perception(
        s.id,
        {"frame_seq": 1},
        [{"name": "cam_jpg", "data": jpeg_bytes}, {"name": "cam_png", "png": png_1x1}],
    )
    assert save_calls == 0
    assert json_path.read_text(encoding="utf-8") == before_json

    loaded = store.load(s.id)
    refs = loaded.messages[-1]["images"]
    assert refs[0]["ref"].endswith(".jpg")
    assert refs[1]["ref"].endswith(".png")
    assert (tmp_path / refs[0]["ref"]).read_bytes() == jpeg_bytes
    assert (tmp_path / refs[1]["ref"]).read_bytes() == png_1x1

    task_store = TaskStore(store, s.id, "task_1", "operator", "goal")
    task_store.append_perception(s.id, {"frame_seq": 2}, [{"name": "cam_jpg", "data": jpeg_bytes}])
    store.memory(s.id).flush()
    task_loaded = task_store.get(s.id)
    assert task_loaded.messages[-1]["images"][0]["ref"].endswith(".jpg")
    assert (tmp_path / task_loaded.messages[-1]["images"][0]["ref"]).read_bytes() == jpeg_bytes

    # Delete drains pending work safely before removing directory.
    store.append_perception(s.id, {"frame_seq": 3}, [{"name": "cam_png", "png": png_1x1}])
    assert store.delete(s.id) is True
    assert not (tmp_path / s.id).exists()
    store.close()


def test_session_memory_detects_append_and_truncation_with_same_mtime_ns(tmp_path):
    import os

    # Case 1: external append preserving st_ino and st_mtime_ns.
    mem = SessionMemory(tmp_path, "s_same_mtime_append")
    assert mem.append("note", {"v": 1})["seq"] == 1
    st0 = mem.path.stat()
    ext_line = (json.dumps({"seq": 2, "time": 2.0, "kind": "note", "data": {"v": "ext"}}) + "\n").encode("utf-8")
    with open(mem.path, "ab") as fh:
        fh.write(ext_line)
    os.utime(mem.path, ns=(st0.st_atime_ns, st0.st_mtime_ns))
    st_after_append = mem.path.stat()
    assert st_after_append.st_ino == st0.st_ino
    assert st_after_append.st_mtime_ns == st0.st_mtime_ns

    assert [e["seq"] for e in mem.events()] == [1, 2]
    assert mem.append("note", {"v": "host"})["seq"] == 3
    SessionMemory.invalidate(mem.path)
    assert [e["seq"] for e in mem.events()] == [1, 2, 3]

    # Case 2: in-place file truncation preserving st_ino and st_mtime_ns.
    mem_trunc = SessionMemory(tmp_path, "s_same_mtime_trunc")
    assert mem_trunc.append("note", {"v": 1})["seq"] == 1
    first_len = mem_trunc.path.stat().st_size
    assert mem_trunc.append("note", {"v": 2})["seq"] == 2
    assert [e["seq"] for e in mem_trunc.events()] == [1, 2]

    st1 = mem_trunc.path.stat()
    with open(mem_trunc.path, "r+b") as fh:
        fh.truncate(first_len)
    os.utime(mem_trunc.path, ns=(st1.st_atime_ns, st1.st_mtime_ns))
    st_after_trunc = mem_trunc.path.stat()
    assert st_after_trunc.st_ino == st1.st_ino
    assert st_after_trunc.st_mtime_ns == st1.st_mtime_ns

    assert [e["seq"] for e in mem_trunc.events()] == [1]
    assert mem_trunc.append("note", {"v": "after_trunc"})["seq"] == 2
    SessionMemory.invalidate(mem_trunc.path)
    assert [e["seq"] for e in mem_trunc.events()] == [1, 2]
