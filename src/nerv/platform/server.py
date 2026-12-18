"""NERV/Operator over HTTP + SSE. The web app is a client of this and nothing else."""
from __future__ import annotations

import base64
from contextlib import asynccontextmanager
import inspect
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

import httpx
from nerv_runtime_sdk.node import detect_image_format

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, Response, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.routing import Match, Mount

from .. import __version__, config, paths
from . import trust
from . import explore
from .hub import Nerv, resolve_world_spec
from .session import log as slog
from .storage_api import router as storage_router
from .project_api import router as project_router
from .dual_plane import register_routes as register_dual_plane_routes, shutdown_all as shutdown_dual_plane

def list_brains():
    return []


nerv = Nerv()

_shutdown_requested = threading.Event()


def _shutdown() -> None:
    shutdown_dual_plane()
    from .setup_preview import preview
    preview.close()
    from .setup_checks import checks
    checks.close()
    nerv.shutdown()
    from . import mcp_bridge
    mcp_bridge.shutdown()


@asynccontextmanager
async def _lifespan(fastapi_app: FastAPI):
    dev_receipt = None
    if (os.environ.get("NERV_DEV_MODE") == "1"
            and config.SERVE_PORT > 0
            and not getattr(fastapi_app.state, "agent_host_instance", None)):
        from .mcp_host import publish_host
        Path(paths.NERV_HOME).mkdir(parents=True, exist_ok=True)
        dev_receipt = publish_host(paths.NERV_HOME, config.SERVE_HOST, config.SERVE_PORT)
        if dev_receipt:
            fastapi_app.state.agent_host_instance = dev_receipt["instance_id"]
    for handler in list(fastapi_app.router.on_startup):
        outcome = handler()
        if inspect.isawaitable(outcome):
            await outcome
    try:
        yield
    finally:
        for handler in list(fastapi_app.router.on_shutdown):
            outcome = handler()
            if inspect.isawaitable(outcome):
                await outcome
        _shutdown()
        if dev_receipt:
            receipt_path = Path(paths.NERV_HOME) / "agent-host.json"
            if receipt_path.exists():
                try:
                    current = json.loads(receipt_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    current = {}
                if current.get("instance_id") == dev_receipt["instance_id"]:
                    from ..install_system import atomic_json
                    atomic_json(receipt_path, {**current, "stopped": True})


app = FastAPI(title="NERV", version=__version__, lifespan=_lifespan)
app.include_router(storage_router)
app.include_router(project_router(lambda: nerv))
register_dual_plane_routes(app, lambda: nerv, _shutdown_requested)
app.add_middleware(CORSMiddleware, allow_origins=config.CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def operator_origin(request: Request, call_next):
    if _shutdown_requested.is_set():
        return JSONResponse(status_code=503, content={"detail": "NERV is shutting down"})
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        from urllib.parse import urlsplit
        origin = request.headers.get("origin")
        if origin and (urlsplit(origin).hostname not in ("localhost", "127.0.0.1", "::1") or
                       (urlsplit(origin).netloc != request.headers.get("host") and origin not in config.CORS_ORIGINS)):
            return JSONResponse(status_code=403, content={"detail": "Operator action requires the local NERV interface"})
    return await call_next(request)


@app.exception_handler(RequestValidationError)
async def private_validation_error(_request, error):
    # Never reflect a rejected credential or request body into a 422 response.
    return JSONResponse(status_code=422, content={"detail": [
        {key: value for key, value in item.items() if key in ("loc", "msg", "type")}
        for item in error.errors()]})


def request_shutdown():
    """End observers and invalidate model decisions before HTTP request draining."""
    _shutdown_requested.set()
    shutdown_dual_plane()
    from .project_api import shutdown as shutdown_agents
    shutdown_agents(nerv)
    from .setup_checks import checks
    checks.cancel()
    nerv.request_shutdown()
    from .module_jobs import shutdown as stop_installers
    stop_installers()


class TaskOperationIn(BaseModel):
    operation: str
    arguments: dict = {}


class ArmIn(BaseModel):
    armed: bool


class TeleopIn(BaseModel):
    name: str
    arguments: dict = {}


class ConfigIn(BaseModel):
    key: str
    value: str


class StopSimulationIn(BaseModel):
    expected_world: str
    expected_epoch: str
    session_id: Optional[str] = None


def _default_brain() -> str:
    return "operator"


@app.get("/api/runtime/installations")
def runtime_installations():
    from .runtime_management import installations
    return installations()


@app.get('/api/system')
def system_profile():
    from .module_jobs import system_description
    return system_description()


@app.post('/api/system/detect')
def detect_system():
    from .module_jobs import system_description
    return system_description(True)


@app.put('/api/system/settings')
def save_system_settings(payload: dict):
    from .module_jobs import catalog, system_description, system_facts
    from .. import installation, install_system
    if nerv._bound_runtime or any(j['state'] in ('queued', 'running') for j in catalog()['jobs']):
        raise HTTPException(409, 'Close the robot instance and pause installation before changing system settings')
    try:
        install_system.save_settings(installation.home(), payload, system_facts())
        return system_description()
    except ValueError as error:
        raise HTTPException(400, str(error)) from None


@app.post('/api/system/settings/reset')
def reset_system_settings():
    from ..install_system import DEFAULTS
    return save_system_settings(DEFAULTS)


def _live_world_urls() -> list[str]:
    urls: list[str] = []
    for handle in nerv.launcher.list():
        if handle.get("kind") == "world" and handle.get("url"):
            urls.append(str(handle["url"]).rstrip("/"))
    return urls


@app.get('/api/rendering/settings')
def get_rendering_settings(refresh: bool = False):
    from .. import rendering_prefs
    return rendering_prefs.describe(
        paths.NERV_HOME,
        refresh=refresh,
        running_worlds=len(_live_world_urls()),
    )


@app.put('/api/rendering/settings')
@app.post('/api/rendering/settings')
def update_rendering_settings(payload: dict):
    import httpx
    from .. import rendering_prefs

    previous = rendering_prefs.load_settings(paths.NERV_HOME)
    try:
        saved = rendering_prefs.save_settings(paths.NERV_HOME, payload or {})
    except ValueError as error:
        raise HTTPException(400, str(error)) from None

    live_urls = _live_world_urls()
    applied_live = 0
    if "quality" in (payload or {}):
        for wurl in live_urls:
            try:
                resp = httpx.post(
                    f"{wurl}/operator/view",
                    json={"quality": saved["quality"]},
                    timeout=1.5,
                )
                if resp.status_code == 200:
                    applied_live += 1
            except Exception:
                pass

    desc = rendering_prefs.describe(paths.NERV_HOME, running_worlds=len(live_urls))
    desc["restart_required"] = bool(live_urls) and (saved["mode"] != previous["mode"])
    desc["applied_live"] = applied_live
    return desc


@app.get('/api/modules/{module}/plan')
def module_plan(module: str):
    from .. import installation, install_plan
    from .module_jobs import system_facts
    manifest, _ = installation.read_manifest()
    if module not in manifest['products']:
        raise HTTPException(404, 'Unknown module')
    return install_plan.describe(installation.home(), manifest, module, system_facts())


@app.post('/api/modules/{job_id}/pause')
def module_pause(job_id: str):
    from .module_jobs import pause
    try:
        return pause(job_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None


@app.post('/api/modules/{job_id}/resume')
def module_resume(job_id: str):
    from .module_jobs import resume
    if nerv._bound_runtime:
        raise HTTPException(409, 'Close the robot instance before continuing installation')
    try:
        return resume(job_id)
    except (ValueError, OSError, TimeoutError) as error:
        raise HTTPException(409, str(error)) from None


@app.get("/api/modules")
def modules_catalog():
    from .module_jobs import catalog
    from .registry import Registry
    if not nerv._bound_runtime:
        nerv.registry = Registry()
        nerv.launcher.registry = nerv.registry
    try:
        return catalog()
    except (ValueError, OSError):
        raise HTTPException(503, "Component catalogue unavailable. Restore the release bundle "
                            "for this NERV installation, then retry.") from None


_reloaded_module_jobs: set[str] = set()


@app.get("/api/modules/jobs/{job_id}")
def module_job_status(job_id: str):
    from .module_jobs import job_status
    try:
        job = job_status(job_id)
    except ValueError as error:
        raise HTTPException(404, str(error)) from None
    if job.get("state") == "complete" and job_id not in _reloaded_module_jobs:
        with nerv._node_lock:
            if job_id not in _reloaded_module_jobs and not nerv._bound_runtime:
                from .registry import Registry
                nerv.registry = Registry()
                nerv.launcher.registry = nerv.registry
                _reloaded_module_jobs.add(job_id)
    return job


@app.get("/api/modules/jobs/{job_id}/log")
def module_log(job_id: str):
    from .module_jobs import log_tail
    try:
        return log_tail(job_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None
    except FileNotFoundError:
        raise HTTPException(404, "Installation log not found") from None


@app.get("/api/releases/check")
def check_release():
    from ..installation import update
    try:
        return update(check=True)
    except Exception as error:
        raise HTTPException(503, str(error))


@app.post("/api/modules/{module}/install")
def module_install(module: str):
    if nerv._bound_runtime:
        raise HTTPException(409, "Close the robot instance before installing components")
    from .module_jobs import start
    try:
        return start(module)
    except (ValueError, OSError) as error:
        raise HTTPException(409, str(error))


@app.post("/api/modules/{job_id}/cancel")
def module_cancel(job_id: str):
    from .module_jobs import cancel
    try:
        return cancel(job_id)
    except ValueError as error:
        raise HTTPException(400, str(error))


class RuntimeManagementIn(BaseModel):
    python: str
    provider: str
    operation: str
    payload: dict = {}


@app.post("/api/runtime/manage")
def manage_runtime(body: RuntimeManagementIn, request: Request):
    from urllib.parse import urlsplit
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host") and origin not in config.CORS_ORIGINS:
        raise HTTPException(403, "runtime management requires an allowed local origin")
    from .runtime_management import manage
    from .registry import Registry
    with nerv._node_lock:
        from .setup_checks import checks
        if checks.active():
            raise HTTPException(409, "Wait for or cancel the device check")
        if body.operation in ("configure", "configure_standard", "import") and nerv._bound_runtime:
            raise HTTPException(409, "Close the current robot instance before changing its configuration")
        try:
            result = manage(body.python, body.provider, body.operation, body.payload)
            if body.operation in ("configure", "import"):
                nerv.registry = Registry()
                nerv.launcher.registry = nerv.registry
            return result
        except (ValueError, OSError) as error:
            raise HTTPException(400, str(error))


def _host_provider_installation(product: str, bound_python: str | None = None) -> dict | None:
    """Resolve a host-installed or registry-declared runtime provider without requiring a runtimes/*.json entry."""
    matching_real = None
    matching_sibling = None
    for body in nerv.registry.bodies.values():
        real_bus = body.buses.get("real")
        if real_bus and real_bus.provider == product and matching_real is None:
            matching_real = real_bus
        for mode_name, bus in body.buses.items():
            if mode_name != "real" and bus.provider == product and bus.python and Path(bus.python).is_file():
                matching_sibling = bus
                break
    matching_bus = matching_real or matching_sibling
    host_registered = False
    try:
        from nerv_runtime_sdk.worker import providers
        host_registered = product in providers()
    except Exception:
        host_registered = False
    if not host_registered and matching_bus is None:
        return None
    py = ""
    if bound_python and Path(bound_python).is_file():
        py = bound_python
    elif matching_real and matching_real.python and Path(matching_real.python).is_file():
        py = matching_real.python
    elif matching_sibling and matching_sibling.python and Path(matching_sibling.python).is_file():
        py = matching_sibling.python
    elif host_registered and Path(sys.executable).is_file():
        py = sys.executable
    if not py:
        return None
    env_source = matching_real if (matching_real and matching_real.env) else matching_sibling
    return {
        "product": product,
        "provider": product,
        "python": py,
        "host_installed": True,
        "env": dict(env_source.env) if env_source and env_source.env else {},
    }


def _setup_installation(product, bound_python=None):
    from .runtime_management import installed_products, resolve_provider
    from .module_jobs import _needs_repair
    available = installed_products()
    value = resolve_provider(product, bound_python=bound_python, available=available)
    if _needs_repair(value["product"] if value else product, available):
        raise HTTPException(409, "Repair the selected runtime before setup")
    if not value:
        value = _host_provider_installation(product, bound_python)
    if not value:
        raise HTTPException(409, "Install the device runtime first")
    return value


@app.post("/api/operator/transcription")
async def operator_transcription(request: Request):
    """Only transcribe the bounded, operator-recorded clip. No execution authority."""
    from .speech import transcribe_request
    return await transcribe_request(request)


@app.post("/api/operator/directories")
def operator_directories(payload: dict):
    from .local_files import directories
    try:
        return directories(payload.get("path"), int(payload.get("offset", 0)))
    except (OSError, ValueError) as error:
        raise HTTPException(400, str(error))


@app.get("/api/setup-health/{product}")
def setup_health(product: str, refresh: bool = False):
    from .computer_check import report
    return report(product, refresh)


@app.post("/api/setup-checks/{provider}/start")
def setup_check_start(provider: str, payload: dict):
    from .setup_checks import checks
    from .setup_preview import preview
    with nerv._node_lock:
        if nerv._bound_runtime or preview.process is not None:
            raise HTTPException(409, "Close the robot instance and camera preview before checking")
        try:
            return checks.start(_setup_installation(provider), payload)
        except (ValueError, OSError) as error:
            raise HTTPException(409, str(error))


@app.post("/api/setup-checks/jobs/{identifier}/{operation}")
def setup_check_job(identifier: str, operation: str):
    from .setup_checks import checks
    try:
        if operation == "cancel":
            return checks.cancel(identifier)
        if operation == "status":
            return checks.get(identifier, renew=True)
        raise HTTPException(404, "Unknown check operation")
    except (ValueError, OSError) as error:
        raise HTTPException(404, str(error))


@app.post("/api/setup/{provider}/{operation}")
def adapter_setup(provider: str, operation: str, payload: dict):
    bound = None
    if operation in ("acceptance", "discover") and payload.get("robot"):
        robot = nerv.registry.bodies.get(payload["robot"])
        bound = robot.buses.get("real") if robot else None
        if not bound:
            raise HTTPException(409, "Select a robot with a registered real runtime")
    installation = _setup_installation(provider, (bound.python or None) if bound else None)
    if operation == "acceptance":
        if payload.get("accepted") is not True:
            raise HTTPException(400, "Explicit supervised acceptance is required")
        body = nerv.registry.bodies.get(payload.get("robot"))
        if not body or "real" not in body.buses or body.buses["real"].provider != installation["provider"]:
            raise HTTPException(400, "Select a device registered by this provider")
        declared_py = body.buses["real"].python
        allowed_pythons = (
            {declared_py}
            if declared_py
            else {
                sys.executable,
                *(
                    bus.python
                    for bus in body.buses.values()
                    if bus.provider == installation["provider"] and bus.python
                ),
            }
        )
        if installation["python"] not in allowed_pythons:
            raise HTTPException(400, "Select a device registered by this provider")
        accepted = set(getattr(nerv.launcher, "supervised_acceptance", set()))
        accepted.add((body.name, "real"))
        nerv.launcher.supervised_acceptance = accepted
        return {"ok": True, "verified": False}
    from .runtime_management import manage
    core_ops = (
        "environment", "prerequisite_status", "scheme_options", "discover",
        "calibrations", "validate_calibration", "configure_standard",
        "policies", "import", "inspect", "check", "probe_topics", "configure_device",
    )
    extra_env = installation.get("env") or None

    def _call_manage(op_name: str, op_payload: dict):
        if extra_env:
            return manage(installation["python"], installation["provider"], op_name, op_payload, extra_env=extra_env)
        return manage(installation["python"], installation["provider"], op_name, op_payload)

    if operation not in core_ops:
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", operation):
            raise HTTPException(404, "Unknown setup operation")
        try:
            descriptor = _call_manage("describe", {})
            declared_ops = descriptor.get("operations") if isinstance(descriptor, dict) else None
        except Exception:
            declared_ops = None
        if not isinstance(declared_ops, list) or operation not in declared_ops:
            raise HTTPException(404, "Unknown setup operation")
    is_mutating = operation in ("configure_standard", "import") or operation.startswith("configure_")
    with nerv._node_lock:
        from .setup_checks import checks
        if checks.active() and operation != "prerequisite_status":
            raise HTTPException(409, "Wait for or cancel the device check")
        if is_mutating and nerv._bound_runtime:
            raise HTTPException(409, "Close the robot instance before changing its configuration")
        try:
            result = _call_manage(operation, payload)
            if is_mutating:
                from .registry import Registry
                nerv.registry = Registry()
                nerv.launcher.registry = nerv.registry
            return result
        except Exception as error:
            raise HTTPException(400, str(error))


def _motion_policy_python(target_robot: str, family: str | None = None) -> str:
    """Resolve the simulation/ONNX interpreter for checking or installing motion policies."""
    from .runtime_management import resolve_capability
    matching_bodies = [
        body for body in nerv.registry.bodies.values()
        if body.policy_robot == target_robot
        and (family is None or body.family == family)
        and "sim" in body.buses
        and body.buses["sim"].enabled
    ]
    if not matching_bodies:
        raise ValueError("Install a compatible simulation component before checking this policy")
    explicit_py = {body.buses["sim"].python for body in matching_bodies if body.buses["sim"].python}
    if len(explicit_py) == 1:
        return explicit_py.pop()
    if len(explicit_py) > 1:
        raise ValueError("Install a compatible simulation component before checking this policy")
    cap = resolve_capability("policy:onnx-motion")
    if cap is not None:
        return cap["python"]
    import importlib.util
    if importlib.util.find_spec("onnxruntime") is not None:
        return sys.executable
    raise ValueError("Install a compatible simulation component before checking this policy")


@app.post("/api/motion-policies/install-official")
def motion_policy_install_official(payload: dict):
    from .. import installation, policy_catalog
    from .module_jobs import start_official_motion_policy
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid motion policy request")
    allowed = {"id", "conditions"}
    if set(payload) - allowed or not isinstance(payload.get("id"), str) or not payload["id"].strip():
        raise HTTPException(400, "Provide an official policy id")
    if "conditions" in payload and not isinstance(payload["conditions"], str):
        raise HTTPException(400, "Invalid motion policy request")
    with nerv._node_lock:
        if nerv._bound_runtime:
            raise HTTPException(409, "Close the robot instance before changing its policies")
        try:
            manifest, _ = installation.read_manifest()
            catalog_entries = policy_catalog.entries(manifest)
            entry = next(
                (item for item in catalog_entries if item.get("id") == payload["id"] and item.get("format") == "onnx-motion"),
                None,
            )
            if entry is None:
                raise HTTPException(404, f"Official motion policy not found: {payload['id']}")
            check_python = _motion_policy_python(entry.get("robot", ""))
            return start_official_motion_policy(
                entry,
                check_python=check_python,
                conditions=payload.get("conditions", ""),
                manifest=manifest,
            )
        except HTTPException:
            raise
        except (OSError, ValueError, KeyError) as error:
            raise HTTPException(409, str(error)) from error


@app.post('/api/motion-policies/{operation}')
def motion_policy_operation(operation: str, payload: dict):
    from ..motion_policies import manage, inspect
    from .. import paths
    if operation not in ('policies', 'import', 'inspect', 'check', 'select'):
        raise HTTPException(404, 'Unknown motion policy operation')
    allowed = {'id', 'path', 'conditions', 'revision'}
    if set(payload) - allowed or any(not isinstance(value, str) for value in payload.values()):
        raise HTTPException(400, 'Invalid motion policy request')
    with nerv._node_lock:
        if operation in ('import', 'check', 'select') and nerv._bound_runtime:
            raise HTTPException(409, 'Close the robot instance before changing its policies')
        try:
            python = ''
            if operation == 'check':
                record = inspect(paths.NERV_HOME, payload['id'], payload.get('revision'))
                python = _motion_policy_python(record['robot'], record['family'])
            result = manage(paths.NERV_HOME, operation, payload, python)
            if operation in ('import', 'check', 'select'):
                from .registry import Registry
                nerv.registry = Registry()
                nerv.launcher.registry = nerv.registry
            return result
        except (OSError, ValueError, KeyError) as error:
            raise HTTPException(400, str(error)) from error


@app.post("/api/setup-camera/{provider}/{operation}")
def setup_camera(provider: str, operation: str, payload: dict):
    from .setup_preview import preview
    with nerv._node_lock:
        if operation == "close":
            return preview.close()
        from .setup_checks import checks
        if nerv._bound_runtime or checks.active():
            raise HTTPException(409, "Close the robot instance or device check before opening setup preview")
        if operation not in ("open", "frames"):
            raise HTTPException(404, "Unknown preview operation")
        try:
            from .runtime_management import manage
            installation = _setup_installation(provider)
            descriptor = manage(installation["python"], installation["provider"], "describe", {})
            module = descriptor.get("camera_preview_module")
            if not module:
                raise ValueError("This adapter does not provide camera setup")
            return preview.request(installation["python"], operation, payload.get("cameras"), module=module)
        except Exception as error:
            raise HTTPException(400, str(error))


@app.post("/api/sessions/{sid}/runtime/{operation:path}")
def runtime_operation(sid: str, operation: str, payload: dict):
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")
    session = nerv.store.get(sid)
    if nerv._control_error(session) or not session.body:
        raise HTTPException(409, "this session does not control the robot")
    task = nerv.tasks.active_task_header(sid) or {}
    active = task.get("status") in ("starting", "running", "updating", "stopping")
    if operation == "operator/supervise":
        try:
            nerv.tasks.allow_operator_supervision(sid)
        except ValueError as error:
            raise HTTPException(403, str(error)) from error
    elif active or sid in nerv._runs:
        raise HTTPException(409, "Stop the task before preparing or loading")
    if operation not in ("prepare", "policies/load", "policies/check", "device/close", "device/torque-off", "operator/supervise"):
        raise HTTPException(404, "unknown runtime operation")
    client = nerv.body_client(session.body)
    if client is None:
        raise HTTPException(503, "body node offline")
    if operation in ("device/close", "device/torque-off"):
        nerv.arm(sid, False)
    if operation == "prepare":
        from .setup_checks import checks
        if checks.active():
            raise HTTPException(409, "Wait for or cancel the device check")
        from .setup_preview import preview
        preview.close()
    result = client.post("/" + operation, payload)
    client.refresh()
    if operation in ("device/close", "device/torque-off") and result.get("ok") and session.mode == "real":
        nerv.launcher.stop(f"body:{session.body}")
        nerv._bodies.pop(session.body, None)
        nerv._bound_runtime = None
        nerv.store.set_status(sid, "reconnect_required")
    return result


@app.get("/api/sessions/{sid}/runtime")
def runtime_status(sid: str):
    session = nerv.store.get(sid)
    client = nerv.body_client(session.body) if session.body else None
    status = client.status() if client else None
    if not status:
        raise HTTPException(503, "body node offline")
    return status


# ---- registry ------------------------------------------------------------------------------
def _official_policy_ids() -> list[str]:
    from .. import installation, policy_catalog
    candidates: list[dict] = []
    try:
        manifest, _ = installation.read_manifest()
        candidates.append(manifest)
    except (OSError, ValueError):
        pass
    catalog_file = Path(paths.REGISTRY_ROOT) / "release" / "policy-catalog.json"
    if catalog_file.is_file():
        try:
            candidates.append({"policy_catalog": json.loads(catalog_file.read_text(encoding="utf-8"))})
        except (OSError, ValueError):
            pass
    ids: list[str] = []
    for doc in candidates:
        try:
            for item in policy_catalog.entries(doc):
                pid = item.get("id")
                if pid and pid not in ids:
                    ids.append(pid)
        except ValueError:
            continue
    return ids


@app.get("/api/registry")
def registry() -> dict:
    if not nerv._bound_runtime:
        from .registry import Registry
        nerv.registry = Registry()
        nerv.launcher.registry = nerv.registry
    out = nerv.registry.summary()
    out["brains"] = list_brains()
    out["default_brain"] = _default_brain()
    out["official_policies"] = _official_policy_ids()
    return out


@app.get("/api/worlds/{world}/explore")
def world_explore(world: str) -> dict:
    try:
        _directory, manifest = explore.read_manifest(nerv.registry.world(world))
        return manifest
    except KeyError:
        raise HTTPException(404, "Unknown world")
    except FileNotFoundError as error:
        raise HTTPException(404, str(error))
    except ValueError as error:
        raise HTTPException(409, str(error))


@app.get("/api/worlds/{world}/explore/assets/{filename:path}")
def world_explore_asset(world: str, filename: str):
    try:
        path = explore.asset_path(nerv.registry.world(world), filename)
        return FileResponse(path, headers={"Cache-Control": "no-cache"})
    except (KeyError, FileNotFoundError) as error:
        raise HTTPException(404, str(error))
    except ValueError as error:
        raise HTTPException(409, str(error))


@app.get("/api/worlds/{world}/media/{filename:path}")
def world_media_asset(world: str, filename: str):
    from ..world_packs import resolve_media_file
    try:
        spec = nerv.registry.world(world)
        path, media_type = resolve_media_file(spec, filename)
        return FileResponse(path, media_type=media_type, headers={"Cache-Control": "public, max-age=3600"})
    except (KeyError, FileNotFoundError) as error:
        raise HTTPException(404, str(error))
    except ValueError as error:
        raise HTTPException(400, str(error))


# ---- nodes (control plane) ----------------------------------------------------------------
@app.get("/api/nodes")
def nodes() -> list:
    out = []
    for h in nerv.launcher.list():
        c = nerv.node_client(h["key"])
        item = dict(h)
        world = resolve_world_spec(nerv, h["meta"].get("world", ""))
        item["local_simulation"] = bool(h["kind"] == "body" and not h["attached"] and world and world.kind == "sim")
        if c is not None:
            item["online"] = c.online()
            try:
                d = c.trust_decision()
                item["trust"] = {"state": d.state, "reason": d.reason, "changes": d.changes}
                caps = c.capabilities()
                item["robot_actions"] = [t.name for t in caps.robot_actions]
                item["agent_tools"] = [t.name for t in caps.agent_tools]
                item["family"] = caps.family
                item["sensors"] = caps.sensors
            except Exception as e:
                item["trust"] = {"state": "offline", "reason": str(e)}
        else:
            wc_key = h["key"].split(":", 1)[1]
            if h["kind"] == "world" and "/" in wc_key:
                w, b = wc_key.split("/", 1)
                wc = nerv.world_client(w, b)
                item["online"] = wc.online() if wc else False
                item["sensors"] = wc.sensors() if wc else []
        out.append(item)
    return out


@app.get("/api/nodes/{key:path}/manifest")
def node_manifest(key: str) -> dict:
    c = nerv.node_client(key)
    if c is None:
        raise HTTPException(404, "no such node")
    raw = c.raw_capabilities()
    d = c.trust_decision()
    return {"key": key, "domain": "robot_actions" if key.startswith("body:") else "agent_tools", "url": c.base, "manifest": trust.manifest(c.base, raw.operations, raw.guidance),
            "trust": {"state": d.state, "reason": d.reason, "changes": d.changes},
            "hash": trust.manifest_hash(trust.manifest(c.base, raw.operations, raw.guidance)),
            "family": raw.family, "sensors": raw.sensors}


class AccessApprovalIn(BaseModel):
    expected_hash: str


@app.post("/api/nodes/{key:path}/approve")
def node_approve(key: str, payload: AccessApprovalIn) -> dict:
    c = nerv.node_client(key)
    if c is None:
        raise HTTPException(404, "no such node")
    try:
        h = c.approve(expected_hash=payload.expected_hash)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    return {"ok": True, "hash": h}


@app.post("/api/nodes/{key:path}/refresh")
def node_refresh(key: str) -> dict:
    c = nerv.node_client(key)
    if c is None:
        raise HTTPException(404, "no such node")
    c.refresh()
    return {"ok": True}


@app.post("/api/nodes/{key:path}/stop-simulation")
def stop_simulation(key: str, inp: StopSimulationIn) -> dict:
    try:
        from .project_api import services
        return services(nerv)[0].stop_simulation(key, inp.expected_world, inp.expected_epoch, inp.session_id)
    except (ValueError, KeyError) as e:
        raise HTTPException(400, e.args[0] if e.args else str(e))


@app.post("/api/nodes/{key:path}/config")
def node_config(key: str, inp: ConfigIn) -> dict:
    c = nerv.node_client(key)
    if c is None:
        raise HTTPException(404, "no such node")
    if key.startswith("body:"):
        body = key.partition(":")[2]
        # Match the body protocol's accepted enable values, including whitespace.
        enabling = inp.key == "armed" and inp.value.strip().lower() in ("1", "true", "yes", "on", "armed")
        with nerv.body_control_lock(body):
            # Recheck after waiting: scene entry may have acquired control meanwhile.
            if enabling and nerv.scene_tests.blocks(body):
                raise HTTPException(409, "End scene testing before arming the body")
            r = c.set_config(inp.key, inp.value)
            c.refresh()
            return r
    r = c.set_config(inp.key, inp.value)
    c.refresh()
    return r


@app.get("/api/nodes/{key:path}/status")
def node_status(key: str) -> dict:
    c = nerv.node_client(key)
    if c is not None:
        return c.status() or {}
    kind, _, rest = key.partition(":")
    if kind == "world" and "/" in rest:
        w, b = rest.split("/", 1)
        wc = nerv.world_client(w, b)
        return (wc.status() if wc else None) or {}
    raise HTTPException(404, "no such node")


# ---- sessions -------------------------------------------------------------------------------
@app.get("/api/sessions")
def list_sessions() -> list:
    return nerv.store.list()


@app.get("/api/sessions/{sid}")
def get_session(sid: str) -> dict:
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")
    s = nerv.store.get(sid)
    return {**s.summary(), "messages": s.messages}


@app.delete("/api/sessions/{sid}")
def delete_session(sid: str) -> dict:
    from .project_api import services
    if (nerv.store.exists(sid) and nerv.store.get(sid).project_id) or services(nerv)[0].store.references_session(sid):
        raise HTTPException(409, "This execution history belongs to a Project and cannot be deleted separately")
    nerv.stop(sid) if nerv.store.exists(sid) else None
    if sid in nerv._runs:
        raise HTTPException(409, "Wait for the interrupted model request to exit before deleting its session")
    return {"ok": nerv.store.delete(sid)}


@app.post("/api/sessions/{sid}/interrupt")
def interrupt_session(sid: str) -> dict:
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")
    nerv.stop_reply(sid)
    return {"ok": True}


@app.get("/api/sessions/{sid}/world-control")
def world_control_descriptor(sid: str):
    try:
        return nerv.world_controls.capabilities(sid)
    except httpx.HTTPError as error:
        raise HTTPException(503, "World node unavailable. End this instance and create a new one.") from error
    except (ValueError, KeyError) as error:
        raise HTTPException(409, str(error)) from error


@app.post("/api/sessions/{sid}/world-control")
def world_control_invoke(sid: str, payload: dict):
    try:
        if "instance_id" not in payload or "revision" not in payload:
            raise ValueError("Instance and revision are required")
        return nerv.world_controls.invoke(sid, payload["command"], payload.get("arguments", {}),
            instance_id=payload["instance_id"], revision=payload["revision"])
    except Exception as error:
        raise HTTPException(409, str(error)) from error


@app.get("/api/control-schemes")
def control_schemes(sid: str | None = None):
    from .control_schemes import resolve
    session = nerv.store.get(sid) if sid else None
    items = []
    for scheme in nerv.schemes.list():
        item = {**scheme.model_dump(), "structure": scheme.structure(), "ready": False}
        try:
            if session:
                resolve(nerv, session, scheme)
                item["ready"] = True
        except (ValueError, OSError) as error:
            item["reason"] = str(error)
        items.append(item)
    actions = []
    if session and session.body and nerv.body_client(session.body):
        actions = [{"name": a.name, "description": a.description, "kind": a.kind}
                   for a in nerv.body_client(session.body).capabilities().operations if a.kind in ("skill", "primitive")]
    selected = None
    if session and session.control_scheme:
        pinned = nerv.schemes.get(session.control_scheme, session.control_scheme_revision)
        selected = {**pinned.model_dump(), "ready": False}
        try:
            resolve(nerv, session, pinned)
            selected["ready"] = True
        except (ValueError, OSError) as error:
            selected["reason"] = str(error)
    return {"schemes": items, "actions": actions, "selected": selected}


@app.post("/api/control-schemes")
def save_control_scheme(payload: dict):
    try:
        return nerv.schemes.save(payload).model_dump()
    except (ValueError, OSError) as error:
        raise HTTPException(409, str(error))


@app.post("/api/sessions/{sid}/control-scheme")
def select_control_scheme(sid: str, payload: dict):
    try:
        if nerv.store.get(sid).project_id:
            from .project_api import services
            return services(nerv)[0].select_scheme(sid, payload["id"], payload.get("revision"))
        return nerv.tasks.select_scheme(sid, payload["id"], payload.get("revision"))
    except (KeyError, ValueError, OSError) as error:
        raise HTTPException(409, str(error))


@app.get("/api/sessions/{sid}/robot-tasks")
def robot_tasks(sid: str, after: int = Query(0, ge=0)):
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")
    return nerv.tasks.snapshot(sid, after)


@app.post("/api/sessions/{sid}/robot-tasks")
def robot_task_operation(sid: str, inp: TaskOperationIn):
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")
    try:
        from jsonschema import validate
        schema = next((schema for name, _, schema in nerv.tasks.capabilities() if name == inp.operation), None)
        if schema is None:
            raise ValueError("Unknown task operation")
        validate(inp.arguments, schema)
        return nerv.tasks.invoke(sid, inp.operation, inp.arguments)
    except Exception as error:
        raise HTTPException(409, str(error))


@app.get("/api/sessions/{sid}/robot-events")
def robot_events(sid: str, request: Request, after: int = Query(0, ge=0)):
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")

    async def events():
        import asyncio
        try:
            cursor = max(after, int(request.headers.get("last-event-id", "0")))
        except ValueError:
            cursor = after
        while not _shutdown_requested.is_set() and nerv.store.exists(sid) and not await request.is_disconnected():
            snapshot = await asyncio.to_thread(nerv.tasks.snapshot, sid, cursor)
            cursor = snapshot["cursor"]
            yield "id: " + str(cursor) + "\ndata: " + json.dumps(snapshot) + "\n\n"
            await asyncio.sleep(config.ROBOT_EVENTS_POLL_S)
    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


@app.post("/api/sessions/{sid}/estop")
def estop_session(sid: str) -> dict:
    """Emergency stop that keeps the pose: the body latches its joints and stops thinking. Not a power cut."""
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")
    return nerv.estop(sid)


@app.post("/api/sessions/{sid}/release")
def release_session(sid: str) -> dict:
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")
    return nerv.release(sid)


@app.post("/api/sessions/{sid}/reset")
def reset_session_world(sid: str) -> dict:
    """Reset the whole simulated scene, including furniture; preserve the time preset."""
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")
    return nerv.reset_world(sid)


@app.get("/api/sessions/{sid}/scene/frame")
def scene_test_frame(sid: str, owner: str, token: str, epoch: str):
    try:
        client, credentials = nerv.scene_tests.credentials(sid, dict(owner=owner, token=token, epoch=epoch))
        content, stamp = client.scene_frame(credentials)
        return Response(content, media_type="image/jpeg", headers={"Cache-Control": "no-store", "X-Sim-Time": stamp})
    except FileNotFoundError:
        raise HTTPException(404, "No such session")
    except (ValueError, KeyError) as error:
        raise HTTPException(409, str(error))
    except httpx.HTTPError:
        raise HTTPException(503, "The scene camera is unavailable")


@app.get("/api/sessions/{sid}/scene/{resource}")
def scene_test_read(sid: str, resource: str):
    if resource not in ("state", "catalogue"):
        raise HTTPException(404, "Unknown scene resource")
    try:
        return nerv.scene_tests.read(sid, resource)
    except FileNotFoundError:
        raise HTTPException(404, "No such session")
    except (ValueError, KeyError) as error:
        raise HTTPException(409, str(error))
    except httpx.HTTPError:
        raise HTTPException(503, "The world is unavailable")


@app.post("/api/sessions/{sid}/scene/{operation}")
def scene_test_operation(sid: str, operation: str, payload: dict):
    try:
        if operation == "acquire":
            return nerv.scene_tests.acquire(sid, str(payload.get("owner", "")))
        if operation not in ("heartbeat", "release", "command"):
            raise HTTPException(404, "Unknown scene operation")
        return nerv.scene_tests.action(sid, operation, payload)
    except FileNotFoundError:
        raise HTTPException(404, "No such session")
    except (ValueError, KeyError) as error:
        raise HTTPException(409, str(error))
    except httpx.HTTPError:
        raise HTTPException(503, "The world is unavailable")


@app.post("/api/sessions/{sid}/arm")
def arm(sid: str, inp: ArmIn) -> dict:
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")
    return nerv.arm(sid, inp.armed)


@app.get("/api/sessions/{sid}/capabilities")
def session_capabilities(sid: str) -> dict:
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")
    entries = nerv.tool_sheet(sid)
    return {domain: [entry for entry in entries if entry["domain"] == domain]
            for domain in ("agent_tools", "robot_actions")}


@app.get("/api/sessions/{sid}/tools")
def session_tools(sid: str) -> list:
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")
    return nerv.tool_sheet(sid)


@app.post("/api/sessions/{sid}/teleop")
def teleop(sid: str, inp: TeleopIn) -> StreamingResponse:
    """Operator remote control: call one body verb or tool function directly (gated, logged, SSE)."""
    if not nerv.store.exists(sid):
        raise HTTPException(404, "no such session")

    def gen():
        for ev in slog.bound_stream(sid, nerv.teleop_stream(sid, inp.name, inp.arguments)):
            yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


_PERCEIVE_CACHE_TTL_S = 1.5
_perceive_cache_lock = threading.Lock()
_perceive_cache: dict[str, tuple[float, Any]] = {}
_perceive_session_locks: dict[str, threading.Lock] = {}


def _perceive_session_lock(sid: str) -> threading.Lock:
    with _perceive_cache_lock:
        lock = _perceive_session_locks.get(sid)
        if lock is None:
            lock = threading.Lock()
            _perceive_session_locks[sid] = lock
        return lock


@app.get("/api/perceive")
def perceive(
    session: str = Query(...),
    images: bool = Query(True),
    fresh: bool = Query(False),
) -> dict:
    if not nerv.store.exists(session):
        raise HTTPException(404, "no such session")
    lock = _perceive_session_lock(session)
    with lock:
        now = time.monotonic()
        cached = None if fresh else _perceive_cache.get(session)
        if cached is not None and (now - cached[0]) <= _PERCEIVE_CACHE_TTL_S:
            obs = cached[1]
        else:
            obs = nerv.perceive(session)
            if obs is not None:
                _perceive_cache[session] = (time.monotonic(), obs)
            else:
                _perceive_cache.pop(session, None)
    if obs is None:
        return {"images": [], "state": {}}
    img_out = []
    if images:
        for i in obs.images:
            detected = detect_image_format(i)
            if detected is None:
                continue
            payload, _ext, mime = detected
            img_out.append({
                "name": i["name"],
                "b64": base64.b64encode(payload).decode(),
                "mime": mime,
                "mimeType": mime,
            })
    return {"state": obs.state, "images": img_out}


@app.get("/api/imgfile")
def imgfile(ref: str = Query(...)) -> FileResponse:
    root = os.path.abspath(nerv.store.root)
    p = os.path.abspath(os.path.join(root, ref))
    if not p.startswith(root + os.sep) or not os.path.isfile(p):
        raise HTTPException(404, "no such image")
    with open(p, "rb") as fh:
        head = fh.read(12)
    if head.startswith(b"\xff\xd8\xff"):
        media_type = "image/jpeg"
    elif head.startswith(b"\x89PNG\r\n\x1a\n"):
        media_type = "image/png"
    elif head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        media_type = "image/webp"
    else:
        ext = os.path.splitext(p)[1].lower()
        if ext in (".jpg", ".jpeg"):
            media_type = "image/jpeg"
        elif ext == ".webp":
            media_type = "image/webp"
        else:
            media_type = "image/png"
    return FileResponse(p, media_type=media_type)


# ---- status / config / signals ------------------------------------------------------------
@app.get("/api/status")
def status() -> dict:
    from .mcp_host import current_mode
    return {
        "version": __version__,
        "mode": current_mode(),
        "nodes": len(nerv.launcher.nodes),
        "data_root": paths.DATA_ROOT,
    }




@app.put("/api/config")
def update_config(payload: dict):
    from .user_settings import save
    try:
        save(payload)
        return api_config()
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error))


@app.post("/api/config/reset")
def reset_config():
    from .user_settings import save
    save({}, reset=True)
    return api_config()


@app.get("/api/robot")
def robot_display():
    from .robot_profile import read
    return read()


@app.put("/api/robot")
def robot_display_save(payload: dict):
    from .robot_profile import save_name
    try:
        return save_name(payload.get("name"))
    except ValueError as error:
        raise HTTPException(400, str(error))


@app.get("/api/robot/image")
def robot_image():
    from .robot_profile import root
    from fastapi.responses import FileResponse
    path = root() / "portrait.webp"
    if not path.exists():
        raise HTTPException(404, "No custom robot image")
    return FileResponse(path, media_type="image/webp")


@app.put("/api/robot/image")
async def robot_image_save(request: Request):
    from .robot_profile import MAX_IMAGE_BYTES, save_image
    content = bytearray()
    async for chunk in request.stream():
        content.extend(chunk)
        if len(content) > MAX_IMAGE_BYTES:
            raise HTTPException(413, "Image must be at most 5 MB")
    try:
        return save_image(bytes(content))
    except Exception:
        raise HTTPException(400, "Choose a valid JPEG, PNG or WebP image up to 20 megapixels")


@app.delete("/api/robot/image")
def robot_image_reset():
    from .robot_profile import reset_image
    return reset_image()


@app.get("/api/robots/{body}/device")
def robot_device_get(body: str):
    if body not in nerv.registry.bodies:
        raise HTTPException(404, "Unknown robot profile")
    from .robot_profile import read_device
    try:
        return read_device(body)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None


@app.patch("/api/robots/{body}/device")
def robot_device_patch(body: str, request: Request, payload: dict):
    if request.headers.get("authorization"):
        raise HTTPException(403, "Use the NERV operator interface")
    if body not in nerv.registry.bodies:
        raise HTTPException(404, "Unknown robot profile")
    with nerv._node_lock:
        if nerv._bound_runtime:
            raise HTTPException(409, "Close the robot instance before changing its device configuration")
        from .robot_profile import update_device
        try:
            return update_device(body, payload)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None


@app.get("/api/config")
def api_config() -> dict:
    from .user_settings import describe
    return {"params": describe(), "trust_all": trust.trust_all_enabled()}


@app.get("/api/nerv")
def nerv_dashboard() -> dict:
    return {"nodes": nodes(), "sessions": nerv.store.list(), "brains": list_brains(),
            "registry": nerv.registry.summary(), "recent": slog.recent_ring()[-50:]}


@app.get("/api/nerv/events")
def nerv_events(since: int = 0) -> StreamingResponse:
    def gen():
        last = since
        while not _shutdown_requested.is_set():
            for e in slog.recent_ring(last):
                last = e["id"]
                yield f"data: {json.dumps(e, ensure_ascii=False, default=str)}\n\n"
            _shutdown_requested.wait(config.SIGNAL_POLL_INTERVAL_S)
    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/api/session-logs")
def session_logs(session: str = "", limit: int = 300) -> dict:
    return {"sessions": slog.sessions(), "entries": slog.recent(limit=limit, session=session)}


class UiFocusIn(BaseModel):
    route: str
    source: str = "agent"


@app.get("/llms.txt")
def llms_txt(request: Request) -> Response:
    from .ai_guide import render_llms_txt
    text = render_llms_txt(nerv, str(request.base_url).rstrip("/"))
    return Response(text, media_type="text/plain; charset=utf-8")


@app.get("/api/ai/manifest")
def ai_manifest(request: Request) -> dict:
    from .ai_guide import build_manifest
    return build_manifest(nerv, str(request.base_url).rstrip("/"))


@app.get("/api/ui/focus")
def ui_focus_get() -> dict:
    from .ai_guide import ui_focus
    return ui_focus.get()


@app.post("/api/ui/focus")
def ui_focus_set(body: UiFocusIn, request: Request) -> dict:
    if request.headers.get("authorization"):
        raise HTTPException(403, "UI focus uses local workspace access")
    from .ai_guide import ui_focus
    try:
        return ui_focus.set(body.route, source=body.source)
    except ValueError as error:
        raise HTTPException(400, str(error)) from None


# ---- static web app (frontend/out) -------------------------------------------------------


class _WebMount(Mount):
    """Serve static UI files at / without shadowing /api/* 404/405 routing semantics."""

    def matches(self, scope):
        if scope.get("type") in {"http", "websocket"}:
            path = scope.get("path", "")
            if path == "/api" or path.startswith("/api/"):
                return Match.NONE, {}
        return super().matches(scope)


_WEB = paths.WEB_ROOT
if os.path.isdir(_WEB):
    app.router.routes.append(_WebMount("/", app=StaticFiles(directory=_WEB, html=True), name="web"))
else:
    @app.get("/")
    def home() -> Response:
        return Response("NERV backend is up. Build the web app (frontend) or use the CLI.", media_type="text/plain")
