"""SessionStore-compatible task view with all events persisted in the parent journal."""
from __future__ import annotations

import dataclasses
import time
import uuid
from pathlib import Path

from ..brain_core.task_journal import ScopedMemory
from .session.store import detect_image_format


class TaskStore:
    def __init__(self, parent, sid, task_id, model, goal):
        self.parent, self.sid, self.task_id = parent, sid, task_id
        self.model, self.goal = model, goal
        self.root = parent.root
        self._memory = ScopedMemory(parent.memory(sid), task_id)

    def memory(self, _sid):
        return self._memory

    def exists(self, _sid):
        return self.parent.exists(self.sid)

    def is_active(self, _sid):
        return self.parent.is_active(self.sid)

    def get(self, _sid):
        if hasattr(self.parent, "_drain"):
            self.parent._drain(self.sid)
        state = {"core_task": self.goal, "notes": []}
        events = self._memory.events()
        for e in events:
            if e["kind"] == "register":
                state[e["data"]["key"]] = e["data"]["value"]
        state["core_task"] = self.goal
        messages = [{**e["data"], "seq": e["seq"]} for e in events if e["kind"] == "message"]
        return dataclasses.replace(self.parent.get(self.sid), brain=self.model,
                                   messages=messages, **state)

    def append(self, _sid, entry):
        self._memory.append("message", {**entry, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")})

    def append_perception(self, _sid, state, images):
        refs = []
        file_writes: list[tuple[str, bytes]] = []
        directory = Path(self.root) / self.sid / "imgs" / self.task_id
        for img in images or []:
            detected = detect_image_format(img)
            if detected is None:
                continue
            payload, ext, _mime = detected
            path = directory / (uuid.uuid4().hex + ext)
            file_writes.append((str(path), payload))
            refs.append({"name": img.get("name", ""), "ref": str(path.relative_to(self.root))})
        entry = {
            "role": "perception",
            "images": refs,
            "state": state,
            "image_ref": refs[0]["ref"] if refs else None,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        if hasattr(self.parent, "_enqueue_perception"):
            self.parent._enqueue_perception(
                self.sid,
                file_writes,
                "scoped_event",
                {"scope": self.task_id, "kind": "message", "data": entry},
            )
        else:
            for path_str, payload in file_writes:
                p = Path(path_str)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(payload)
            self._memory.append("message", entry, durable=False)

    def set_core_task(self, _sid, task):
        self._memory.append("register", {"key": "core_task", "value": task})

    def set_notes(self, _sid, notes):
        self._memory.append("register", {"key": "notes", "value": notes})
