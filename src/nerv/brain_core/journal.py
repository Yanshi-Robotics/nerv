"""A session-scoped, durable event journal; views and summaries never erase history."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from filelock import FileLock
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

_locks: dict[str, threading.RLock] = {}
_states: dict[str, _JournalIndex] = {}
_flush_hooks: dict[str, dict[int, Callable[[], None]]] = {}
_guard = threading.Lock()
_transactions = threading.local()


@dataclass
class _JournalIndex:
    st_ino: int
    st_size: int
    st_mtime_ns: int
    offset: int
    events: list[dict]
    last_seq: int
    latest_metadata: dict | None
    ends_with_nl: bool = True


def _parse_event_lines(lines: list[bytes], start_seq: int, base_line: int) -> tuple[list[dict], dict | None]:
    out: list[dict] = []
    latest_meta: dict | None = None
    for index, line in enumerate(lines):
        try:
            event = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            if index == len(lines) - 1 and not line.endswith(b"\n"):
                raise ValueError("session journal has an incomplete final event; recover before writing")
            raise ValueError(f"corrupt session event {base_line + index + 1}") from None
        if event.get("seq") != start_seq + len(out):
            raise ValueError("non-contiguous session event sequence")
        out.append(event)
        if event.get("kind") == "metadata":
            latest_meta = event.get("data")
    return out, latest_meta


class SessionMemory:
    def __init__(self, root: str | Path, session_id: str):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
            raise ValueError("invalid session id")
        self.directory = Path(root) / session_id
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "events.jsonl"
        self._key = str(self.path.resolve())
        with _guard:
            self._lock = _locks.setdefault(self._key, threading.RLock())

    @staticmethod
    def invalidate(path: str | Path) -> None:
        p = Path(path)
        if p.name != "events.jsonl":
            p = p / "events.jsonl"
        key = str(p.resolve())
        with _guard:
            lock = _locks.get(key)
        if lock is not None:
            with lock:
                with _guard:
                    _states.pop(key, None)
        else:
            with _guard:
                _states.pop(key, None)

    @staticmethod
    def register_flush_hook(path: str | Path, token: int, hook: Callable[[], None]) -> None:
        key = str(Path(path).resolve())
        with _guard:
            _flush_hooks.setdefault(key, {})[token] = hook

    @staticmethod
    def unregister_flush_hook(path: str | Path, token: int) -> None:
        key = str(Path(path).resolve())
        with _guard:
            hooks = _flush_hooks.get(key)
            if hooks is not None:
                hooks.pop(token, None)
                if not hooks:
                    _flush_hooks.pop(key, None)

    def _get_flush_hooks(self) -> list[Callable[[], None]]:
        with _guard:
            hooks = _flush_hooks.get(self._key)
            return list(hooks.values()) if hooks else []

    @contextmanager
    def transaction(self):
        # Reentrant across memory views in one thread; flock also excludes other hosts.
        with self._lock:
            active = getattr(_transactions, "paths", set())
            key = self._key
            if key in active:
                yield
                return
            with FileLock(self.directory / ".lock"):
                # OS-backed lock works on Windows and POSIX.
                _transactions.paths = active | {key}
                try:
                    yield
                finally:
                    _transactions.paths = active

    def _sync_index(self) -> _JournalIndex:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            _states.pop(self._key, None)
            return _JournalIndex(0, 0, 0, 0, [], 0, None, True)

        state = _states.get(self._key)
        if (state is not None and state.st_ino == st.st_ino
                and state.st_size == state.offset
                and state.st_mtime_ns == st.st_mtime_ns):
            return state

        if (state is not None and state.st_ino == st.st_ino
                and st.st_size > state.offset
                and (state.offset == 0 or state.ends_with_nl)):
            with open(self.path, "rb") as stream:
                stream.seek(state.offset)
                chunk = stream.read()
                actual_st = os.fstat(stream.fileno())
            if chunk:
                lines = chunk.splitlines(keepends=True)
                new_events, new_meta = _parse_event_lines(lines, state.last_seq + 1, len(state.events))
                state.events.extend(new_events)
                state.last_seq = state.events[-1]["seq"] if state.events else state.last_seq
                if new_meta is not None:
                    state.latest_metadata = new_meta
                state.ends_with_nl = chunk.endswith(b"\n")
            state.offset = actual_st.st_size
            state.st_size = actual_st.st_size
            state.st_mtime_ns = actual_st.st_mtime_ns
            return state

        # Full reload on cache miss, inode replacement, truncation, or same-size rewrite.
        _states.pop(self._key, None)
        with open(self.path, "rb") as stream:
            raw = stream.read()
            actual_st = os.fstat(stream.fileno())
        lines = raw.splitlines(keepends=True)
        events, latest_meta = _parse_event_lines(lines, 1, 0)
        new_state = _JournalIndex(
            st_ino=actual_st.st_ino,
            st_size=actual_st.st_size,
            st_mtime_ns=actual_st.st_mtime_ns,
            offset=actual_st.st_size,
            events=events,
            last_seq=events[-1]["seq"] if events else 0,
            latest_metadata=latest_meta,
            ends_with_nl=raw.endswith(b"\n") if raw else True,
        )
        _states[self._key] = new_state
        return new_state

    def events(self) -> list[dict]:
        with self.transaction():
            return list(self._sync_index().events)

    def _read_events(self) -> list[dict]:
        return list(self._sync_index().events)

    def _append_indexed(self, state: _JournalIndex, kind: str, data: dict, *, durable: bool = True) -> dict:
        event = {"seq": state.last_seq + 1, "time": time.time(), "kind": kind, "data": data}
        encoded = (json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        with open(self.path, "ab") as stream:
            stream.write(encoded)
            stream.flush()
            if durable:
                os.fsync(stream.fileno())
            st = os.fstat(stream.fileno())
        state.events.append(event)
        state.last_seq = event["seq"]
        state.offset = st.st_size
        state.st_size = st.st_size
        state.st_mtime_ns = st.st_mtime_ns
        state.st_ino = st.st_ino
        state.ends_with_nl = True
        if kind == "metadata":
            state.latest_metadata = data
        _states[self._key] = state
        return event

    def _append(self, events: list[dict], kind: str, data: dict, *, durable: bool = True) -> dict:
        state = _JournalIndex(
            st_ino=0,
            st_size=0,
            st_mtime_ns=0,
            offset=0,
            events=list(events),
            last_seq=events[-1]["seq"] if events else 0,
            latest_metadata=next((e["data"] for e in reversed(events) if e["kind"] == "metadata"), None),
        )
        return self._append_indexed(state, kind, data, durable=durable)

    def append(self, kind: str, data: dict, *, durable: bool = True) -> dict:
        with self.transaction():
            state = self._sync_index()
            return self._append_indexed(state, kind, data, durable=durable)

    def read_range(self, start: int = 1, limit: int = 20) -> list[dict]:
        if start < 1 or not 1 <= limit <= 100:
            raise ValueError("history requires start >= 1 and limit between 1 and 100")
        return [e for e in self.events() if e["seq"] >= start][:limit]

    def search(self, query: str, limit: int = 10) -> list[dict]:
        if not query.strip() or not 1 <= limit <= 100:
            raise ValueError("give a nonempty history query and a bounded limit")
        needle = query.casefold()
        # Provider continuation is private protocol state, not searchable prose.
        found = []
        for event in self.events():
            if event["kind"] != "message":
                continue
            data = {k: v for k, v in event["data"].items() if k != "continuation"}
            if needle in json.dumps(data, ensure_ascii=False).casefold():
                found.append({**event, "data": data})
        return found[-limit:]

    def messages(self) -> list[dict]:
        return [{**e["data"], "seq": e["seq"]} for e in self.events() if e["kind"] == "message"]

    def summary(self) -> dict | None:
        return next((e["data"] for e in reversed(self.events()) if e["kind"] == "compaction"), None)

    @staticmethod
    def fingerprint(events: list[dict]) -> str:
        return hashlib.sha256(json.dumps(events, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def commit_summary(self, start: int, end: int, text: str, fingerprint: str,
                       model: str, usage: dict | None, cancelled=lambda: False) -> bool:
        raise ValueError("Internal context compaction is retired; history is read-only")

    def flush(self) -> None:
        # Drain queued non-durable writes outside transaction() to avoid lock inversion.
        for hook in self._get_flush_hooks():
            hook()
        with self.transaction():
            if self.path.exists():
                # Windows FlushFileBuffers requires a writable handle. r+b keeps
                # the existing journal intact while supporting the same barrier.
                with open(self.path, "r+b") as stream:
                    os.fsync(stream.fileno())

    def recover_runs(self) -> None:
        events = self.events()
        started = {e["data"]["run_id"] for e in events
                   if e["kind"] == "run_started" and "run_id" in e["data"]}
        ended = {e["data"]["run_id"] for e in events
                 if e["kind"] in ("run_ended", "run_interrupted") and "run_id" in e["data"]}
        for run_id in started - ended:
            self.append("run_interrupted", {"run_id": run_id, "outcome": "unknown",
                                             "reason": "host restarted; actions are not replayed"})
