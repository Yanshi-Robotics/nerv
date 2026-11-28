"""Load body, world and tool registries from source, installed and extra roots."""
from __future__ import annotations

import os
import json
from pathlib import Path

import yaml

from ... import config, paths
from .schema import (
    KIND_REAL,
    BodySpec,
    ToolNodeSpec,
    WorldSpec,
    world_effective_max_robots,
    world_explore_ready,
    world_is_single_node,
    world_supports_multi_robot,
)


def _expand(obj):
    if isinstance(obj, str):
        return config.env_expand(obj)
    if isinstance(obj, list):
        return [_expand(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _expand(v) for k, v in obj.items()}
    return obj


def _read_yaml(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    # Installed modules store JSON in descriptor files named *.yaml. YAML 1.1
    # interprets JSON exponents such as 1e-06 as strings, changing qualified
    # numeric control contracts. Preserve JSON types before the YAML fallback.
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        value = yaml.safe_load(raw)
    return _expand(value or {})


def _guidance(d: str) -> str:
    p = os.path.join(d, "guidance.md")
    if os.path.isfile(p):
        with open(p, encoding="utf-8") as f:
            return f.read().strip()
    return ""


_PATH_KEYS = ("assets_root",)


def _resolve(data: dict, key: str, base: str) -> None:
    v = data.get(key)
    if isinstance(v, str) and v and not os.path.isabs(v):
        data[key] = os.path.normpath(os.path.join(base, v))


def _resolve_paths(data: dict, base: str | None = None) -> dict:
    """Relative paths in a registry file resolve against the scanned registry root
    (falling back to the repository root), so both source checkouts and extra
    registry paths locate their scenes and assets without extra env vars."""
    root = base or paths.REPO_ROOT
    for k in _PATH_KEYS:
        _resolve(data, k, root)
    for sk in (data.get("skills") or {}).values():
        if isinstance(sk, dict):
            if not str(sk.get('policy', '')).startswith('managed:'):
                _resolve(sk, "policy", root)
            _resolve(sk, "manifest", root)
    return data


def _roots() -> list[str]:
    extra = [p for p in os.environ.get("NERV_REGISTRY_PATHS", "").split(os.pathsep) if p.strip()]
    modules = []
    for record in sorted((Path(paths.NERV_HOME) / "runtimes").glob("*.json")):
        value = json.loads(record.read_text(encoding="utf-8"))
        if value.get("registry_root"):
            modules.append(value["registry_root"])
    return [paths.REGISTRY_ROOT, *modules, paths.NERV_HOME] + extra


class Registry:
    def __init__(self, roots: list[str] | None = None) -> None:
        self.bodies: dict[str, BodySpec] = {}
        self.worlds: dict[str, WorldSpec] = {}
        self.tools: dict[str, ToolNodeSpec] = {}
        for root in (roots or _roots()):
            root_str = str(root)
            self._scan(os.path.join(root_str, "bodies"), "body.yaml", BodySpec, self.bodies, base=root_str)
            self._scan(paths.world_registry_dir(root_str), "world.yaml", WorldSpec, self.worlds, base=root_str)
            self._scan(os.path.join(root_str, "tools"), "tool.yaml", ToolNodeSpec, self.tools, base=root_str)
        from ...motion_policies import selected_binding
        for spec in self.bodies.values():
            for skill in spec.skills.values():
                if not skill.policy.startswith('managed:'):
                    continue
                key = skill.policy.removeprefix('managed:')
                if not spec.managed_policy_id:
                    spec.managed_policy_id = key
                try:
                    record = selected_binding(paths.NERV_HOME, key, spec.family, spec.policy_robot)
                    skill.policy = record['path']
                    skill.policy_record = record
                except FileNotFoundError:
                    skill.policy = ''
                    spec.policy_error = f'Import and check policy {key}: not installed yet'
                except (OSError, ValueError, KeyError) as error:
                    skill.policy = ''
                    detail = str(error)
                    if os.sep in detail or (os.altsep and os.altsep in detail):
                        detail = 'policy check failed'
                    spec.policy_error = f'Import and check policy {key}: {detail}'
        from ...world_packs import load_world_pack_specs
        pack_worlds, pack_errors = load_world_pack_specs(paths.NERV_HOME)
        for pack_name, pack_spec in pack_worlds.items():
            # Source checkout / explicit roots take precedence over installed packs of the same name.
            if pack_name not in self.worlds:
                self.worlds[pack_name] = pack_spec
        from ...asset_runtime import worlds
        installed, self.asset_errors = worlds(paths.NERV_HOME, self.bodies)
        self.asset_errors = [*pack_errors, *self.asset_errors]
        self.worlds.update(installed)

    def _scan(self, d: str, fname: str, model, out: dict, base: str | None = None) -> None:
        if not os.path.isdir(d):
            return
        for entry in sorted(os.listdir(d)):
            p = os.path.join(d, entry, fname)
            if not os.path.isfile(p):
                continue
            data = _resolve_paths(_read_yaml(p), base=base)
            data.setdefault("name", entry)
            data["dir"] = os.path.join(d, entry)
            data.setdefault("guidance", _guidance(data["dir"]))
            if model is BodySpec and data["name"] in out:
                previous = out[data["name"]].model_dump()
                merged_buses = dict(previous["buses"])
                for bus_key, bus_val in (data.get("buses") or {}).items():
                    if isinstance(bus_val, dict) and isinstance(merged_buses.get(bus_key), dict):
                        prev_bus = merged_buses[bus_key]
                        next_bus = dict(bus_val)
                        for scalar_key in ("python", "url", "command"):
                            if not next_bus.get(scalar_key) and prev_bus.get(scalar_key):
                                next_bus[scalar_key] = prev_bus[scalar_key]
                        for dict_key in ("settings", "env"):
                            if prev_bus.get(dict_key):
                                next_bus[dict_key] = {**prev_bus[dict_key], **(next_bus.get(dict_key) or {})}
                        merged_buses[bus_key] = next_bus
                    else:
                        merged_buses[bus_key] = bus_val
                data["buses"] = merged_buses
                data["skills"] = {**previous["skills"], **data.get("skills", {})}
                for meta_key in ("tagline", "tagline_zh", "description", "description_zh", "preview", "actions"):
                    if not data.get(meta_key) and previous.get(meta_key):
                        data[meta_key] = previous[meta_key]
            elif model is WorldSpec and data["name"] in out:
                previous = out[data["name"]].model_dump()
                if previous.get("env"):
                    data["env"] = {**previous["env"], **(data.get("env") or {})}
                for meta_key in ("python", "label_zh", "description", "description_zh", "highlights", "highlights_zh", "controls_summary", "cover", "hero_video"):
                    if not data.get(meta_key) and previous.get(meta_key):
                        data[meta_key] = previous[meta_key]
            spec = model(**data)
            out[spec.name] = spec       # append-only: later roots may add, never silently drop

    def body(self, name: str) -> BodySpec:
        if name not in self.bodies:
            raise KeyError(f"no body named {name!r}; known: {', '.join(self.bodies) or '(none)'}")
        return self.bodies[name]

    def world(self, name: str) -> WorldSpec:
        if name not in self.worlds:
            raise KeyError(f"no world named {name!r}; known: {', '.join(self.worlds) or '(none)'}")
        return self.worlds[name]

    def tool(self, name: str) -> ToolNodeSpec:
        if name not in self.tools:
            raise KeyError(f"no tool named {name!r}; known: {', '.join(self.tools) or '(none)'}")
        return self.tools[name]

    @staticmethod
    def _world_summary_entry(w: WorldSpec) -> dict:
        single_node = world_is_single_node(w)
        return {
            **w.model_dump(exclude={"guidance"}),
            "single_node": single_node,
            "supports_multi_robot": world_supports_multi_robot(w),
            "effective_max_robots": world_effective_max_robots(w),
            "explore_ready": world_explore_ready(w),
        }

    def _real_world_spec(self) -> WorldSpec | None:
        real_bodies = [
            b for b in self.bodies.values()
            if KIND_REAL in b.buses and b.buses[KIND_REAL].enabled
        ]
        if not real_bodies:
            return None
        return WorldSpec(
            name="real-world",
            kind=KIND_REAL,
            label="Real World",
            label_zh="真实世界",
            engine="hardware",
            max_robots=1,
            single_node=True,
            cover="/worlds/real-world/cover.webp",
            hero_video="/worlds/real-world/hero.mp4",
            description=(
                "Your physical laboratory or workspace with live hardware sensors, "
                "pre-power safety checks, and supervised operator control."
            ),
            description_zh=(
                "你的真实物理实验场地，支持实体传感器接入、上电前安全检查与本地操作员监督。"
            ),
            highlights=[
                "Live physical sensors and local hardware buses",
                "Pre-power safety checklist with explicit operator confirmation",
                "Single-entity supervised safety mode",
            ],
            highlights_zh=[
                "实时实体传感器与本地硬件总线接入",
                "上电前安全检查与操作员显式确认",
                "单实体安全监督模式",
            ],
            controls_summary=[
                {
                    "id": "pre_power_safety",
                    "label": "Pre-power safety checklist",
                    "label_zh": "上电前安全检查",
                    "description": "Verify ports, calibration, and camera streams before energizing physical actuators.",
                    "description_zh": "在给实体电机上力前逐项确认串口、标定文件与相机视频流。",
                    "scope": "safety",
                },
                {
                    "id": "estop",
                    "label": "Instant E-STOP & torque hold",
                    "label_zh": "即时急停与安全保持",
                    "description": "Cancel active runs and disarm immediately while keeping physical supervision intact.",
                    "description_zh": "随时一键中断运行并撤防，保持现场监督安全边界。",
                    "scope": "safety",
                },
            ],
            supports={b.name: "" for b in real_bodies},
        )

    def summary(self) -> dict:
        from .compat import check, matrix
        worlds_out = [
            self._world_summary_entry(w)
            for w in self.worlds.values()
            if w.asset.get("current", True)
        ]
        matrix_out = matrix(self)
        real_spec = self._real_world_spec()
        if real_spec is not None:
            real_entry = {
                **real_spec.model_dump(exclude={"guidance"}),
                "single_node": True,
                "supports_multi_robot": False,
                "effective_max_robots": 1,
                "explore_ready": False,
            }
            real_rows = []
            for b in self.bodies.values():
                ok, reason = check(real_spec, b)
                real_rows.append({"world": real_spec.name, "body": b.name, "ok": ok, "reason": reason})
            worlds_out = [real_entry, *worlds_out]
            matrix_out = [*real_rows, *matrix_out]
        return {
            "bodies": [b.model_dump(exclude={"guidance"}) for b in self.bodies.values()],
            "worlds": worlds_out,
            "agent_tools": [t.model_dump(exclude={"guidance"}) for t in self.tools.values()],
            "asset_errors": self.asset_errors,
            "matrix": matrix_out,
        }
