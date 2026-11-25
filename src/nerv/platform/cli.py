"""The nerv command."""
from __future__ import annotations

import argparse
import json
import os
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
    from .registry import Registry
    print(f"nerv {__version__}")
    print(f"data root      {paths.DATA_ROOT}")
    print(f".env           {paths.ENV_FILE} {'(present)' if os.path.isfile(paths.ENV_FILE) else '(missing)'}")
    print(f"node ports     {config.NODE_PORTS}")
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
    from .mcp_host import main
    return main(a.channel, a.client, a.brain)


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


def _cli_home(channel: str | None = None):
    from pathlib import Path
    if not channel:
        return Path(paths.NERV_HOME)
    from ..managed import channel_home, storage_root
    return channel_home(channel, storage_root(paths.NERV_HOME))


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


def cmd_projects(a) -> int:
    import httpx
    from .projects import ProjectStore
    home = _cli_home(getattr(a, "channel", None))
    if a.action == "list":
        host_url = _running_host_url(home)
        if host_url:
            try:
                resp = httpx.get(host_url + "/api/projects", timeout=5.0, trust_env=False)
                if resp.status_code == 200:
                    print(json.dumps(resp.json(), indent=2, ensure_ascii=False))
                    return 0
            except httpx.HTTPError:
                pass
        items = ProjectStore(home / "projects").list()
        print(json.dumps(items, indent=2, ensure_ascii=False))
        return 0
    return 2


def cmd_worlds(a) -> int:
    import httpx
    from .projects import _id
    home = _cli_home(getattr(a, "channel", None))
    worlds_dir = home / "world-instances"
    if a.action == "list":
        host_url = _running_host_url(home)
        if host_url:
            try:
                resp = httpx.get(host_url + "/api/world-instances", timeout=5.0, trust_env=False)
                if resp.status_code == 200:
                    print(json.dumps(resp.json(), indent=2, ensure_ascii=False))
                    return 0
            except httpx.HTTPError:
                pass
        items = (
            [json.loads(p.read_text(encoding="utf-8")) for p in sorted(worlds_dir.glob("world_*.json"))]
            if worlds_dir.is_dir()
            else []
        )
        print(json.dumps(items, indent=2, ensure_ascii=False))
        return 0
    if a.action == "stop":
        if not a.wid:
            print("Provide a world instance ID: nerv worlds stop <wid>", file=sys.stderr)
            return 2
        try:
            wid = _id(a.wid)
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 2
        host_url = _running_host_url(home)
        if host_url:
            try:
                resp = httpx.post(f"{host_url}/api/world-instances/{wid}/stop", timeout=30.0, trust_env=False)
                if resp.status_code == 200:
                    print(json.dumps(resp.json(), indent=2, ensure_ascii=False))
                    return 0
                try:
                    detail = resp.json().get("detail", resp.text)
                except ValueError:
                    detail = resp.text
                print(str(detail), file=sys.stderr)
                return 1
            except httpx.HTTPError as error:
                print(f"Failed to contact running NERV Host: {error}", file=sys.stderr)
                return 1
        target = worlds_dir / f"{wid}.json"
        if not target.is_file():
            print(f"World instance not found: {wid}", file=sys.stderr)
            return 1
        record = json.loads(target.read_text(encoding="utf-8"))
        if record.get("status") in {"stopped", "configured", "interrupted", "failed"}:
            print(json.dumps({"ok": True, "world": record, "note": "World is already inactive"}, indent=2, ensure_ascii=False))
            return 0
        print("NERV Host is not running; start the Host to manage active world instances.", file=sys.stderr)
        return 1
    return 2


def cmd_policy(a):
    from .runtime_management import manage
    payload = {"id": a.id} if a.action in ("inspect", "check", "select") else {}
    if a.action == "import":
        payload = {"id": a.id, "path": a.path, "conditions": a.conditions,
                   "standard_declared": a.standard_declared}
    if a.action == "check":
        payload["device"] = a.device
    if a.action == "configure":
        payload = {key: getattr(a, key) for key in ("port", "id", "calibration_dir", "camera_config_file", "policy_device")}
    try:
        if a.action == 'import' and a.path.startswith(('hf://', 'https://huggingface.co/')):
            import time
            from . import module_jobs
            job = module_jobs.start_policy(a.path, a.revision)
            job_path = module_jobs._job_path(job['id'])
            try:
                while True:
                    state = json.loads(job_path.read_text())
                    if state['state'] == 'complete':
                        payload['path'] = state['result']['path']
                        break
                    if state['state'] not in ('queued', 'running'):
                        raise ValueError(f"Model download {state['state']}; job {job['id']} can be continued from Settings")
                    time.sleep(1)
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
            try:
                while True:
                    result = json.loads(job_path.read_text())
                    if result['state'] not in ('queued', 'running'):
                        break
                    time.sleep(1)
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


def cmd_preview(a):
    from pathlib import Path
    import subprocess
    from ..managed import channel_home, storage_root
    root = storage_root()
    home = channel_home('preview', root)
    if a.arguments and a.arguments[0] == 'builds':
        parser = argparse.ArgumentParser(prog='nerv preview builds')
        parser.add_argument('--confirmation', help='compact the exact reviewed build plan')
        args = parser.parse_args(a.arguments[1:])
        from ..build_retention import compact
        try:
            print(json.dumps(compact(root, args.confirmation), indent=2))
            return 0
        except (ValueError, OSError) as error:
            print(str(error), file=sys.stderr)
            return 1
    if a.arguments and a.arguments[0] == 'build':
        parser = argparse.ArgumentParser(prog='nerv preview build')
        parser.add_argument('--source', required=True)
        args = parser.parse_args(a.arguments[1:])
        from ..build_workspace import build
        try:
            result = build(args.source, root)
            print(json.dumps({key: result[key] for key in ('state', 'version', 'bundle', 'source_fingerprint')}, indent=2))
            return 0
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            print(str(error), file=sys.stderr)
            return 1
    rest = list(a.arguments)
    if not rest:
        rest = ['serve', '--port', '8100']
    if rest[0] == 'update' and '--manifest' not in rest:
        if '--bundle' not in rest:
            print('No public preview feed is configured. Use nerv preview update --bundle DIRECTORY.', file=sys.stderr)
            return 1
        index = rest.index('--bundle')
        if len(rest) <= index + 1:
            return 2
        rest = [*rest[:index], '--manifest', str(Path(rest[index + 1]).absolute() / 'release.json'), *rest[index + 2:]]
    if rest[0] not in ('serve', 'update', 'rollback'):
        print('Unknown preview operation.', file=sys.stderr)
        return 2
    if (home / 'update-pending.json').exists() and rest[0] != 'rollback':
        print('A preview update was interrupted. Run nerv preview rollback.', file=sys.stderr)
        return 1
    record = home / 'active.json'
    if record.is_file():
        python = Path(json.loads(record.read_text())['python']).absolute()
    elif rest[0] in ('update', 'rollback'):
        # The installed host can initialize an empty preview data directory.
        python = Path(sys.executable).absolute()
    else:
        print('Install a preview bundle with nerv preview update --bundle DIRECTORY.', file=sys.stderr)
        return 1
    if not python.is_file() or not python.parent.parent.resolve().is_relative_to(root):
        print('Preview operations require an installed, managed NERV interpreter.', file=sys.stderr)
        return 1
    home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV')}
    env.update(NERV_HOME=str(home), NERV_STORAGE_HOME=str(root), NERV_CHANNEL='preview')
    from ..managed import run
    return run(root, [python.parent.parent], [str(python), '-I', '-m', 'nerv.platform.cli', *rest],
               env=env, cwd=home).returncode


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
        try:
            previous = None
            while True:
                job = next(j for j in module_jobs.catalog()['jobs'] if j['id'] == result['id'])
                status = (job['state'], job['phase'], job.get('downloaded'), job.get('download_total'))
                if status != previous:
                    print(json.dumps(dict(zip(('state', 'phase', 'downloaded', 'total'), status))), flush=True)
                    previous = status
                if job['state'] not in ('queued', 'running'):
                    return 0 if job['state'] == 'complete' else 1
                time.sleep(1)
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
    p = sub.add_parser("mcp", help="connect a paired external Agent to the running Host")
    p.add_argument("--channel", choices=["stable", "preview"], default="stable")
    p.add_argument("--client", help="paired Agent connection ID from NERV Settings")
    p.add_argument("--brain", help="operator-bound Brain instance ID")
    p.set_defaults(fn=cmd_mcp)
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
    p = sub.add_parser('preview', help='use the isolated preview channel')
    p.add_argument('arguments', nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_preview)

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

    p = sub.add_parser("policy", help="manage a provider's local device and policy configuration")
    p.add_argument("action", choices=["describe", "configure", "import", "inspect", "check", "select"])
    p.add_argument("--python", required=True)
    p.add_argument("--provider", required=True)
    for field in ("id", "path", "conditions", "port", "calibration-dir", "camera-config-file"):
        p.add_argument("--" + field, default="")
    p.add_argument("--device", default="cpu")
    p.add_argument("--policy-device", default="cpu")
    p.add_argument("--standard-declared", action="store_true")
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
    p = sub.add_parser("projects", help="list operator projects")
    p.add_argument("action", choices=["list"])
    p.add_argument("--channel", choices=["stable", "preview"], default=None)
    p.set_defaults(fn=cmd_projects)
    p = sub.add_parser("worlds", help="list or stop simulation world instances")
    p.add_argument("action", choices=["list", "stop"])
    p.add_argument("wid", nargs="?", default=None)
    p.add_argument("--channel", choices=["stable", "preview"], default=None)
    p.set_defaults(fn=cmd_worlds)
    arguments = sys.argv[1:] if argv is None else argv
    a = ap.parse_args(arguments or ["serve"])
    if a.cmd == "node" and a.rest[:1] == ["--"]:
        a.rest = a.rest[1:]
    from ..managed import lease, storage_root
    with lease(storage_root(paths.NERV_HOME), [sys.prefix]):
        return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
