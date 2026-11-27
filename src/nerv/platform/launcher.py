"""Start, attach to and stop nodes. One world node per (world, body); one body node per body;
one tool node per tool. Ports come from NERV_NODE_PORTS; stdout of each node goes to
logs/nodes/<name>.log; the interpreter comes from the registry entry (env-expanded).
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import time
import json
import uuid
import threading
from functools import wraps
from pathlib import Path
from dataclasses import dataclass, field
from contextlib import ExitStack

import httpx
from filelock import FileLock

from .. import config, paths
from .registry import BodySpec, Registry, ToolNodeSpec, WorldSpec
from .registry.schema import KIND_SIM

_PATH_ENV_KEYS = frozenset({"PATH", "LD_LIBRARY_PATH", "PYTHONPATH"})
_WHOLE_ENV_REF = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}$")


def _expand_env_map(declared: dict[str, str] | None) -> dict[str, str]:
    """Expand declared child environment variables without shell execution."""
    out: dict[str, str] = {}
    for key, raw in (declared or {}).items():
        text = str(raw)
        match = _WHOLE_ENV_REF.match(text)
        if match:
            var, default = match.group(1), match.group(2)
            value = os.environ.get(var)
            if value:
                out[key] = value
            elif default is not None:
                out[key] = config.env_expand(default)
            continue
        out[key] = config.env_expand(text)
    return out


def _looks_like_python(executable: str) -> bool:
    return Path(executable).name.lower().startswith("python")


def _effective_cors_origins() -> list[str]:
    serve_origins = [
        f"http://127.0.0.1:{config.SERVE_PORT}",
        f"http://localhost:{config.SERVE_PORT}",
    ]
    return list(dict.fromkeys([*config.CORS_ORIGINS, *serve_origins]))


def _serialized_launch(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        # Hold through health/preparation: probing a free port alone does not
        # reserve it while another Host is starting its own child process.
        with self._launch_lock, self._allocation_lock:
            return method(self, *args, **kwargs)
    return wrapped


@dataclass
class NodeHandle:
    kind: str                  # world | body | tool
    name: str                  # registry name (world: "<world>/<body>")
    url: str                   # http://host:port
    bus_url: str = ""          # published world bus, or the bus a body was launched against
    python: str = ""
    proc: subprocess.Popen | None = None
    log_path: str = ""
    attached: bool = False
    meta: dict = field(default_factory=dict)
    resources: ExitStack | None = field(default=None, repr=False)
    launch_token: str = field(default="", repr=False)

    def alive(self) -> bool:
        if self.attached:
            return True
        running = self.proc is not None and self.proc.poll() is None
        if not running and self.resources is not None:
            self.resources.close()
            self.resources = None
        return running


class Launcher:
    def __init__(self, registry: Registry) -> None:
        self.registry = registry
        self.nodes: dict[str, NodeHandle] = {}
        self.log_dir = os.path.join(paths.LOGS_DIR, "nodes")
        os.makedirs(self.log_dir, exist_ok=True)
        coordination = Path(paths.node_coordination_dir())
        coordination.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._launch_lock = threading.RLock()
        self._allocation_lock = FileLock(str(coordination / "node-allocation.lock"))

    # -- ports ----------------------------------------------------------------------------
    def _free_port(self) -> int:
        lo, hi = config.port_pool()
        used = set()
        for h in self.nodes.values():
            for u in (h.url, h.bus_url):
                if u and ":" in u:
                    try:
                        used.add(int(u.rsplit(":", 1)[1].rstrip("/")))
                    except ValueError:
                        pass
        # Pass 1 prefers completely idle ports (no TIME-WAIT). On POSIX, if rapid
        # world rebuilds exhaust the 20-port pool with TIME-WAIT sockets, Pass 2
        # probes with SO_REUSEADDR (which still rejects active LISTEN sockets on POSIX
        # and matches how uvicorn and libzmq bind).
        passes = (False, True) if os.name == "posix" else (False,)
        for reuse in passes:
            for p in range(lo, hi + 1):
                if p in used:
                    continue
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    if reuse:
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:
                        s.bind((config.NODE_BIND_HOST, p))
                    except OSError:
                        continue
                return p
        raise RuntimeError(f"no free port in NERV_NODE_PORTS={config.NODE_PORTS}")

    # -- spawning ---------------------------------------------------------------------------
    def _python(self, requested: str) -> str:
        py = (requested or "").strip() or sys.executable
        if not os.path.isfile(py):
            raise FileNotFoundError(f"interpreter not found: {py!r} (check the adapter interpreter "
                                    f"or the registry entry's python:)")
        return py

    def _resolve_command(self, command: list[str], fallback_python: str,
                         placeholders: dict[str, str],
                         extra_env: dict[str, str] | None = None) -> tuple[str, list[str], str]:
        if not command:
            raise ValueError("command must be non-empty")
        formatted = [arg.format(**placeholders) for arg in command]
        raw_exe = formatted[0].strip()
        if not raw_exe:
            py = self._python(fallback_python)
            return py, formatted[1:], py
        if os.path.isfile(raw_exe):
            check_py = raw_exe if _looks_like_python(raw_exe) else self._python(fallback_python)
            return raw_exe, formatted[1:], check_py
        py = self._python(fallback_python)
        sibling = Path(py).parent / raw_exe
        if sibling.is_file():
            check_py = str(sibling) if _looks_like_python(str(sibling)) else py
            return str(sibling), formatted[1:], check_py
        path_parts = [p for p in ((extra_env or {}).get("PATH", ""), os.environ.get("PATH", "")) if p]
        search_path = os.pathsep.join(path_parts) or None
        found = shutil.which(raw_exe, path=search_path)
        if found:
            check_py = found if _looks_like_python(found) else py
            return found, formatted[1:], check_py
        raise FileNotFoundError(f"command executable not found: {raw_exe!r}")

    def _spawn(self, key: str, kind: str, python: str, args: list[str], url: str,
               extra_env: dict | None = None, bus_url: str = "", resource_paths=(),
               *, interpreter_check: str | None = None) -> NodeHandle:
        from .runtime_management import check_interpreter
        from ..managed import lease, storage_root
        lease_py = interpreter_check or python
        resources = ExitStack()
        reservation = resources.enter_context(lease(storage_root(paths.NERV_HOME),
            [Path(lease_py).absolute().parent.parent, *resource_paths], child=True))
        try:
            check_interpreter(lease_py)
        except BaseException:
            reservation.failed_to_start()
            resources.close()
            raise
        import hashlib
        log_name = re.sub(r'[^A-Za-z0-9_.-]', "_", key)
        if len(log_name) > 160:
            log_name = log_name[:120] + '-' + hashlib.sha256(key.encode()).hexdigest()[:32]
        log_path = os.path.join(self.log_dir, log_name + ".log")
        safe = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "NERV_HOME", "NERV_REGISTRY_PATHS", "LD_LIBRARY_PATH",
                "CUDA_VISIBLE_DEVICES", "MUJOCO_GL", "DISPLAY", "XAUTHORITY", "PYTHONDONTWRITEBYTECODE",
                "LIBGL_ALWAYS_SOFTWARE", "__EGL_VENDOR_LIBRARY_FILENAMES", "MUJOCO_EGL_DEVICE_ID", "EGL_PLATFORM")
        env = {k: v for k, v in os.environ.items() if k in safe or k.startswith("LC_")}
        for k, raw_val in (extra_env or {}).items():
            val = str(raw_val)
            if k in _PATH_ENV_KEYS:
                parts: list[str] = []
                if k == "PYTHONPATH" and os.path.abspath(lease_py) == os.path.abspath(sys.executable):
                    for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep):
                        if entry.strip():
                            parts.append(str(Path(entry).resolve()))
                if env.get(k):
                    parts.extend(entry for entry in env[k].split(os.pathsep) if entry.strip())
                parts.extend(entry for entry in val.split(os.pathsep) if entry.strip())
                if parts:
                    env[k] = os.pathsep.join(dict.fromkeys(parts))
            else:
                env[k] = val
        launch_token = uuid.uuid4().hex
        env["NERV_LAUNCH_TOKEN"] = launch_token
        env.setdefault("PYTHONUNBUFFERED", "1")
        env["PYTHONUTF8"] = "1"
        env["NERV_HOME"] = paths.NERV_HOME
        env["NERV_STORAGE_HOME"] = str(storage_root(paths.NERV_HOME))
        # nodes must accept requests from the page nerv serve itself hosts, not only the dev origin
        env["NERV_CORS_ORIGINS"] = ",".join(_effective_cors_origins())
        try:
            with open(log_path, "ab") as logf:
                proc = subprocess.Popen([python, *args], stdout=logf, stderr=subprocess.STDOUT, env=env,
                                        cwd=paths.DATA_ROOT)
        except BaseException:
            reservation.failed_to_start()
            resources.close()
            raise
        reservation.started(proc.pid)
        h = NodeHandle(kind=kind, name=key, url=url, bus_url=bus_url, python=python, proc=proc,
                       log_path=log_path, resources=resources, launch_token=launch_token)
        self.nodes[key] = h
        try:
            self._wait_health(h)
        except BaseException:
            self.stop(key)
            raise
        return h

    def _wait_health(self, h: NodeHandle) -> dict:
        deadline = time.monotonic() + config.NODE_HEALTH_WAIT_S
        last = ""
        while time.monotonic() < deadline:
            if h.proc is not None and h.proc.poll() is not None:
                tail = self._tail(h.log_path)
                raise RuntimeError(f"{h.kind} node {h.name} exited with code {h.proc.returncode}.\n{tail}")
            try:
                r = httpx.get(h.url + "/health", timeout=config.NODE_PROBE_TIMEOUT)
                if r.status_code == 200:
                    metadata = r.json()
                    if h.launch_token and metadata.get("launch_token") != h.launch_token:
                        last = "health belongs to another launch"
                    elif metadata.get("ok") is False:
                        last = "node reports not ready"
                    elif h.proc is not None and h.proc.poll() is not None:
                        last = "owned process exited during health check"
                    else:
                        preserved = {
                            k: h.meta[k]
                            for k in (
                                "robot_profile",
                                "mode",
                                "scene",
                                "shared_owner",
                                "world_instance_id",
                                "single_node",
                                "single_node_alias",
                                "robot_instance_id",
                            )
                            if k in h.meta
                        }
                        h.meta = {**metadata, **preserved}
                        return h.meta
                else:
                    last = f"HTTP {r.status_code}"
            except Exception as e:
                last = type(e).__name__
            time.sleep(0.3)
        raise TimeoutError(f"{h.kind} node {h.name} did not answer /health within "
                           f"{config.NODE_HEALTH_WAIT_S:g}s ({last}).\n{self._tail(h.log_path)}")

    @staticmethod
    def _tail(path: str, n: int = 25) -> str:
        try:
            with open(path, "rb") as f:
                return "\n".join(f.read().decode("utf-8", "replace").splitlines()[-n:])
        except Exception:
            return ""

    # -- public -----------------------------------------------------------------------------
    def check_body_binding(self, body: BodySpec, world: WorldSpec,
                           world_handle: NodeHandle | None = None) -> None:
        """Refuse reuse across worlds before starting nodes or freezing sessions."""
        h = self.nodes.get(f"body:{body.name}")
        if h is None and body.url:
            h = NodeHandle(kind="body", name=f"body:{body.name}",
                           url=body.url.rstrip("/"), attached=True)
        if h is None or not h.alive():
            return
        if h.attached or not h.meta.get("world"):
            self._wait_health(h)
        bound_world = h.meta.get("world")
        if bound_world != world.name:
            raise ValueError(
                f"body `{body.name}` is connected to world `{bound_world or 'unknown'}`; "
                f"cannot reuse it for `{world.name}`. Stop that body node explicitly "
                "before starting a session in another world."
            )
        if world_handle and h.bus_url and h.bus_url != world_handle.bus_url:
            raise ValueError(f"body `{body.name}` is connected to an earlier world bus; "
                             "stop that body node explicitly before reconnecting")

    def _world_python_spec(self, world: WorldSpec, body: BodySpec | None) -> str:
        if world.python:
            return world.python
        sim_bus = body.buses.get(KIND_SIM) if body is not None else None
        if sim_bus and sim_bus.python:
            return sim_bus.python
        for candidate_name in (world.supports or {}):
            candidate = self.registry.bodies.get(candidate_name)
            candidate_sim = candidate.buses.get(KIND_SIM) if candidate is not None else None
            if candidate_sim and candidate_sim.python:
                return candidate_sim.python
        return ""

    @_serialized_launch
    def ensure_world(self, world: WorldSpec, body: BodySpec, configuration=None) -> NodeHandle | None:
        if world.kind != KIND_SIM:
            return None                     # reality needs no process
        key = f"world:{world.name}/{body.name}"
        h = self.nodes.get(key)
        if h and h.alive():
            return h
        if world.url:
            h = NodeHandle(kind="world", name=key, url=world.url.rstrip("/"), attached=True,
                           bus_url=config.env_expand(os.environ.get("NERV_WORLD_BUS_URL", "")))
            self.nodes[key] = h
            self._wait_health(h)
            h.bus_url = h.bus_url or str(h.meta.get("bus_url", ""))
            return h
        http_port, bus_port = self._free_port(), None
        # reserve http first so bus gets a different port
        placeholder = NodeHandle(kind="world", name=key, url=f"http://{config.NODE_BIND_HOST}:{http_port}")
        self.nodes[key] = placeholder
        try:
            bus_port = self._free_port()
        finally:
            del self.nodes[key]
        from ..world.configuration import resolve_configuration
        values = resolve_configuration(world.configuration, configuration or {})
        directory = Path(paths.CACHE_DIR) / "instances" / uuid.uuid4().hex
        directory.mkdir(parents=True)
        request = directory / "configuration.json"
        url = f"http://{config.NODE_BIND_HOST}:{http_port}"
        bus = f"tcp://{config.NODE_BIND_HOST}:{bus_port}"
        extra_env = _expand_env_map(world.env)
        world_py = self._world_python_spec(world, body)
        if world.command:
            arena = (str(Path(world.assets_root) / world.supports[body.name])
                     if world.assets_root and body.name in world.supports else "")
            raw_spawn = dict(world.spawn or {})
            by_body = raw_spawn.get("by_body")
            resolved_spawn = (
                dict(by_body[body.name])
                if isinstance(by_body, dict) and isinstance(by_body.get(body.name), dict)
                else raw_spawn
            )
            request.write_text(json.dumps({
                "values": values,
                "world": world.name,
                "body": body.name,
                "arena": arena,
                "physics": dict(world.physics),
                "spawn": resolved_spawn,
            }))
            placeholders = {
                "host": config.NODE_BIND_HOST,
                "port": str(http_port),
                "bus_port": str(bus_port),
                "configuration": str(request),
                "world": world.name,
                "body": body.name,
                "python": self._python(world_py),
            }
            exe, args, check_py = self._resolve_command(world.command, world_py, placeholders, extra_env)
            return self._spawn(key, "world", exe, args, url, extra_env=extra_env, bus_url=bus,
                               resource_paths=[world.assets_root] if world.asset else [],
                               interpreter_check=check_py)
        request.write_text(json.dumps({"values": values, "body": body.name}))
        py = self._python(world_py)
        return self._spawn(key, "world", py,
                           ["-m", "nerv.world", "--world", world.name, "--body", body.name,
                            "--http-port", str(http_port), "--bus-port", str(bus_port),
                            "--host", config.NODE_BIND_HOST, "--instance-config", str(request)],
                           url, extra_env=extra_env, bus_url=bus,
                           resource_paths=[world.assets_root] if world.asset else [])

    @_serialized_launch
    def ensure_shared_world(self, world, body, request):
        """One owned process; child endpoints have no process teardown authority."""
        key = 'shared_world:' + request['world_instance_id']
        if key in self.nodes and self.nodes[key].alive():
            return self.nodes[key]
        reserved = []
        try:
            http_port = self._free_port()
            self.nodes[key] = NodeHandle(kind='world', name=key, url=f'http://{config.NODE_BIND_HOST}:{http_port}')
            reserved.append(key)
            for record in request['roster']:
                port = self._free_port()
                record['bus_url'] = f'tcp://{config.NODE_BIND_HOST}:{port}'
                slot = key + ':' + record['robot_instance_id']
                self.nodes[slot] = NodeHandle(kind='world', name=slot, url='', bus_url=record['bus_url'])
                reserved.append(slot)
            directory = Path(paths.CACHE_DIR) / 'shared-worlds' / request['world_instance_id']
            directory.mkdir(parents=True, exist_ok=True)
            filename = directory / 'configuration.json'
            filename.write_text(json.dumps(request))
        finally:
            for slot in reserved:
                self.nodes.pop(slot, None)
        extra_env = _expand_env_map(getattr(world, 'env', None))
        world_py = self._world_python_spec(world, body)
        world_command = getattr(world, 'command', None) or []
        if world_command:
            placeholders = {
                'host': config.NODE_BIND_HOST,
                'port': str(http_port),
                'configuration': str(filename),
                'world': world.name,
                'body': body.name if body else '',
                'python': self._python(world_py),
            }
            exe, args, check_py = self._resolve_command(world_command, world_py, placeholders, extra_env)
        else:
            exe = self._python(world_py)
            check_py = exe
            args = ['-m', 'nerv.world.shared_node', '--configuration', str(filename),
                    '--host', config.NODE_BIND_HOST, '--port', str(http_port)]
        handle = self._spawn(key, 'world', exe, args,
            f'http://{config.NODE_BIND_HOST}:{http_port}',
            extra_env=extra_env,
            resource_paths=[world.assets_root] if world.asset else [],
            interpreter_check=check_py)
        handle.meta["scene"] = world.name
        for record in request['roster']:
            rid = record['robot_instance_id']
            alias = f"world:{request['world_instance_id']}/{rid}"
            self.nodes[alias] = NodeHandle(kind='world', name=alias,
                url=handle.url + '/robots/' + rid, bus_url=record['bus_url'], attached=True,
                meta={**handle.meta, 'shared_owner': key, 'scene': world.name})
        return handle

    @_serialized_launch
    def ensure_single_managed_world(self, world: WorldSpec, body: BodySpec, wid: str, rid: str,
                                    configuration=None) -> NodeHandle:
        """Spawn a single-node managed world process with an owning shared_world:<wid> handle
        and a non-owning world:<wid>/<rid> alias pointing to the same HTTP/bus endpoints."""
        if world.kind != KIND_SIM:
            raise ValueError("Only simulation worlds can launch a managed single-node process")
        owner_key = f"shared_world:{wid}"
        alias_key = f"world:{wid}/{rid}"
        existing = self.nodes.get(owner_key)
        if existing and existing.alive():
            self.nodes[alias_key] = NodeHandle(
                kind="world",
                name=alias_key,
                url=existing.url,
                bus_url=existing.bus_url,
                attached=True,
                meta={
                    **existing.meta,
                    "world": wid,
                    "scene": world.name,
                    "body": rid,
                    "robot_profile": body.name,
                    "shared_owner": owner_key,
                    "single_node_alias": True,
                },
            )
            return existing
        http_port = self._free_port()
        self.nodes[owner_key] = NodeHandle(
            kind="world", name=owner_key, url=f"http://{config.NODE_BIND_HOST}:{http_port}"
        )
        try:
            bus_port = self._free_port()
        finally:
            self.nodes.pop(owner_key, None)
        from ..world.configuration import resolve_configuration
        values = resolve_configuration(world.configuration, configuration or {})
        directory = Path(paths.CACHE_DIR) / "single-worlds" / wid
        directory.mkdir(parents=True, exist_ok=True)
        request = directory / "configuration.json"
        request.write_text(json.dumps({"values": values, "body": body.name}))
        url = f"http://{config.NODE_BIND_HOST}:{http_port}"
        bus = f"tcp://{config.NODE_BIND_HOST}:{bus_port}"
        extra_env = _expand_env_map(world.env)
        py = self._python(self._world_python_spec(world, body))
        handle = self._spawn(
            owner_key,
            "world",
            py,
            [
                "-m",
                "nerv.world",
                "--world",
                world.name,
                "--body",
                body.name,
                "--http-port",
                str(http_port),
                "--bus-port",
                str(bus_port),
                "--host",
                config.NODE_BIND_HOST,
                "--instance-config",
                str(request),
            ],
            url,
            extra_env=extra_env,
            bus_url=bus,
            resource_paths=[world.assets_root] if world.asset else [],
        )
        handle.meta.update({
            "world": world.name,
            "scene": world.name,
            "world_instance_id": wid,
            "body": body.name,
            "single_node": True,
            "robot_instance_id": rid,
        })
        self.nodes[alias_key] = NodeHandle(
            kind="world",
            name=alias_key,
            url=handle.url,
            bus_url=handle.bus_url,
            attached=True,
            meta={
                **handle.meta,
                "world": wid,
                "scene": world.name,
                "body": rid,
                "robot_profile": body.name,
                "shared_owner": owner_key,
                "single_node_alias": True,
            },
        )
        return handle

    @_serialized_launch
    def change_shared_world(self, world, *, add=None, remove=None):
        """Host-only topology request; reserve new bus ports through the existing allocator."""
        owner = self.nodes.get('shared_world:' + world['world_instance_id'])
        if owner is None or not owner.alive():
            raise ValueError('Shared World unavailable')
        payload = {'expected_revision': world.get('topology_revision', 1)}
        if add is not None:
            add = dict(add)
            add['bus_url'] = f'tcp://{config.NODE_BIND_HOST}:{self._free_port()}'
            payload['add'] = add
        elif remove is not None:
            payload['remove'] = remove
        else:
            raise ValueError('Select one topology change')
        response = httpx.post(owner.url + '/operator/topology', json=payload,
                              headers={'X-Nerv-World-Token': owner.launch_token},
                              timeout=config.NODE_HEALTH_WAIT_S)
        response.raise_for_status()
        result = response.json()
        if not result.get('ok'):
            raise ValueError(result.get('message', 'World topology transaction failed'))
        if add is not None:
            rid = add['robot_instance_id']
            alias = f"world:{world['world_instance_id']}/{rid}"
            self.nodes[alias] = NodeHandle(kind='world', name=alias,
                url=owner.url + '/robots/' + rid, bus_url=add['bus_url'], attached=True,
                meta={**owner.meta, 'shared_owner':owner.name})
        else:
            self.nodes.pop(f"world:{world['world_instance_id']}/{remove}", None)
        owner.meta['configuration'] = result['configuration']
        return result

    @_serialized_launch
    def ensure_body(self, body: BodySpec, world: WorldSpec, world_handle: NodeHandle | None) -> NodeHandle:
        self.check_body_binding(body, world, world_handle)
        return self.ensure_runtime(body, world.kind, world, world_handle)

    @_serialized_launch
    def ensure_runtime(self, body: BodySpec, mode: str, world=None, world_handle=None, *,
                       defer_prepare=False, scene_profile=None, robot_profile: str | None = None) -> NodeHandle:
        key = f"body:{body.name}"
        profile_name = robot_profile or body.name
        handle = self.nodes.get(key)
        if handle and handle.alive():
            try:
                if handle.attached:
                    self._wait_health(handle)
                self._runtime_protocol(handle)
            except BaseException:
                # An external endpoint is not ours to stop. Forget only this
                # rejected attachment so a retry cannot bypass its handshake.
                if handle.attached and self.nodes.get(key) is handle:
                    self.nodes.pop(key)
                raise
            if not handle.attached:
                handle.meta.setdefault("robot_profile", profile_name)
                handle.meta.setdefault("mode", mode)
                if scene_profile or world:
                    handle.meta.setdefault("scene", scene_profile or world.name)
            return handle
        ep = body.buses[mode]
        if body.policy_error:
            raise ValueError(body.policy_error)
        if not ep.enabled:
            raise ValueError("this environment binding is not configured for the current runtime")
        accepted = getattr(self, "supervised_acceptance", set())
        if (not ep.verified
                and (profile_name, mode) not in accepted
                and (body.name, mode) not in accepted
                and os.environ.get("NERV_ALLOW_UNVERIFIED", "") not in ("1", "true")):
            raise RuntimeError(f"{profile_name} {mode} runtime is unverified; enter supervised acceptance from device setup")
        endpoint = ep.url or body.url
        if endpoint:
            handle = NodeHandle(kind="body", name=key, url=endpoint.rstrip("/"), attached=True)
            self._wait_health(handle)
            self._runtime_protocol(handle)
            self.nodes[key] = handle
            return handle
        port = self._free_port()
        from nerv_runtime_sdk.contracts import RobotProfile, EnvironmentBinding
        world_name = world.name if world else ""
        bus_url = world_handle.bus_url if world_handle else ""
        binding = EnvironmentBinding(id=f"{body.name}:{mode}:{world_name}", profile_id=body.name,
                                     mode=mode, provider=ep.provider, world=world_name,
                                     configuration={**ep.settings, "bus_url": bus_url,
                                                    "scene_profile": scene_profile or world_name,
                                                    "robot_profile": profile_name,
                                                    "assets_root": getattr(world, "assets_root", "")})
        profile = RobotProfile(id=body.name, family=body.family, label=body.label,
                               configuration={**body.model_dump(), "skills": {name: skill.model_dump() for name, skill in body.skills.items() if mode in skill.modes}})
        directory = Path(paths.CACHE_DIR) / "runtime-config"
        directory.mkdir(parents=True, exist_ok=True)
        filename = directory / f"{body.name}.json"
        cors_origins = _effective_cors_origins()
        filename.write_text(json.dumps({"profile": profile.model_dump(), "binding": binding.model_dump(),
                                        "guidance": body.guidance,
                                        "stream_fps": world.physics.get("stream_fps", config.RUNTIME_STREAM_FPS) if world else config.RUNTIME_STREAM_FPS,
                                        "stop_join_timeout_s": config.NODE_TIMEOUT,
                                        "cors_origins": cors_origins,
                                        "cors_origin": cors_origins[0]}))
        declared_env = _expand_env_map(ep.env)
        for skill in body.skills.values():
            if skill.manifest:
                artifact = json.loads(Path(skill.manifest).read_text(encoding="utf-8"))
                ref = artifact.get("root_env")
                if ref and ref in os.environ:
                    declared_env[ref] = os.environ[ref]
        ep_python = ep.python
        if not ep_python and ep.provider and ep.provider != "builtin":
            for sibling in body.buses.values():
                if sibling.provider == ep.provider and sibling.python and Path(sibling.python).is_file():
                    ep_python = sibling.python
                    break
        if ep.command:
            placeholders = {
                "host": config.NODE_BIND_HOST,
                "port": str(port),
                "configuration": str(filename),
                "body": body.name,
                "world": world_name,
                "python": self._python(ep_python),
            }
            py, args, check_py = self._resolve_command(ep.command, ep_python, placeholders, declared_env)
        else:
            py = self._python(ep_python)
            check_py = py
            args = ["-m", "nerv_runtime_sdk.worker", "serve", "--provider", ep.provider,
                    "--configuration", str(filename), "--port", str(port), "--host", config.NODE_BIND_HOST]
        if ep.kind == "zmq" and not bus_url:
            raise RuntimeError("a simulation binding requires a world bus")
        handle = self._spawn(key, "body", py, args, f"http://{config.NODE_BIND_HOST}:{port}",
                             bus_url=bus_url, extra_env=declared_env,
                             resource_paths=[skill.policy for skill in body.skills.values() if skill.policy_record]
                             + ([world.assets_root] if world and world.assets_root else []),
                             interpreter_check=check_py)
        handle.meta["robot_profile"] = profile_name
        handle.meta["mode"] = mode
        if scene_profile or world:
            handle.meta.setdefault("scene", scene_profile or world.name)
        try:
            self._runtime_protocol(handle)
            if mode == KIND_SIM and not defer_prepare:
                self._prepare_runtime(handle)
        except BaseException as error:
            try:
                self.stop(key)
            except Exception as cleanup_error:
                error.add_note(f"Runtime shutdown is unconfirmed: {cleanup_error}")
            raise
        return handle

    def _prepare_runtime(self, handle):
        try:
            response = httpx.post(handle.url + "/prepare", timeout=config.NODE_HEALTH_WAIT_S)
            response.raise_for_status()
        except httpx.HTTPError as error:
            status = f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
            detail = self._tail(handle.log_path, n=1).strip()
            raise RuntimeError(f"Simulation runtime preparation failed ({status}). "
                               f"Inspect the node log before retrying. {detail}".rstrip()) from error
        try:
            result = response.json()
        except ValueError as error:
            raise RuntimeError("Simulation runtime preparation returned invalid JSON; inspect the node log") from error
        if not isinstance(result, dict) or result.get("ok") is not True:
            reason = result.get("message", "readiness was not confirmed") if isinstance(result, dict) else "invalid response"
            raise RuntimeError(f"Simulation runtime preparation failed: {reason}")

    @staticmethod
    def _runtime_protocol(handle):
        from nerv_runtime_sdk.contracts import CONTROL_TRANSPORT, PROTOCOL_MAJOR
        if handle.meta.get("protocol_major") != PROTOCOL_MAJOR:
            raise ValueError("incompatible or undeclared runtime protocol; refusing preparation")
        if handle.meta.get("control_transport") != CONTROL_TRANSPORT:
            raise ValueError("Runtime lacks MCP control request metadata; update its SDK or adapter before preparation")

    @_serialized_launch
    def ensure_tool(self, tool: ToolNodeSpec) -> NodeHandle:
        key = f"tool:{tool.name}"
        h = self.nodes.get(key)
        if h and h.alive():
            return h
        if tool.url:
            h = NodeHandle(kind="tool", name=key, url=tool.url.rstrip("/"), attached=True)
            self.nodes[key] = h
            self._wait_health(h)
            return h
        if not tool.module:
            raise ValueError(f"tool {tool.name!r} must declare url or module")
        port = self._free_port()
        py = self._python(tool.python)
        raw_env = dict(getattr(tool, "env", None) or {})
        tool_dir_raw = getattr(tool, "dir", "")
        if tool_dir_raw:
            tool_dir = str(Path(tool_dir_raw).resolve())
            raw_env = {k: str(v).replace("{tool_dir}", tool_dir) for k, v in raw_env.items()}
        return self._spawn(key, "tool", py, ["-m", tool.module,
                                             "--port", str(port), "--host", config.NODE_BIND_HOST],
                           f"http://{config.NODE_BIND_HOST}:{port}",
                           extra_env=_expand_env_map(raw_env))

    def stop(self, key: str) -> bool:
        h = self.nodes.get(key)
        if h is None:
            return False
        if h.proc is not None and h.proc.poll() is None:
            h.proc.terminate()
            try:
                h.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                h.proc.kill()
                h.proc.wait()
        # Keep both the handle and lease if termination failed. Cleanup must not
        # mistake a failed stop for permission to remove a live interpreter.
        if h.resources is not None:
            h.resources.close()
            h.resources = None
        self.nodes.pop(key, None)
        return True

    def stop_all(self) -> None:
        for key in list(self.nodes):
            self.stop(key)

    def list(self) -> list[dict]:
        out = []
        for h in self.nodes.values():
            out.append({"key": h.name, "kind": h.kind, "url": h.url, "bus_url": h.bus_url,
                        "alive": h.alive(), "attached": h.attached, "log": h.log_path,
                        "python": h.python, "meta": h.meta})
        return out
