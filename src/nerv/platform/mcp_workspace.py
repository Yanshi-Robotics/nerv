"""Local stdio Workspace MCP server (nerv mcp --workspace) over loopback HTTP.

Keeps workspace orchestration completely decoupled from internal Host locks by
talking strictly to the running local Host over loopback HTTP with bounded
timeouts, never auto-launching physical hardware and never exposing bearer tokens.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .. import paths


_EMPTY_OBJ = {"type": "object", "properties": {}, "additionalProperties": False}


WORKSPACE_TOOLS: dict[str, tuple[str, dict[str, Any]]] = {
    "nerv_status": (
        "Inspect live NERV Host status, version, NERV_HOME, active nodes, and running sessions.",
        _EMPTY_OBJ,
    ),
    "nerv_registry": (
        "Return all registered robots, worlds, tools, and robot-world compatibility matrix.",
        _EMPTY_OBJ,
    ),
    "nerv_library_status": (
        "Inspect active NERV_HOME disk layout, installed local policies, saved scene assets, and pinned official policy catalog.",
        _EMPTY_OBJ,
    ),
    "nerv_projects_list": (
        "List all NERV projects, active runs, and readiness checks.",
        _EMPTY_OBJ,
    ),
    "nerv_project_create": (
        "Create a new robot-world project in NERV.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1, "maxLength": 120},
                "robot": {"type": "string", "minLength": 1},
                "world": {"type": "string", "minLength": 1},
                "mode": {"type": "string", "enum": ["sim", "real"]},
                "execution": {"type": "string"},
            },
            "required": ["name", "robot", "world"],
            "additionalProperties": False,
        },
    ),
    "nerv_project_launch_sim": (
        "Launch a simulation project and start its active run. Strictly refuses physical hardware (mode == 'real') projects.",
        {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "minLength": 1},
                "world_instance_id": {"type": "string"},
            },
            "required": ["project_id"],
            "additionalProperties": False,
        },
    ),
    "nerv_project_stop": (
        "Stop the active run of a NERV project.",
        {
            "type": "object",
            "properties": {"project_id": {"type": "string", "minLength": 1}},
            "required": ["project_id"],
            "additionalProperties": False,
        },
    ),
    "nerv_project_delete": (
        "Delete a stopped NERV project.",
        {
            "type": "object",
            "properties": {"project_id": {"type": "string", "minLength": 1}},
            "required": ["project_id"],
            "additionalProperties": False,
        },
    ),
    "nerv_worlds_list": (
        "List shared simulation world instances and their robot rosters.",
        _EMPTY_OBJ,
    ),
    "nerv_world_create": (
        "Create a shared simulation world instance for single- or multi-robot orchestration.",
        {
            "type": "object",
            "properties": {
                "world": {"type": "string", "minLength": 1},
                "robot_profile": {"type": "string", "minLength": 1},
                "max_robots": {"type": "integer", "minimum": 1, "maximum": 16},
            },
            "required": ["world", "robot_profile"],
            "additionalProperties": False,
        },
    ),
    "nerv_world_start": (
        "Start and prepare an existing simulation world instance.",
        {
            "type": "object",
            "properties": {"world_instance_id": {"type": "string", "minLength": 1}},
            "required": ["world_instance_id"],
            "additionalProperties": False,
        },
    ),
    "nerv_world_stop": (
        "Stop a running simulation world instance and clean up its sessions.",
        {
            "type": "object",
            "properties": {"world_instance_id": {"type": "string", "minLength": 1}},
            "required": ["world_instance_id"],
            "additionalProperties": False,
        },
    ),
    "nerv_world_delete": (
        "Delete a stopped simulation world instance.",
        {
            "type": "object",
            "properties": {"world_instance_id": {"type": "string", "minLength": 1}},
            "required": ["world_instance_id"],
            "additionalProperties": False,
        },
    ),
    "nerv_agent_quick_pair": (
        "Pair a Robot Brain MCP agent to a project (mode='attach') or shared world (mode='world'). Credentials stay on disk; raw tokens are never returned.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1, "maxLength": 80},
                "mode": {"type": "string", "enum": ["attach", "world"]},
                "project_id": {"type": "string"},
                "world_instance_id": {"type": "string"},
                "max_instances": {"type": "integer", "minimum": 1, "maximum": 16},
                "allow_control": {"type": "boolean"},
            },
            "required": ["name", "mode"],
            "additionalProperties": False,
        },
    ),
    "nerv_agent_connections_list": (
        "List paired external Robot Brain MCP agent connections (without secret tokens).",
        _EMPTY_OBJ,
    ),
    "nerv_agent_connection_revoke": (
        "Immediately revoke an external Robot Brain MCP agent connection.",
        {
            "type": "object",
            "properties": {"connection_id": {"type": "string", "minLength": 1}},
            "required": ["connection_id"],
            "additionalProperties": False,
        },
    ),
    "nerv_ui_focus": (
        "Focus the user's browser showcase display onto a route (e.g. 'home', 'projects', 'robots', 'robots/<name>', 'worlds/<name>', 'project/<id>', 'orchestrator', 'orchestrator/harness', 'for-ai', 'library/policies').",
        {
            "type": "object",
            "properties": {"route": {"type": "string", "minLength": 1, "maxLength": 160}},
            "required": ["route"],
            "additionalProperties": False,
        },
    ),
}


def _safe_id(value: str, label: str = "identifier") -> str:
    text = str(value or "").strip()
    if not text or "/" in text or "\\" in text or ".." in text:
        raise ValueError(f"Invalid {label}")
    return quote(text, safe="")


class WorkspaceBridge:
    """Loopback HTTP client used by the Workspace MCP stdio server."""

    def __init__(self, *, root: str | Path | None = None, base_url: str | None = None, transport=None):
        self.home = Path(root).expanduser().resolve() if root else Path(paths.NERV_HOME).expanduser().resolve()
        self.receipt_path = self.home / "agent-host.json"
        self.instance_id: str | None = None
        if base_url is not None:
            parsed = urlsplit(base_url)
            if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
                raise ValueError("Workspace MCP requires a loopback HTTP Host URL")
            self.base_url = base_url.rstrip("/")
        else:
            try:
                host = json.loads(self.receipt_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise ValueError("NERV Host is not running. Start NERV first.") from None
            parsed = urlsplit(str(host.get("url") or ""))
            if (
                parsed.scheme != "http"
                or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or parsed.path not in ("", "/")
                or host.get("stopped")
                or not host.get("instance_id")
            ):
                raise ValueError("Invalid or stopped local NERV Host receipt; start NERV first.")
            self.base_url = str(host["url"]).rstrip("/")
            self.instance_id = str(host["instance_id"])
        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(60, connect=5),
            transport=transport,
        )

    def _check_host_alive(self) -> None:
        if self.instance_id is None:
            return
        try:
            current = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError("NERV Host stopped; reconnect after starting NERV") from None
        if current.get("stopped") or current.get("instance_id") != self.instance_id:
            raise ValueError("NERV Host restarted; reconnect this Workspace MCP session")

    async def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        self._check_host_alive()
        try:
            resp = await self.client.request(method, path, json=body)
        except httpx.HTTPError as error:
            raise ValueError(f"NERV Host unreachable: {error}") from None
        try:
            data = resp.json()
        except ValueError:
            data = {"detail": resp.text}
        if resp.status_code >= 400:
            detail = data.get("detail") if isinstance(data, dict) else str(data)
            raise ValueError(detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False))
        return data

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        if name == "nerv_status":
            status = await self._request("GET", "/api/status")
            nodes = await self._request("GET", "/api/nodes")
            sessions = await self._request("GET", "/api/sessions")
            focus = await self._request("GET", "/api/ui/focus")
            return {"status": status, "nodes": nodes, "sessions": sessions, "ui_focus": focus}
        if name == "nerv_registry":
            return await self._request("GET", "/api/registry")
        if name == "nerv_library_status":
            manifest = await self._request("GET", "/api/ai/manifest")
            assets = await self._request("GET", "/api/storage/assets")
            return {
                "nerv_home": manifest.get("nerv_home"),
                "storage_root": manifest.get("storage_root"),
                "disk_layout": manifest.get("disk_layout"),
                "official_world_packs": manifest.get("official_world_packs", []),
                "installed_world_packs": manifest.get("installed_world_packs", []),
                "installed_policies": manifest.get("installed_policies"),
                "official_policies": manifest.get("official_policies"),
                "assets": assets.get("assets", []),
                "archived_assets": assets.get("archived", []),
            }
        if name == "nerv_projects_list":
            items = await self._request("GET", "/api/projects")
            return {"projects": items if isinstance(items, list) else items.get("projects", [])}
        if name == "nerv_project_create":
            payload = {
                "name": args["name"],
                "robot": args["robot"],
                "world": args["world"],
                "mode": args.get("mode", "sim"),
                "execution": args.get("execution", "external_vlm"),
            }
            return await self._request("POST", "/api/projects", payload)
        if name == "nerv_project_launch_sim":
            pid = _safe_id(args["project_id"], "project_id")
            detail = await self._request("GET", f"/api/projects/{pid}")
            project = detail.get("project") if isinstance(detail, dict) else None
            if not isinstance(project, dict):
                raise ValueError("Project not found")
            if project.get("mode") == "real":
                raise ValueError(
                    "Refused: physical hardware projects require explicit operator pre-flight confirmation "
                    "in the NERV UI (hardware_connect_required)."
                )
            body: dict[str, Any] = {}
            if args.get("world_instance_id"):
                body["world_instance_id"] = args["world_instance_id"]
            return await self._request("POST", f"/api/projects/{pid}/launch", body)
        if name == "nerv_project_stop":
            pid = _safe_id(args["project_id"], "project_id")
            detail = await self._request("GET", f"/api/projects/{pid}")
            active = (detail or {}).get("active_run")
            if not active or not active.get("id"):
                return {"ok": True, "note": "Project has no active run"}
            rid = _safe_id(active["id"], "run_id")
            return await self._request("POST", f"/api/projects/{pid}/runs/{rid}/stop", {})
        if name == "nerv_project_delete":
            pid = _safe_id(args["project_id"], "project_id")
            return await self._request("DELETE", f"/api/projects/{pid}")
        if name == "nerv_worlds_list":
            items = await self._request("GET", "/api/world-instances")
            return {"worlds": items if isinstance(items, list) else items}
        if name == "nerv_world_create":
            payload: dict[str, Any] = {
                "scene": args["world"],
                "robot_profile": args["robot_profile"],
            }
            if "max_robots" in args:
                payload["topology_policy"] = {"max_robots": args["max_robots"], "allow_agent_changes": True}
            return await self._request("POST", "/api/world-instances", payload)
        if name == "nerv_world_start":
            wid = _safe_id(args["world_instance_id"], "world_instance_id")
            return await self._request("POST", f"/api/world-instances/{wid}/start", {})
        if name == "nerv_world_stop":
            wid = _safe_id(args["world_instance_id"], "world_instance_id")
            return await self._request("POST", f"/api/world-instances/{wid}/stop", {})
        if name == "nerv_world_delete":
            wid = _safe_id(args["world_instance_id"], "world_instance_id")
            return await self._request("DELETE", f"/api/world-instances/{wid}")
        if name == "nerv_agent_quick_pair":
            result = await self._request("POST", "/api/agent-connections/quick-pair", args)
            if isinstance(result, dict):
                result = {k: v for k, v in result.items() if k != "token"}
                result["token_redacted"] = True
                result["credential_note"] = (
                    "Credential stored locally under NERV_HOME/agent-connections/clients/; "
                    "launch Robot Brain MCP via cli_command or mcp_json."
                )
            return result
        if name == "nerv_agent_connections_list":
            items = await self._request("GET", "/api/agent-connections")
            return {"connections": items if isinstance(items, list) else items.get("connections", [])}
        if name == "nerv_agent_connection_revoke":
            cid = _safe_id(args["connection_id"], "connection_id")
            return await self._request("POST", f"/api/agent-connections/{cid}/revoke", {})
        if name == "nerv_ui_focus":
            return await self._request("POST", "/api/ui/focus", {"route": args["route"], "source": "workspace-mcp"})
        raise ValueError(f"Unknown Workspace MCP tool: {name}")

    async def close(self) -> None:
        await self.client.aclose()


async def serve(*, root: str | Path | None = None) -> None:
    from jsonschema import validate
    from jsonschema.exceptions import ValidationError
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool

    bridge = WorkspaceBridge(root=root)
    server = Server("nerv-workspace")

    @server.list_tools()
    async def list_tools():
        return [
            Tool(name=name, description=description, inputSchema=schema)
            for name, (description, schema) in WORKSPACE_TOOLS.items()
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any] | None):
        if name not in WORKSPACE_TOOLS:
            raise ValueError(f"Unknown Workspace MCP tool: {name}")
        try:
            validate(arguments or {}, WORKSPACE_TOOLS[name][1])
            result = await bridge.call(name, arguments or {})
            return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, allow_nan=False))]
        except ValidationError as error:
            raise ValueError(f"Invalid Workspace MCP arguments: {error.message}") from None
        except ValueError as error:
            raise ValueError(str(error)) from None
        except Exception:
            raise ValueError("NERV Workspace MCP request failed; inspect Host status before retrying.") from None

    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        await bridge.close()


def main(*, root: str | Path | None = None) -> int:
    import sys
    try:
        asyncio.run(serve(root=root))
        return 0
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 1
