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
