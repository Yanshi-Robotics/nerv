"""The nerv command."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from dotenv import load_dotenv

from .. import __version__, config, paths


def _hub():
    from .hub import Nerv
    return Nerv()


def cmd_registry(a) -> int:
    from .registry import Registry
    reg = Registry()
    print("bodies:")
    for b in reg.bodies.values():
        print(f"  {b.name:<24} family={b.family:<9} buses={','.join(b.buses)}  skills={','.join(b.skills) or '-'}")
    print("worlds:")
    for w in reg.worlds.values():
        print(f"  {w.name:<24} kind={w.kind:<5} supports={','.join(w.supports) or '-'}  ambient={','.join(s.name for s in w.ambient) or '-'}")
    print("tools:")
    for t in reg.tools.values():
        print(f"  {t.name:<24} {t.module or t.url}")
    print("compatibility:")
    from .registry.compat import matrix
    for row in matrix(reg):
        print(f"  {row['world']:<12} × {row['body']:<24} {'ok' if row['ok'] else 'refused: ' + row['reason']}")
    return 0


def cmd_doctor(a) -> int:
    from pathlib import Path
    from .registry import Registry
    print(f"nerv {__version__}")
    print(f"data root      {paths.DATA_ROOT}")
    print(f".env           {paths.ENV_FILE} {'(present)' if os.path.isfile(paths.ENV_FILE) else '(missing)'}")
    print(f"node ports     {config.NODE_PORTS}")
    legacy_preview = Path.home() / ".nerv" / "profiles" / "preview"
    if legacy_preview.exists():
        print(f"legacy preview {legacy_preview} (untouched — removed in 0.9.9; review or migrate manually)")
    print("Runtime dependencies are checked in their selected interpreter with nerv-runtime check.")
    reg = Registry()
    for w in reg.worlds.values():
        for body, arena in w.supports.items():
            p = os.path.join(w.assets_root, arena) if w.assets_root else arena
            print(f"arena {w.name}×{body}: {p} {'ok' if os.path.isfile(p) else '⚠ missing'}")
    for b in reg.bodies.values():
        for sk, d in b.skills.items():
            print(f"policy {b.name}.{sk}: {d.manifest or d.policy} {'present' if os.path.exists(d.manifest or d.policy) else 'missing'}")
    return 0


def cmd_mcp(a) -> int:
    if getattr(a, "workspace", False):
        from .mcp_workspace import main as workspace_main
        return workspace_main(root=a.home)
    from .mcp_host import main
    return main(client_id=a.client, brain_id=a.brain, root=a.home, channel=a.channel)


def cmd_serve(a) -> int:
    import uvicorn
    from .serving import BrowserServer
    host = a.host or config.SERVE_HOST
    port = a.port or config.SERVE_PORT
    # Update config and env BEFORE uvicorn imports nerv.platform.server:app.
    config.SERVE_HOST = host
    config.SERVE_PORT = port
    loopback_ports = dict.fromkeys([port, 8170, 8100])
    extra_origins = [
        origin
        for p in loopback_ports
        for origin in (f"http://localhost:{p}", f"http://127.0.0.1:{p}")
    ]
    config.CORS_ORIGINS = list(dict.fromkeys([*config.CORS_ORIGINS, *extra_origins]))
    os.environ["NERV_CORS_ORIGINS"] = ",".join(config.CORS_ORIGINS)

    def request_shutdown():
        from .server import request_shutdown as begin
        begin()
    class PairedHostServer(BrowserServer):
        receipt = None

        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started and not self.should_exit:
                from .mcp_host import publish_host
                bound_port = self.servers[0].sockets[0].getsockname()[1]
                self.receipt = publish_host(paths.NERV_HOME, self.config.host, bound_port)
                if self.receipt:
                    from .server import app
                    app.state.agent_host_instance = self.receipt["instance_id"]

    server = PairedHostServer(uvicorn.Config(
        "nerv.platform.server:app", host=host,
        port=port, log_level="info",
        timeout_graceful_shutdown=config.SERVE_SHUTDOWN_TIMEOUT_S),
        open_browser=not a.no_browser, before_shutdown=request_shutdown)
    from filelock import FileLock
    from pathlib import Path
    from ..managed import lease, storage_root
    Path(paths.NERV_HOME).mkdir(parents=True, exist_ok=True)
    with FileLock(str(Path(paths.NERV_HOME) / "host-running.lock"), timeout=0), \
            lease(storage_root(paths.NERV_HOME), [sys.prefix]):
        if (Path(paths.NERV_HOME) / "update-pending.json").exists():
            raise ValueError("An update was interrupted. Run nerv rollback before starting NERV.")
        try:
            server.run()
        finally:
            receipt_path = Path(paths.NERV_HOME) / "agent-host.json"
            if server.receipt and receipt_path.exists():
                current = json.loads(receipt_path.read_text())
                if current.get("instance_id") == server.receipt["instance_id"]:
                    # Retain the record as an explicit stopped state, not a live endpoint.
                    from ..install_system import atomic_json
                    atomic_json(receipt_path, {**current, "stopped": True})
    return 0


def cmd_node(a) -> int:
    rest = a.rest
    if a.node == "world":
        from ..world.__main__ import main as m
        return m(rest)
    print("node must be world (use nerv-runtime serve for runtime workers)", file=sys.stderr)
    return 2


def cmd_conformance(a) -> int:
    from ..nerve.conformance import run
    rep = run(a.url, kind=a.kind)
    print(rep.render())
    return 0 if rep.ok else 1


def cmd_session(a) -> int:
    if a.action == "list":
        hub = _hub()
        for s in hub.store.list():
            print(json.dumps(s, ensure_ascii=False))
        return 0
    return 2


def _cli_home(home: str | None = None):
    from pathlib import Path
    if home:
        return Path(home).expanduser().resolve()
    return Path(paths.NERV_HOME)


def _running_host_url(home) -> str | None:
    from urllib.parse import urlsplit
    receipt = home / "agent-host.json"
    if not receipt.is_file():
        return None
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if data.get("stopped"):
        return None
    url = str(data.get("url") or "")
    parsed = urlsplit(url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
        return None
    return url.rstrip("/")


def _host_request(home, method: str, path: str, body: dict | None = None, *, timeout: float = 30.0):
    import httpx
    host_url = _running_host_url(home)
    if not host_url:
        raise ValueError("NERV Host is not running; start NERV first.")
    url = host_url + path
    try:
        upper = method.upper()
        if upper == "GET":
            resp = httpx.get(url, timeout=timeout, trust_env=False)
        elif upper == "POST":
            kwargs = {"timeout": timeout, "trust_env": False}
            if body is not None:
                kwargs["json"] = body
            resp = httpx.post(url, **kwargs)
        elif upper == "DELETE":
            resp = httpx.delete(url, timeout=timeout, trust_env=False)
        else:
            resp = httpx.request(upper, url, json=body, timeout=timeout, trust_env=False)
    except httpx.HTTPError as error:
        raise ValueError(f"Failed to contact running NERV Host: {error}") from None
    try:
        data = resp.json()
    except ValueError:
        data = {"detail": resp.text}
    if resp.status_code >= 400:
        detail = data.get("detail") if isinstance(data, dict) else str(data)
        raise ValueError(detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False))
    return data


def cmd_status(a) -> int:
    home = _cli_home(getattr(a, "home", None))
    host_url = _running_host_url(home)
    if not host_url:
        print(json.dumps({"running": False, "version": __version__, "nerv_home": str(home)}, indent=2, ensure_ascii=False))
        return 0
    try:
        status = _host_request(home, "GET", "/api/status", timeout=5.0)
        projects = _host_request(home, "GET", "/api/projects", timeout=5.0)
        worlds = _host_request(home, "GET", "/api/world-instances", timeout=5.0)
        focus = _host_request(home, "GET", "/api/ui/focus", timeout=5.0)
        proj_list = projects if isinstance(projects, list) else projects.get("projects", [])
        world_list = worlds if isinstance(worlds, list) else []
        print(json.dumps({
            "running": True,
            "host_url": host_url,
            "nerv_home": str(home),
            "status": status,
            "projects_count": len(proj_list),
            "worlds_count": len(world_list),
            "ui_focus": focus,
        }, indent=2, ensure_ascii=False))
        return 0
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1


def cmd_projects(a) -> int:
    from .projects import ProjectStore, _id
    home = _cli_home(getattr(a, "home", None))
    try:
        if a.action == "list":
            if _running_host_url(home):
                try:
                    data = _host_request(home, "GET", "/api/projects", timeout=5.0)
                    print(json.dumps(data, indent=2, ensure_ascii=False))
                    return 0
                except ValueError:
                    pass
            items = ProjectStore(home / "projects").list()
            print(json.dumps(items, indent=2, ensure_ascii=False))
            return 0
        if a.action == "create":
            if not a.name or not a.robot or not a.world:
                raise ValueError("Specify --name, --robot, and --world")
            payload = {
                "name": a.name,
                "robot": a.robot,
                "world": a.world,
                "mode": a.mode,
                "execution": a.execution,
            }
            print(json.dumps(_host_request(home, "POST", "/api/projects", payload), indent=2, ensure_ascii=False))
            return 0
        if a.action in ("launch", "stop", "delete"):
            if not a.pid:
                raise ValueError(f"Provide a project ID: nerv projects {a.action} <pid>")
            pid = _id(a.pid)
            if a.action == "launch":
                detail = _host_request(home, "GET", f"/api/projects/{pid}", timeout=10.0)
                if (detail.get("project") or {}).get("mode") == "real":
                    raise ValueError(
                        "Refused: physical hardware projects require operator pre-flight confirmation in the NERV UI."
                    )
                body = {"world_instance_id": a.world_instance_id} if a.world_instance_id else {}
                print(json.dumps(_host_request(home, "POST", f"/api/projects/{pid}/launch", body, timeout=60.0), indent=2, ensure_ascii=False))
                return 0
            if a.action == "stop":
                detail = _host_request(home, "GET", f"/api/projects/{pid}", timeout=10.0)
                active = detail.get("active_run")
                if not active or not active.get("id"):
                    print(json.dumps({"ok": True, "note": "Project has no active run"}, indent=2, ensure_ascii=False))
                    return 0
                rid = _id(active["id"])
                print(json.dumps(_host_request(home, "POST", f"/api/projects/{pid}/runs/{rid}/stop", {}), indent=2, ensure_ascii=False))
                return 0
            print(json.dumps(_host_request(home, "DELETE", f"/api/projects/{pid}"), indent=2, ensure_ascii=False))
            return 0
        return 2
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1


def cmd_worlds(a) -> int:
    from .projects import _id
    home = _cli_home(getattr(a, "home", None))
    worlds_dir = home / "world-instances"
    try:
        if a.action == "packs":
            from .. import world_packs
            installed = world_packs.list_installed_packs(home)
            print(json.dumps({"nerv_home": str(home), "packs": installed}, indent=2, ensure_ascii=False))
            return 0
        if a.action == "catalog":
            from .. import world_packs
            entries, _ = world_packs.load_world_catalog(home, manifest_path=getattr(a, "manifest", None))
            installed_ids = {row["id"] for row in world_packs.list_installed_packs(home)}
            enriched = [{**entry, "installed": entry["id"] in installed_ids} for entry in entries]
            print(json.dumps({"world_packs": enriched}, indent=2, ensure_ascii=False))
            return 0
        if a.action == "install-pack":
            from .. import world_packs
            entries, manifest_dir = world_packs.load_world_catalog(home, manifest_path=getattr(a, "manifest", None))
            bundle_dir = getattr(a, "bundle", None) or manifest_dir
            if getattr(a, "all", False):
                targets = entries
            else:
                target_id = a.wid or a.world
                if not target_id:
                    raise ValueError("Provide a World Pack ID or --all: nerv worlds install-pack <world-id|--all>")
                targets = [entry for entry in entries if entry["id"] == target_id]
                if not targets:
                    raise ValueError(f"Unknown official World Pack: {target_id}")
            if not targets:
                raise ValueError("Official World Pack catalog is empty")
            installed = [
                world_packs.install_official_pack(home, entry, bundle_dir=bundle_dir)
                for entry in targets
            ]
            print(json.dumps({"ok": True, "installed": installed}, indent=2, ensure_ascii=False))
            return 0
        if a.action == "import-pack":
            from .. import world_packs
            archive_path = getattr(a, "path", "") or a.wid
            if not archive_path:
                raise ValueError("Provide a World Pack archive path: nerv worlds import-pack --path <pack.zip>")
            pointer = world_packs.install_pack(home, archive_path)
            print(json.dumps({"ok": True, "installed": pointer}, indent=2, ensure_ascii=False))
            return 0
        if a.action == "remove-pack":
            from .. import world_packs
            target_id = a.wid or a.world
            if not target_id:
                raise ValueError("Provide a World Pack ID: nerv worlds remove-pack <world-id>")
            print(json.dumps(world_packs.remove_pack(home, target_id), indent=2, ensure_ascii=False))
            return 0
        if a.action == "list":
            if _running_host_url(home):
                try:
                    data = _host_request(home, "GET", "/api/world-instances", timeout=5.0)
                    print(json.dumps(data, indent=2, ensure_ascii=False))
                    return 0
                except ValueError:
                    pass
            items = (
                [json.loads(p.read_text(encoding="utf-8")) for p in sorted(worlds_dir.glob("world_*.json"))]
                if worlds_dir.is_dir()
                else []
            )
            print(json.dumps(items, indent=2, ensure_ascii=False))
            return 0
        if a.action == "create":
            if not a.world or not a.robot:
                raise ValueError("Specify --world and --robot")
            payload = {"scene": a.world, "robot_profile": a.robot}
            if a.max_robots is not None:
                payload["topology_policy"] = {"max_robots": a.max_robots, "allow_agent_changes": True}
            print(json.dumps(_host_request(home, "POST", "/api/world-instances", payload), indent=2, ensure_ascii=False))
            return 0
        if a.action in ("start", "stop", "delete"):
            if not a.wid:
                raise ValueError(f"Provide a world instance ID: nerv worlds {a.action} <wid>")
            wid = _id(a.wid)
            if a.action == "start":
                print(json.dumps(_host_request(home, "POST", f"/api/world-instances/{wid}/start", {}, timeout=60.0), indent=2, ensure_ascii=False))
                return 0
            if a.action == "delete":
                print(json.dumps(_host_request(home, "DELETE", f"/api/world-instances/{wid}"), indent=2, ensure_ascii=False))
                return 0
            if _running_host_url(home):
                print(json.dumps(_host_request(home, "POST", f"/api/world-instances/{wid}/stop", {}), indent=2, ensure_ascii=False))
                return 0
            target = worlds_dir / f"{wid}.json"
            if not target.is_file():
                raise ValueError(f"World instance not found: {wid}")
            record = json.loads(target.read_text(encoding="utf-8"))
            if record.get("status") in {"stopped", "configured", "interrupted", "failed"}:
                print(json.dumps({"ok": True, "world": record, "note": "World is already inactive"}, indent=2, ensure_ascii=False))
                return 0
            raise ValueError("NERV Host is not running; start the Host to manage active world instances.")
        return 2
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1


def cmd_pair(a) -> int:
    home = _cli_home(getattr(a, "home", None))
    if bool(a.project) == bool(a.world):
        print("Specify exactly one of --project <pid> or --world <wid>", file=sys.stderr)
        return 2
    payload = {
        "name": a.name,
        "mode": "attach" if a.project else "world",
    }
    if a.project:
        payload["project_id"] = a.project
    else:
        payload["world_instance_id"] = a.world
        payload["max_instances"] = a.max_instances
        payload["allow_control"] = a.allow_control
    try:
        result = _host_request(home, "POST", "/api/agent-connections/quick-pair", payload)
        if not a.show_token and isinstance(result, dict):
            result = {k: v for k, v in result.items() if k != "token"}
            result["token_redacted"] = True
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1


def cmd_ui(a) -> int:
    home = _cli_home(getattr(a, "home", None))
    if a.action == "focus":
        try:
            res = _host_request(home, "POST", "/api/ui/focus", {"route": a.route, "source": "cli"})
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 1
    return 2


def _check_onnx_policy(home: Path, policy_id: str, revision: str, explicit_python: str = "") -> dict:
    """Validate an imported ONNX motion policy in a capable runtime interpreter.

    In installed releases, the lean host environment intentionally omits heavy ML
    and simulation libraries; delegate verification to the installed component
    declaring ``policy:onnx-motion`` (matching the Web UI module-job flow).
    """
    import importlib.util
    from .. import motion_policies
    from .runtime_management import installed_products, resolve_capability

    payload = {"id": policy_id, "revision": revision}
    if explicit_python:
        return motion_policies.manage(home, "check", payload, python=explicit_python)
    capable = resolve_capability("policy:onnx-motion", available=installed_products(home))
    if capable and capable.get("python"):
        return motion_policies.manage(home, "check", payload, python=capable["python"])
    if importlib.util.find_spec("numpy") and importlib.util.find_spec("onnxruntime"):
        return motion_policies.check(home, policy_id, revision)
    raise ValueError(
        "ONNX motion policy verification requires an installed simulation runtime "
        "providing 'policy:onnx-motion'. Install it in Settings -> Modules or pass --python."
    )


def cmd_policy(a):
    import time
    home = _cli_home(getattr(a, "home", None))
    try:
        if a.action == "list":
            from .. import motion_policies
            listed = motion_policies.manage(home, "policies", {}).get("policies", [])
            print(json.dumps({"nerv_home": str(home), "policies": listed}, indent=2, ensure_ascii=False))
            return 0
        if a.action == "catalog":
            from .. import policy_catalog
            from .ai_guide import load_policy_manifest
            print(json.dumps({"policies": policy_catalog.entries(load_policy_manifest())}, indent=2, ensure_ascii=False))
            return 0
        if a.action == "install-official":
            from .. import motion_policies, policy_catalog, policy_sources
            from .ai_guide import load_policy_manifest
            target_id = a.target or a.id
            if not target_id:
                raise ValueError("Provide a policy ID: nerv policy install-official <policy-id>")
            manifest = load_policy_manifest()
            entry = policy_catalog.find(manifest, target_id)
            if not entry:
                raise ValueError(f"Unknown official policy: {target_id}")
            if entry.get("format") != "onnx-motion":
                raise ValueError(f"Policy '{target_id}' uses format '{entry.get('format')}', not onnx-motion")
            plan = policy_sources.resolve(entry["repository"], entry["commit"])
            policy_catalog.verify_plan(manifest, plan)
            downloaded = policy_sources.download(home, plan)
            imported = motion_policies.import_policy(home, entry["id"], downloaded["path"], entry.get("name", ""))
            checked = _check_onnx_policy(home, entry["id"], imported["revision"], getattr(a, "python", ""))
            selected = motion_policies.manage(home, "select", {"id": entry["id"], "revision": imported["revision"]})
            print(json.dumps({
                "ok": True,
                "policy_id": entry["id"],
                "download": downloaded,
                "import": imported,
                "check": checked,
                "selected": selected,
            }, indent=2, ensure_ascii=False))
            return 0
        if a.action == "import-onnx":
            from .. import motion_policies
            if not a.id or not a.path:
                raise ValueError("Provide --id <policy-id> and --path <policy-directory>")
            imported = motion_policies.import_policy(home, a.id, a.path, a.conditions)
            checked = _check_onnx_policy(home, a.id, imported["revision"], getattr(a, "python", ""))
            selected = (
                motion_policies.manage(home, "select", {"id": a.id, "revision": imported["revision"]})
                if not a.no_select
                else None
            )
            print(json.dumps({
                "ok": True,
                "import": imported,
                "check": checked,
                "selected": selected,
            }, indent=2, ensure_ascii=False))
            return 0

        if not a.python or not a.provider:
            raise ValueError(f"Action '{a.action}' requires --python and --provider")
        from .runtime_management import manage
        payload = {"id": a.id} if a.action in ("inspect", "check", "select") else {}
        if a.action == "import":
            payload = {"id": a.id, "path": a.path, "conditions": a.conditions,
                       "standard_declared": a.standard_declared}
        if a.action == "check":
            payload["device"] = a.device
        if a.action == "configure":
            payload = {key: getattr(a, key) for key in ("port", "id", "calibration_dir", "camera_config_file", "policy_device")}
        if a.action == 'import' and a.path.startswith(('hf://', 'https://huggingface.co/')):
            from . import module_jobs
            job = module_jobs.start_policy(a.path, a.revision)
            job_path = module_jobs._job_path(job['id'])
            deadline = time.monotonic() + 1800.0
            try:
                while time.monotonic() < deadline:
                    state = json.loads(job_path.read_text())
                    if state['state'] == 'complete':
                        payload['path'] = state['result']['path']
                        break
                    if state['state'] not in ('queued', 'running'):
                        raise ValueError(f"Model download {state['state']}; job {job['id']} can be resumed later")
                    time.sleep(1)
                else:
                    module_jobs.pause(job['id'])
                    raise ValueError(f"Model download timed out; job {job['id']} paused")
            except KeyboardInterrupt:
                module_jobs.pause(job['id'])
                return 130
        print(json.dumps(manage(a.python, a.provider, a.action, payload), indent=2))
        return 0
    except (ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 1


def cmd_assets(a):
    from ..asset_store import AssetStore
    library = AssetStore(paths.NERV_HOME)
    try:
        if a.action == 'list':
            result = library.list()
        elif a.action in ('remove', 'restore'):
            result = library.remove(a.id, restore=a.action == 'restore')
        elif a.action == 'catalog':
            from ..asset_catalog import entries
            from ..installation import read_manifest
            result = entries(read_manifest()[0])
        elif a.action in ('install', 'update'):
            import time
            from . import module_jobs
            if not a.revision:
                raise ValueError('Select an explicit catalog version with --revision')
            job = module_jobs.start_asset(a.id, a.revision)
            job_path = module_jobs._job_path(job['id'])
            deadline = time.monotonic() + 1800.0
            try:
                while time.monotonic() < deadline:
                    result = json.loads(job_path.read_text())
                    if result['state'] not in ('queued', 'running'):
                        break
                    time.sleep(1)
                else:
                    module_jobs.pause(job['id'])
                    raise ValueError(f"Asset download timed out; job {job['id']} paused")
            except KeyboardInterrupt:
                module_jobs.pause(job['id'])
                return 130
            if result['state'] != 'complete':
                raise ValueError(f"Asset download {result['state']}; continue job {job['id']} from Settings")
        elif a.action == 'import':
            result = library.import_asset(a.path)
        elif a.action == 'inspect':
            result = library.read(a.id)
        elif a.action == 'check':
            from ..asset_runtime import check
            from .registry import Registry
            result = check(paths.NERV_HOME, a.id, a.revision, Registry().bodies)
        elif a.action == 'save':
            result = library.save(a.id)
        elif a.action == 'clone':
            result = library.clone(a.id, a.name)
        elif a.action == 'export':
            result = library.export(a.id, a.path, a.revision)
        else:
            _, result = library.resolve(a.id, a.revision)
        print(json.dumps(result, indent=2))
        return 0
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1


def cmd_environments(a):
    import subprocess
    from filelock import Timeout
    from ..managed import environments
    try:
        if a.action == 'prune':
            from ..environment_cleanup import prune
            from ..managed import storage_root
            result = prune(storage_root(), a.confirmation)
            print(json.dumps(result, indent=2))
            return int(bool(result.get('failed')))
        records = environments()
        if a.id:
            records = [r for r in records if r.get('environment_id') == a.id]
            if not records:
                raise ValueError('Unknown managed environment')
        if a.action == 'doctor':
            from ..installation import _verify_record
            from ..managed import lease, storage_root
            for record in records:
                try:
                    with lease(storage_root(), [record['path']]):
                        _verify_record(record)
                    record.update(healthy=True, health='passed')
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    record.update(healthy=False, health='failed', reason=str(error))
        print(json.dumps(records, indent=2))
        return int(a.action == 'doctor' and any(not r['healthy'] for r in records))
    except Timeout:
        print('An installation, cleanup, or NERV host is running. Wait for it to finish before cleanup.', file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1


def cmd_install_system(args):
    from .. import installation, install_system
    from .module_jobs import system_description
    values = {key: getattr(args, key) for key in ('target', 'compute') if getattr(args, key) is not None}
    if values:
        from filelock import FileLock
        with FileLock(installation.home() / 'host-running.lock', timeout=0), FileLock(installation.home() / 'installation-process.lock', timeout=0):
            install_system.save_settings(installation.home(), values)
    print(json.dumps(system_description(True), indent=2))
    return 0


def cmd_install_runtime(args):
    from . import module_jobs
    from .. import installation, install_plan
    action = args.action
    if action == 'list':
        result = module_jobs.catalog()
    elif action == 'plan':
        manifest, _ = installation.read_manifest()
        result = install_plan.describe(installation.home(), manifest, args.provider)
    elif action == 'install':
        result = module_jobs.start(args.provider)
    else:
        result = getattr(module_jobs, action)(args.provider)
    print(json.dumps(result, indent=2))
    if action in ('install', 'resume'):
        import time
        deadline = time.monotonic() + 1800.0
        try:
            previous = None
            while time.monotonic() < deadline:
                job = next(j for j in module_jobs.catalog()['jobs'] if j['id'] == result['id'])
                status = (job['state'], job['phase'], job.get('downloaded'), job.get('download_total'))
                if status != previous:
                    print(json.dumps(dict(zip(('state', 'phase', 'downloaded', 'total'), status))), flush=True)
                    previous = status
                if job['state'] not in ('queued', 'running'):
                    return 0 if job['state'] == 'complete' else 1
                time.sleep(1)
            module_jobs.pause(result['id'])
            module_jobs.shutdown()
            print(f"Runtime installation timed out; job {result['id']} paused", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            module_jobs.pause(result['id'])
            module_jobs.shutdown()
            return 130
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv(paths.ENV_FILE)
    ap = argparse.ArgumentParser(prog="nerv", description="NERV — a nervous system for robots")
    ap.add_argument("--version", action="version", version=f"nerv {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("mcp", help="connect an external AI Agent to the running Host (Robot Brain or Workspace MCP)")
    p.add_argument("--workspace", action="store_true", help="run the Workspace MCP control plane (projects, worlds, pairing, UI focus)")
    p.add_argument("--channel", default=None, help=argparse.SUPPRESS)
    p.add_argument("--home", default=None, help="override NERV_HOME data directory")
    p.add_argument("--client", help="paired Agent connection ID from NERV Orchestrator")
    p.add_argument("--brain", help="operator-bound Brain instance ID")
    p.set_defaults(fn=cmd_mcp)
    p = sub.add_parser("status", help="inspect live NERV Host status, active projects, and UI focus")
    p.add_argument("--home", default=None, help="override NERV_HOME data directory")
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser('assets', help='manage local data-only asset revisions')
    p.add_argument('action', choices=['list', 'catalog', 'install', 'update', 'import', 'inspect', 'clone', 'save', 'export', 'verify', 'check', 'remove', 'restore'])
    p.add_argument('--id', default='')
    p.add_argument('--path', default='')
    p.add_argument('--name')
    p.add_argument('--revision')
    p.set_defaults(fn=cmd_assets)
    p = sub.add_parser('env', help='inspect managed environments and references')
    p.add_argument('action', choices=['list', 'inspect', 'doctor', 'prune'])
    p.add_argument('--id')
    p.add_argument('--confirmation', help='apply the exact reviewed prune plan fingerprint')
    p.set_defaults(fn=cmd_environments)

    from .. import installation
    p = sub.add_parser("update", help="check or install the next official release after exiting NERV")
    p.add_argument("--check", action="store_true")
    p.add_argument("--manifest", help="use an extracted release bundle manifest")
    p.set_defaults(fn=lambda a: print(json.dumps(installation.update(a.check, manifest=a.manifest), indent=2)) or 0)
    p = sub.add_parser("rollback", help="restore the previous working installation")
    p.set_defaults(fn=lambda a: print(json.dumps(installation.rollback(), indent=2)) or 0)
    p = sub.add_parser('system', help='inspect or select the installation platform')
    p.add_argument('--target', choices=['auto', *installation.install_system.TARGETS])
    p.add_argument('--compute', choices=['auto', 'cpu', 'cu130'])
    p.set_defaults(fn=cmd_install_system)
    p = sub.add_parser("runtime", help="install an official isolated module")
    p.add_argument("action", choices=["install", "list", "plan", "pause", "resume", "cancel"])
    p.add_argument("provider", nargs="?")
    p.set_defaults(fn=cmd_install_runtime)

    p = sub.add_parser("policy", help="manage motion policies, pinned pre-trained catalogs, or provider policy configurations")
    p.add_argument(
        "action",
        choices=[
            "list",
            "catalog",
            "install-official",
            "import-onnx",
            "describe",
            "configure",
            "import",
            "inspect",
            "check",
            "select",
        ],
    )
    p.add_argument("target", nargs="?", default="", help="policy ID for install-official")
    p.add_argument("--home", default=None, help="override NERV_HOME data directory")
    p.add_argument("--python", default="")
    p.add_argument("--provider", default="")
    for field in ("id", "path", "conditions", "port", "calibration-dir", "camera-config-file"):
        p.add_argument("--" + field, default="")
    p.add_argument("--device", default="cpu")
    p.add_argument("--policy-device", default="cpu")
    p.add_argument("--standard-declared", action="store_true")
    p.add_argument("--no-select", action="store_true", help="do not activate imported ONNX revision immediately")
    p.add_argument('--revision', default='main', help='Hugging Face revision resolved to an immutable commit')
    p.set_defaults(fn=cmd_policy)

    p = sub.add_parser("serve", help="the NERV/Operator API")
    p.add_argument("--host", default="")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--no-browser", action="store_true", help="serve without opening a browser")
    p.set_defaults(fn=cmd_serve)
    p = sub.add_parser("node", help="start a world node by hand: node world -- <args>")
    p.add_argument("node")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_node)
    p = sub.add_parser("registry", help="bodies, worlds, tools, compatibility")
    p.set_defaults(fn=cmd_registry)
    p = sub.add_parser("conformance", help="check a body or tool node against its interface")
    p.add_argument("url")
    p.add_argument("--kind", default="body", choices=["body", "tool", "world"])
    p.set_defaults(fn=cmd_conformance)
    p = sub.add_parser("doctor", help="what is configured and what is reachable")
    p.set_defaults(fn=cmd_doctor)
    p = sub.add_parser("session", help="session list")
    p.add_argument("action", choices=["list"])
    p.set_defaults(fn=cmd_session)
    p = sub.add_parser("projects", help="list, create, launch, stop, or delete operator projects")
    p.add_argument("action", choices=["list", "create", "launch", "stop", "delete"])
    p.add_argument("pid", nargs="?", default=None)
    p.add_argument("--name", default="")
    p.add_argument("--robot", default="")
    p.add_argument("--world", default="")
    p.add_argument("--mode", default="sim", choices=["sim", "real"])
    p.add_argument("--execution", default="external_vlm")
    p.add_argument("--world-instance-id", default="")
    p.add_argument("--home", default=None, help="override NERV_HOME data directory")
    p.set_defaults(fn=cmd_projects)
    p = sub.add_parser("worlds", help="manage simulation world instances and official World Packs v2")
    p.add_argument(
        "action",
        choices=["list", "create", "start", "stop", "delete", "packs", "catalog", "install-pack", "import-pack", "remove-pack"],
    )
    p.add_argument("wid", nargs="?", default=None)
    p.add_argument("--world", default="")
    p.add_argument("--robot", default="")
    p.add_argument("--max-robots", type=int, default=None)
    p.add_argument("--all", action="store_true", help="install all official World Packs in catalog")
    p.add_argument("--path", default="", help="local World Pack .zip path for import-pack")
    p.add_argument("--manifest", default=None, help="explicit manifest-v2.json path")
    p.add_argument("--bundle", default=None, help="local directory containing World Pack .zip archives")
    p.add_argument("--home", default=None, help="override NERV_HOME data directory")
    p.set_defaults(fn=cmd_worlds)
    p = sub.add_parser("pair", help="quick-pair an external Robot Brain MCP agent")
    p.add_argument("--name", required=True, help="agent display name")
    p.add_argument("--project", default="", help="project ID for Mode A single-robot attach")
    p.add_argument("--world", default="", help="world instance ID for Mode B shared swarm grant")
    p.add_argument("--max-instances", type=int, default=2)
    p.add_argument("--allow-control", action="store_true", default=True)
    p.add_argument("--show-token", action="store_true", help="include raw bearer token in stdout JSON")
    p.add_argument("--home", default=None, help="override NERV_HOME data directory")
    p.set_defaults(fn=cmd_pair)
    p = sub.add_parser("ui", help="guide the NERV browser showcase display")
    p.add_argument("action", choices=["focus"])
    p.add_argument("route", help="target UI route (e.g. robots, worlds/apt, for-ai)")
    p.add_argument("--home", default=None, help="override NERV_HOME data directory")
    p.set_defaults(fn=cmd_ui)
    arguments = sys.argv[1:] if argv is None else argv
    a = ap.parse_args(arguments or ["serve"])
    if a.cmd == "node" and a.rest[:1] == ["--"]:
        a.rest = a.rest[1:]
    from ..managed import lease, storage_root
    with lease(storage_root(paths.NERV_HOME), [sys.prefix]):
        return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
