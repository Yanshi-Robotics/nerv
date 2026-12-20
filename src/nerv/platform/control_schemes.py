"""Versioned, operator-selected control plans. No robot-specific implementation."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Literal

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .. import paths

# Finite defaults for newly created plans; users review them before saving.
DEFAULT_TASK_SECONDS = 120.0
DEFAULT_ACTION_BUDGET = 20


class Scheme(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(default_factory=lambda: "scheme_" + uuid.uuid4().hex, pattern=r"^[A-Za-z0-9_-]+$")
    revision: int = Field(default=1, ge=1)
    name: str = Field(min_length=1, max_length=120)
    robot: str = Field(min_length=1)
    mode: Literal["sim", "real"]
    template: Literal[
        "fixed_policy",
        "policy_group",
        "visual_direct",
        "external_vlm",
        "external_skills",
        "external_hybrid",
        "external_stream",
    ]
    decision_model: str | None = None
    effort: str | None = None
    actions: list[str] = Field(min_length=1)
    max_runtime_s: float = Field(default=DEFAULT_TASK_SECONDS, gt=0, le=3600, allow_inf_nan=False)
    action_budget: int = Field(default=DEFAULT_ACTION_BUDGET, ge=1, le=1000)
    deadman_ttl_ms: int | None = Field(default=None, ge=50, le=10000)

    @model_validator(mode="after")
    def shape(self):
        if len(set(self.actions)) != len(self.actions) or any(not x.strip() for x in self.actions):
            raise ValueError("Choose distinct actions")
        if self.template == "fixed_policy":
            if len(self.actions) != 1 or self.decision_model or self.effort:
                raise ValueError("Fixed policy requires one skill and no decision model")
            self.action_budget = 1
        elif self.template in ("external_vlm", "external_skills", "external_hybrid", "external_stream"):
            if self.decision_model or self.effort:
                raise ValueError("External decisions must not configure an internal model")
            if self.template == "external_stream" and self.deadman_ttl_ms is None:
                self.deadman_ttl_ms = 250
        elif not self.decision_model or self.decision_model == "operator":
            raise ValueError("Choose a decision model")
        return self

    def structure(self):
        return {"interaction": "agent", "decision": "external_agent" if self.template.startswith("external_") else self.decision_model,
                "execution": list(self.actions), "template": self.template}


class SchemeStore:
    def __init__(self, root=None):
        self.root = Path(root or Path(paths.NERV_HOME) / "schemes")

    def get(self, scheme_id, revision=None):
        if not scheme_id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in scheme_id):
            raise ValueError("Invalid control scheme ID")
        directory = self.root / scheme_id
        if revision is None:
            revisions = [int(p.stem) for p in directory.glob("*.json") if p.stem.isdigit()]
            if not revisions:
                raise ValueError("Control scheme not found")
            revision = max(revisions)
        return Scheme.model_validate_json((directory / f"{int(revision)}.json").read_text(encoding="utf-8"))

    def list(self):
        return [self.get(p.name) for p in sorted(self.root.glob("*")) if p.is_dir()]

    def save(self, value):
        scheme = Scheme.model_validate(value)
        if scheme.template not in {"fixed_policy", "external_vlm", "external_skills", "external_hybrid", "external_stream"} or scheme.decision_model:
            raise ValueError("Internal model schemes are retired")
        self.root.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.root / ".lock")):
            directory = self.root / scheme.id
            if directory.exists():
                latest = self.get(scheme.id)
                if scheme.revision != latest.revision:
                    raise ValueError("Scheme changed; reload before saving")
                scheme.revision += 1
            else:
                scheme.revision = 1
            directory.mkdir(exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(scheme.model_dump_json(indent=2))
                os.replace(tmp, directory / f"{scheme.revision}.json")
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        return scheme


def resolve(hub, session, scheme):
    """Resolve against the live capability manifest, fail closed before control."""
    if scheme.robot != (getattr(session, "robot_profile", "") or session.body) or scheme.mode != session.mode:
        raise ValueError("Scheme belongs to a different robot or environment")
    if scheme.template not in {"fixed_policy", "external_vlm", "external_skills", "external_hybrid", "external_stream"} or scheme.decision_model:
        raise ValueError("Legacy internal decision scheme: choose an external control scheme")
    robot = hub.body_client(session.body)
    if robot is None:
        raise ValueError("Connect the robot before checking this scheme")
    operations = {op.name: op for op in robot.capabilities().operations}
    if scheme.template in ("external_hybrid", "external_stream"):
        allowed_kinds = {"primitive", "skill"}
    elif scheme.template in ("visual_direct", "external_vlm"):
        allowed_kinds = {"primitive"}
    else:
        allowed_kinds = {"skill"}
    for action in scheme.actions:
        if action not in operations or operations[action].kind not in allowed_kinds:
            raise ValueError(f"Unavailable or incompatible action: {action}")
    fingerprints = {}
    body = hub.registry.bodies.get(getattr(session, "robot_profile", "") or session.body)
    for action in scheme.actions:
        skill = (body.skills if body else {}).get(action, {})
        if hasattr(skill, "model_dump"):
            skill = skill.model_dump()
        if skill.get("manifest"):
            manifest = json.loads(Path(skill["manifest"]).read_text(encoding="utf-8"))
            fingerprints[action] = manifest.get("sha256", {})
    return {**scheme.model_dump(), "structure": scheme.structure(), "policy_fingerprints": fingerprints}


def _normalize_actions(items) -> list[dict]:
    normalized: list[dict] = []
    seen: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        kind = str(item.get("kind") or "").strip()
        if not name or kind not in ("primitive", "skill") or name in seen:
            continue
        seen.add(name)
        entry = {
            "name": name,
            "kind": kind,
            "description": str(item.get("description") or ""),
        }
        if isinstance(item.get("parameters"), dict):
            entry["parameters"] = item["parameters"]
        normalized.append(entry)
    return normalized


def _live_trusted_actions(hub, body_name: str, mode: str) -> list[dict]:
    launcher = getattr(hub, "launcher", None)
    if launcher is None:
        return []
    for handle in list(getattr(launcher, "nodes", {}).values()):
        if handle.kind != "body" or not handle.alive():
            continue
        handle_body = handle.name.removeprefix("body:")
        profile = handle.meta.get("robot_profile") or handle_body
        handle_mode = handle.meta.get("mode") or ""
        if profile != body_name:
            continue
        if handle_mode and handle_mode != mode:
            continue
        client = hub.body_client(handle_body)
        if client is None:
            continue
        try:
            decision = client.trust_decision()
            if getattr(decision, "state", "") != "trusted":
                continue
            caps = client.capabilities()
            ops = [
                {
                    "name": op.name,
                    "kind": op.kind,
                    "description": op.description,
                    "parameters": op.parameters,
                }
                for op in caps.operations
                if op.kind in ("primitive", "skill")
            ]
            actions = _normalize_actions(ops)
            if actions:
                return actions
        except Exception:
            continue
    return []


def _provider_scheme_actions(body_spec, mode: str) -> list[dict]:
    ep = body_spec.buses.get(mode)
    if ep is None or not ep.enabled or not ep.provider or ep.provider == "builtin":
        return []
    from .runtime_management import installed_products, manage as manage_runtime
    python = ""
    if ep.python and Path(ep.python).is_file():
        python = ep.python
    else:
        for sibling in body_spec.buses.values():
            if sibling.provider == ep.provider and sibling.python and Path(sibling.python).is_file():
                python = sibling.python
                break
    if not python:
        for item in installed_products().values():
            if item.get("provider") == ep.provider and Path(item["python"]).is_file():
                python = item["python"]
                break
        if not python:
            try:
                from nerv_runtime_sdk.worker import providers
                if ep.provider in providers():
                    python = sys.executable
            except Exception:
                python = ""
    if not python:
        return []
    try:
        result = manage_runtime(
            python,
            ep.provider,
            "scheme_options",
            {"robot": body_spec.name, "mode": mode, "family": body_spec.family},
            extra_env=getattr(ep, "env", None),
        )
    except Exception:
        return []
    if not isinstance(result, dict):
        return []
    return _normalize_actions(result.get("actions"))


def _descriptor_actions(body_spec, mode: str) -> list[dict]:
    raw: list[dict] = []
    for item in getattr(body_spec, "actions", None) or []:
        if not isinstance(item, dict):
            continue
        modes = item.get("modes")
        if modes is not None and mode not in modes:
            continue
        raw.append(item)
    actions = _normalize_actions(raw)
    if actions:
        return actions
    # Fallback to declared skills when a third-party body descriptor omits top-level actions.
    fallback = [
        {"name": name, "kind": "skill", "description": skill.description}
        for name, skill in (getattr(body_spec, "skills", None) or {}).items()
        if mode in (getattr(skill, "modes", None) or ["sim", "real"])
    ]
    return _normalize_actions(fallback)


def resolve_robot_actions(hub, body_name: str, mode: str = "sim") -> dict:
    """Return normalized actions from live runtime -> provider scheme_options -> descriptor."""
    if mode not in ("sim", "real"):
        raise ValueError("Mode must be 'sim' or 'real'")
    body_spec = hub.registry.body(body_name)
    live = _live_trusted_actions(hub, body_name, mode)
    if live:
        return {"robot": body_name, "mode": mode, "source": "live", "actions": live}
    provider_actions = _provider_scheme_actions(body_spec, mode)
    if provider_actions:
        return {"robot": body_name, "mode": mode, "source": "provider", "actions": provider_actions}
    return {"robot": body_name, "mode": mode, "source": "descriptor", "actions": _descriptor_actions(body_spec, mode)}


def ensure_default_scheme(hub, body_name: str, mode: str) -> Scheme | None:
    """Create or reuse a safe default external control scheme so projects are never blocked."""
    if not body_name or mode not in ("sim", "real") or body_name not in hub.registry.bodies:
        return None
    resolved = resolve_robot_actions(hub, body_name, mode)
    actions = resolved["actions"]
    primitives = [a["name"] for a in actions if a["kind"] == "primitive"]
    skills = [a["name"] for a in actions if a["kind"] == "skill"]
    if primitives:
        desired_template = "external_vlm"
        desired_actions = primitives
    elif skills:
        desired_template = "external_skills"
        desired_actions = skills
    else:
        return None

    desired_set = set(desired_actions)
    for existing in hub.schemes.list():
        if existing.robot != body_name or existing.mode != mode:
            continue
        if existing.template == desired_template and set(existing.actions) <= desired_set:
            return existing

    body_spec = hub.registry.body(body_name)
    label = (body_spec.label or body_name)[:80]
    name = f"Default · {label} ({mode})"
    return hub.schemes.save({
        "name": name,
        "robot": body_name,
        "mode": mode,
        "template": desired_template,
        "actions": desired_actions,
    })
