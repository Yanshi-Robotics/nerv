"""AI-native self-description endpoints (/llms.txt, /api/ai/manifest) and UI Display Follow focus state."""
from __future__ import annotations

import json
from pathlib import Path
import re
import threading
import time
from typing import Any

from .. import __version__, paths
from ..managed import storage_root
from .mcp_host import current_mode


_ROUTE_RE = re.compile(r"^[A-Za-z0-9_./:-]{1,160}$")


class UiFocusState:
    """Thread-safe monotonic display-focus cursor driven by AI agents or CLI."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._route = "home"
        self._seq = 0
        self._updated_at = 0.0
        self._source = "ui"

    def get(self) -> dict[str, Any]:
        with self._lock:
            return {
                "route": self._route,
                "seq": self._seq,
                "updated_at": self._updated_at,
                "source": self._source,
            }

    def set(self, route: str, source: str = "agent") -> dict[str, Any]:
        cleaned = str(route or "").strip().lstrip("#").lstrip("/")
        if not cleaned or ".." in cleaned or not _ROUTE_RE.fullmatch(cleaned):
            raise ValueError("Invalid UI focus route")
        clean_source = str(source or "agent").strip()[:40] or "agent"
        with self._lock:
            self._seq += 1
            self._route = cleaned
            self._updated_at = time.time()
            self._source = clean_source
            return {
                "route": self._route,
                "seq": self._seq,
                "updated_at": self._updated_at,
                "source": self._source,
            }


ui_focus = UiFocusState()


def disk_layout(home: Path, storage: Path) -> list[dict[str, str]]:
    h = str(home)
    s = str(storage)
    return [
        {
            "id": "motion_policies",
            "folder": f"{h}/motion-policies/<policy-id>/",
            "purpose": "Imported and verified ONNX motion policy bundles (policy.onnx, contract.json, release.yaml)",
        },
        {
            "id": "huggingface_cache",
            "folder": f"{h}/models/huggingface/<sha256>/",
            "purpose": "Immutable pinned model snapshots downloaded from Hugging Face or HF_ENDPOINT mirror",
        },
        {
            "id": "motion_bindings",
            "folder": f"{h}/motion-bindings/<hash>.json",
            "purpose": "Active revision selection per installed motion policy",
        },
        {
            "id": "policy_artifacts",
            "folder": f"{h}/artifacts/<policy-id>/",
            "purpose": "Imported external manipulation checkpoints (artifact.json, check.json)",
        },
        {
            "id": "world_packs",
            "folder": f"{h}/world-packs/ and {s}/resources/worlds/<id>/<sha256>/",
            "purpose": "Official pure-data World Packs v2 activation pointers and content-addressed scene storage",
        },
        {
            "id": "scene_assets",
            "folder": f"{h}/assets/ and {h}/workspaces/assets/",
            "purpose": "Downloaded scene packages, immutable revisions, and editable personal copies",
        },
        {
            "id": "runtimes",
            "folder": f"{s}/envs/<component>/<hash>/ and {h}/runtimes/<component>.json",
            "purpose": "Isolated Python virtual environments for optional runtime components",
        },
        {
            "id": "workspace_state",
            "folder": f"{h}/projects/, {h}/world-instances/, {h}/agent-connections/",
            "purpose": "Projects, shared simulation world records, and local MCP client credentials",
        },
    ]


def load_policy_manifest() -> dict[str, Any]:
    """Read the official policy catalog manifest, falling back to checkout release/policy-catalog.json."""
    from .. import installation
    try:
        manifest, _ = installation.read_manifest()
    except (ValueError, OSError):
        manifest = {}
    if isinstance(manifest.get("policy_catalog"), dict) and manifest["policy_catalog"].get("schema") == 1:
        return manifest
    catalog_file = Path(paths.REGISTRY_ROOT) / "release" / "policy-catalog.json"
    if catalog_file.is_file():
        return {"policy_catalog": json.loads(catalog_file.read_text(encoding="utf-8"))}
    return manifest


def _catalog_policies() -> list[dict[str, Any]]:
    try:
        from .. import policy_catalog
        rows = policy_catalog.entries(load_policy_manifest())
    except Exception:
        return []
    return [
        {
            "id": r.get("id", ""),
            "name": r.get("name", ""),
            "format": r.get("format", ""),
            "robot": r.get("robot", ""),
            "environment": r.get("environment", ""),
            "repository": r.get("repository", ""),
            "commit": r.get("commit", ""),
            "version": r.get("version", ""),
            "license": r.get("license", ""),
        }
        for r in rows
    ]


def _installed_motion_policies(home: Path) -> list[dict[str, Any]]:
    try:
        from .. import motion_policies
        return list(motion_policies.manage(home, "policies", {}).get("policies", []))
    except Exception:
        return []


def _world_pack_inventory(home: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    try:
        from .. import world_packs
        catalog, _ = world_packs.load_world_catalog(home)
        installed = world_packs.list_installed_packs(home)
    except Exception:
        return [], []
    installed_ids = {row.get("id") for row in installed}
    official = [
        {
            "id": item.get("id", ""),
            "version": item.get("version", ""),
            "label": item.get("label", item.get("id", "")),
            "label_zh": item.get("label_zh", ""),
            "supports": sorted((item.get("supports") or {}).keys()),
            "required_capabilities": list(item.get("required_capabilities") or []),
            "installed": item.get("id") in installed_ids,
            "archive_bytes": (item.get("archive") or {}).get("bytes"),
        }
        for item in catalog
    ]
    return official, installed


def build_manifest(hub: Any, base_url: str) -> dict[str, Any]:
    """Build a dynamic, zero-secret machine-readable manifest for AI agents."""
    from ..brain_core.core import OPERATIONS
    from ..brain_core.discovery import DISCOVERY_OPERATIONS
    from .mcp_workspace import WORKSPACE_TOOLS

    home = Path(paths.NERV_HOME).expanduser().resolve()
    storage = Path(storage_root(home)).expanduser().resolve()
    mode = current_mode()
    home_args = ["--home", str(home)] if mode == "dev" else []
    base = base_url.rstrip("/")

    robots = [
        {
            "name": body.name,
            "label": body.label,
            "family": body.family,
            "modes": sorted(body.buses.keys()),
            "real_enabled": bool(body.buses.get("real") and body.buses["real"].enabled),
            "actions": [a.get("name", "") if isinstance(a, dict) else getattr(a, "name", "") for a in (body.actions or [])],
            "managed_policy_id": body.managed_policy_id,
        }
        for body in hub.registry.bodies.values()
    ]
    worlds = [
        {
            "name": world.name,
            "label": world.label,
            "kind": world.kind,
            "supports": sorted(world.supports.keys()),
            "supports_multi_robot": bool(getattr(world, "max_robots", 1) > 1 and not getattr(world, "single_node", False)),
            "max_robots": getattr(world, "max_robots", 1),
        }
        for world in hub.registry.worlds.values()
    ]
    official_policies = _catalog_policies()
    installed_policies = [
        {
            "id": p.get("id"),
            "robot": p.get("robot"),
            "selected": bool(p.get("selected")),
            "check_state": (p.get("check") or {}).get("state"),
        }
        for p in _installed_motion_policies(home)
    ]
    official_world_packs, installed_world_packs = _world_pack_inventory(home)

    return {
        "schema": 1,
        "service": "nerv",
        "version": __version__,
        "mode": mode,
        "base_url": base,
        "llms_txt_url": f"{base}/llms.txt",
        "manifest_url": f"{base}/api/ai/manifest",
        "nerv_home": str(home),
        "storage_root": str(storage),
        "disk_layout": disk_layout(home, storage),
        "robots": robots,
        "worlds": worlds,
        "official_world_packs": official_world_packs,
        "installed_world_packs": installed_world_packs,
        "official_policies": official_policies,
        "installed_policies": installed_policies,
        "mcp": {
            "workspace": {
                "transport": "stdio",
                "command": "nerv",
                "args": ["mcp", "--workspace", *home_args],
                "purpose": "Manage projects, simulation worlds, pairing, and UI display focus",
                "tools": list(WORKSPACE_TOOLS.keys()),
            },
            "brain": {
                "transport": "stdio",
                "command": "nerv",
                "args": ["mcp", "--client", "<CLIENT_ID>", *home_args],
                "purpose": "Drive robot Brains (Phase 1 discovery/allocation -> Phase 2 observe/acknowledge/action)",
                "phase1_tools": list(DISCOVERY_OPERATIONS.keys()),
                "phase2_tools": [k for k in OPERATIONS.keys() if k != "task_update"],
            },
        },
        "cli": {
            "status": f"nerv status{' --home ' + str(home) if mode == 'dev' else ''}",
            "projects": f"nerv projects list|create|launch|stop|delete{' --home ' + str(home) if mode == 'dev' else ''}",
            "worlds": f"nerv worlds list|create|start|stop|delete|packs|catalog|install-pack{' --home ' + str(home) if mode == 'dev' else ''}",
            "worlds_install_all": f"nerv worlds install-pack --all{' --home ' + str(home) if mode == 'dev' else ''}",
            "pair": f"nerv pair --name <agent> (--project <pid> | --world <wid>){' --home ' + str(home) if mode == 'dev' else ''}",
            "policy_catalog": "nerv policy catalog",
            "policy_install": f"nerv policy install-official <policy-id>{' --home ' + str(home) if mode == 'dev' else ''}",
            "policy_import_onnx": f"nerv policy import-onnx --id <id> --path <dir>{' --home ' + str(home) if mode == 'dev' else ''}",
            "ui_focus": f"nerv ui focus <route>{' --home ' + str(home) if mode == 'dev' else ''}",
        },
        "http": {
            "llms_txt": "GET /llms.txt",
            "manifest": "GET /api/ai/manifest",
            "status": "GET /api/status",
            "registry": "GET /api/registry",
            "world_packs": "GET /api/storage/world-packs",
            "projects": "GET/POST /api/projects",
            "world_instances": "GET/POST /api/world-instances",
            "ui_focus": "GET/POST /api/ui/focus",
        },
        "ui_focus": ui_focus.get(),
        "safety_boundaries": [
            "Physical hardware (mode == 'real') never auto-connects or auto-launches from MCP.",
            "Operator always owns physical clearance, hardware pre-flight confirmation, and instant E-STOP.",
            "Bearer tokens stay on disk inside NERV_HOME/agent-connections/clients/ and are never returned by AI endpoints or MCP tools.",
            "Robot perception exposes onboard sensors and telemetry only — zero simulator ground-truth leakage.",
        ],
    }


def render_llms_txt(hub: Any, base_url: str) -> str:
    """Render a concise, authoritative llms.txt handbook for external AI agents."""
    m = build_manifest(hub, base_url)
    home_flag = f" --home {m['nerv_home']}" if m["mode"] == "dev" else ""
    lines = [
        f"# NERV {m['version']} — AI-Native Robotics Control Plane",
        "",
        f"> Live Host: {m['base_url']} (mode: {m['mode']})",
        f"> Machine-Readable Manifest: {m['manifest_url']}",
        f"> Active NERV_HOME: {m['nerv_home']}",
        "",
        "## Architecture: Two Clean MCP Control Planes",
        "1. **Workspace MCP (`nerv mcp --workspace`)**: Inspect registry, create/launch/stop simulation projects and shared worlds, pair robot agents, and guide the user's browser showcase via `nerv_ui_focus`.",
        "2. **Robot Brain MCP (`nerv mcp --client <CLIENT_ID>`)**: Per-robot perception & control contract (Phase 1 discovery/allocation -> Phase 2 `capabilities`, `observe`, `acknowledge`, `control_acquire`, `task_start`, bounded actions, `task_cancel`).",
        "",
        "## Quickstart: Workspace MCP (.mcp.json)",
        "```json",
        '{',
        '  "mcpServers": {',
        '    "nerv-workspace": {',
        '      "command": "nerv",',
        f'      "args": {json.dumps(m["mcp"]["workspace"]["args"])}',
        '    }',
        '  }',
        '}',
        "```",
        "",
        "## Workspace MCP Tools",
        ", ".join(f"`{name}`" for name in m["mcp"]["workspace"]["tools"]),
        "",
        "## Robot Brain MCP Tools",
        f"- Phase 1 (Discovery): {', '.join(f'`{name}`' for name in m['mcp']['brain']['phase1_tools'])}",
        f"- Phase 2 (Bound Brain): {', '.join(f'`{name}`' for name in m['mcp']['brain']['phase2_tools'])}",
        "",
        "## CLI Automation",
        "```bash",
        f"nerv status{home_flag}",
        f"nerv worlds catalog{home_flag}",
        f"nerv worlds install-pack --all{home_flag}",
        f"nerv projects list{home_flag}",
        f"nerv worlds list{home_flag}",
        "nerv policy catalog",
        f"HF_ENDPOINT=https://hf-mirror.com nerv policy install-official <policy-id>{home_flag}",
        f"nerv ui focus robots{home_flag}",
        "```",
        "",
        f"## Registered Robots ({len(m['robots'])})",
    ]
    for r in m["robots"]:
        policy_note = f" · policy={r['managed_policy_id']}" if r["managed_policy_id"] else ""
        lines.append(f"- `{r['name']}` ({r['family']} · modes: {', '.join(r['modes'])}{policy_note})")
    lines.extend(["", f"## Registered Worlds ({len(m['worlds'])})"])
    for w in m["worlds"]:
        multi = f" · multi-robot max {w['max_robots']}" if w["supports_multi_robot"] else ""
        lines.append(f"- `{w['name']}` ({w['kind']}{multi} · supports: {', '.join(w['supports'])})")
    if m["official_policies"]:
        lines.extend(["", f"## Pinned Pre-trained Policies ({len(m['official_policies'])})"])
        for p in m["official_policies"]:
            lines.append(f"- `{p['id']}` ({p['format']} · {p['repository']}@{str(p['commit'])[:12]})")
    lines.extend(["", "## Local Disk Layout"])
    for item in m["disk_layout"]:
        lines.append(f"- `{item['folder']}` — {item['purpose']}")
    lines.extend(["", "## Hard Safety Boundaries"])
    for rule in m["safety_boundaries"]:
        lines.append(f"- {rule}")
    return "\n".join(lines) + "\n"
