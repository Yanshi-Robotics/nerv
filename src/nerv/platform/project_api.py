"""Operator Project endpoints and authenticated external-agent dispatch."""
from __future__ import annotations

import secrets
import threading
from weakref import WeakKeyDictionary

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from jsonschema.exceptions import ValidationError

from .. import paths
from .control_schemes import ensure_default_scheme, resolve_robot_actions
from .mcp_host import current_mode
from .projects import EXECUTIONS, PROJECT_TYPES, ProjectInput, ProjectService
from .registry.compat import check as compat_check
from .registry.schema import world_effective_max_robots, world_is_single_node
from .spawns import normalize_spawn_pose, pick_spawn_slots, resolve_spawns

_services = WeakKeyDictionary()
_lock = threading.RLock()
_project_launch_locks: dict[str, threading.RLock] = {}


def _project_lock(pid: str) -> threading.RLock:
    """Level-L0 per-project serialization lock preventing concurrent AI + UI launch races."""
    with _lock:
        return _project_launch_locks.setdefault(pid, threading.RLock())


def services(hub):
    with _lock:
        if hub not in _services:
            from ..brain_core.core import BrainCore
            projects = ProjectService(hub)
            _services[hub] = (projects, BrainCore(hub, projects))
        return _services[hub]


def shutdown(hub):
    with _lock:
        value = _services.pop(hub, None)
    if value:
        value[1].shutdown()


class ConnectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    projects: list[str]
    world_grants: list[dict] = Field(default_factory=list)
    permissions: list[str] = Field(default_factory=lambda: ["observe"])


class InvokeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str
    brain_instance_id: str | None = None
    transport_id: str | None = None
    arguments: dict = Field(default_factory=dict)


class ControlInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str
    owner_id: str | None = None


class LaunchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    world_instance_id: str | None = None
    spawn: dict | None = None


class WorldAddRobotInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=160)
    spawn: dict | None = None
    start_run: bool = True


class WorldReconfigureInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    world_configuration: dict = Field(default_factory=dict)


class QuickPairInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    mode: str = ""
    project_id: str | None = None
    world_instance_id: str | None = None
    template_project_id: str | None = None
    permissions: list[str] = Field(default_factory=lambda: ["observe", "control"])
    max_instances: int = Field(default=1, ge=1, le=16)
    allow_control: bool = True
    spawn_slots: list[dict] | None = None


def _ensure_project_scheme(hub, projects, pid: str) -> dict:
    project = projects.store.get(pid)
    if not project.get("robot") or project["robot"] not in hub.registry.bodies:
        return project
    updated = project
    scheme_id = project.get("scheme") or ""
    scheme_rev = project.get("scheme_revision") or None
    if not scheme_id:
        scheme = ensure_default_scheme(hub, project["robot"], project["mode"])
        if scheme is None:
            return project
        execution = {
            "external_vlm": "external_vlm",
            "external_skills": "external_skills",
            "external_hybrid": "external_hybrid",
            "external_stream": "external_stream",
            "fixed_policy": "act",
        }.get(scheme.template, project["execution"])
        updated = projects.update(pid, {
            "expected_revision": project["revision"],
            "scheme": scheme.id,
            "scheme_revision": scheme.revision,
            "execution": execution,
        })
        scheme_id, scheme_rev = scheme.id, scheme.revision
    active = projects.active_run(pid)
    if active and active.get("status") == "reserved":
        active.update(project_revision=updated["revision"], snapshot=updated)
        projects.store.save_run(pid, active)
    elif active and active.get("status") == "running" and active.get("session_id") and scheme_id:
        try:
            session = hub.store.get(active["session_id"])
        except KeyError:
            session = None
        if session is not None and session.status == "active" and not session.control_scheme:
            hub.tasks.select_scheme(session.id, scheme_id, scheme_rev)
            active.update(project_revision=updated["revision"], snapshot=updated)
            projects.store.save_run(pid, active)
    return updated


def _mcp_snippet(client_id: str, brain_id: str | None = None) -> tuple[str, dict]:
    args = ["mcp"]
    if current_mode() == "dev":
        args.extend(["--home", paths.NERV_HOME])
    if brain_id:
        args.extend(["--brain", brain_id])
    args.extend(["--client", client_id])
    cli_command = "nerv " + " ".join(args)
    mcp_json = {"mcpServers": {"nerv": {"command": "nerv", "args": args}}}
    return cli_command, mcp_json


def _detail(projects, pid):
    value = projects.get(pid)
    return {"project": {k: v for k, v in value.items() if k not in ("runs", "active_run")},
            "runs": value["runs"], "active_run": value["active_run"], "readiness": projects.readiness(pid)}


def router(get_hub):
    api = APIRouter()

    def operator(request):
        # A bearer used for MCP grants no access to browser-only operator routes.
        if request.headers.get("authorization"):
            raise HTTPException(403, "Use the NERV operator interface")

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (KeyError, FileNotFoundError) as error:
            raise HTTPException(404, "Project, world, or run not found") from error
        except ValidationError as error:
            raise HTTPException(409, getattr(error, "message", str(error))) from error
        except (ValueError, RuntimeError) as error:
            raise HTTPException(409, str(error)) from error

    @api.get("/api/project-capabilities")
    def capabilities():
        return {"schema": 1, "types": PROJECT_TYPES, "executions": EXECUTIONS}

    @api.get("/api/projects")
    def projects_list():
        return services(get_hub())[0].list()

    @api.post("/api/projects")
    def project_create(request: Request, payload: ProjectInput):
        operator(request)
        return call(services(get_hub())[0].create, payload.model_dump())

    @api.get("/api/projects/{pid}")
    def project_get(pid: str):
        return call(_detail, services(get_hub())[0], pid)

    @api.patch("/api/projects/{pid}")
    def project_update(pid: str, request: Request, payload: dict):
        operator(request)
        return call(services(get_hub())[0].update, pid, payload)

    @api.delete("/api/projects/{pid}")
    def project_delete(pid: str, request: Request):
        operator(request)
        with _project_lock(pid):
            result = call(services(get_hub())[0].delete, pid)
        with _lock:
            _project_launch_locks.pop(pid, None)
        return result

    @api.post("/api/projects/{pid}/open")
    def project_open(pid: str, request: Request):
        operator(request)
        projects = services(get_hub())[0]
        call(projects.store.open, pid)
        return call(_detail, projects, pid)

    @api.post("/api/projects/{pid}/launch")
    def project_launch(pid: str, request: Request, payload: LaunchInput | None = None):
        operator(request)
        with _project_lock(pid):
            return _project_launch_locked(pid, payload)

    def _project_launch_locked(pid: str, payload: LaunchInput | None = None):
        hub = get_hub()
        projects, core = services(hub)
        opts = payload or LaunchInput()
        project = call(projects.store.get, pid)

        active = projects.active_run(pid)
        if active and active.get("status") == "running" and projects.readiness(pid)["ready"]:
            session = call(projects.require_session, pid)
            wid = active.get("world_instance_id")
            world_rec = None
            if wid:
                try:
                    world_rec = projects.worlds.get(wid)
                except (KeyError, FileNotFoundError, OSError, ValueError):
                    world_rec = None
            return {
                "project": projects.get(pid),
                "run": active,
                "session": session.summary(),
                "world_instance": world_rec,
            }

        project = call(_ensure_project_scheme, hub, projects, pid)

        if project["mode"] == "real":
            resource = core.resources.for_project(pid)
            ready_hw = False
            if resource and resource.get("status") == "ready":
                client = hub.body_client(resource["robot_instance_id"])
                ready_hw = bool(
                    client and (client.health() or {}).get("epoch") == resource.get("runtime_epoch")
                )
            if not ready_hw:
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": "Connect and verify the physical robot before launching a Real World run",
                        "code": "hardware_connect_required",
                        "robot": project["robot"],
                    },
                )
            started = call(projects.create_run, pid, operator=True)
            return {
                "project": projects.get(pid),
                "run": started["run"],
                "session": started["session"],
                "world_instance": None,
            }

        # Simulation launch orchestration.
        if project["robot"] not in hub.registry.bodies:
            raise HTTPException(409, f"Unknown robot profile: {project['robot']!r}")
        if project["world"] not in hub.registry.worlds:
            raise HTTPException(409, f"Unknown simulation world: {project['world']!r}")
        world_spec = hub.registry.world(project["world"])
        body_spec = hub.registry.body(project["robot"])
        ok, reason = compat_check(world_spec, body_spec)
        if not ok:
            raise HTTPException(409, reason)

        if opts.spawn is not None:
            start_h = float((body_spec.actuators or {}).get("start_height", 0.0))
            call(normalize_spawn_pose, opts.spawn, default_z=start_h)

        is_single = world_is_single_node(world_spec)
        eff_max = world_effective_max_robots(world_spec)
        is_ext_single = bool(world_spec.command) and eff_max == 1

        def _conflict_409(active_world):
            return JSONResponse(
                status_code=409,
                content={
                    "detail": (
                        f"Scene '{project['world']}' already has an active instance "
                        f"({active_world['world_instance_id']}); stop it before launching another"
                    ),
                    "code": "single_active_world_conflict",
                    "world_instance_id": active_world["world_instance_id"],
                },
            )

        def _create_and_bind(policy_max: int, *, prepare_first: bool) -> str:
            created = call(
                projects.worlds.create,
                project["world"],
                project["robot"],
                topology_policy={"max_robots": policy_max},
            )
            created_wid = created["world_instance_id"]
            try:
                if prepare_first:
                    projects.worlds.prepare(created)
                bound = projects.worlds.bind_existing_project(created_wid, pid, spawn=opts.spawn)
                return bound["world"]["world_instance_id"]
            except Exception as error:
                try:
                    projects.worlds.stop(created_wid)
                except Exception:
                    pass
                try:
                    projects.worlds.delete_world(created_wid)
                except Exception:
                    pass
                if isinstance(error, (KeyError, FileNotFoundError)):
                    raise HTTPException(404, "Project, world, or run not found") from error
                if isinstance(error, ValidationError):
                    raise HTTPException(409, getattr(error, "message", str(error))) from error
                if isinstance(error, (ValueError, RuntimeError)):
                    raise HTTPException(409, str(error)) from error
                raise

        resource = core.resources.for_project(pid)
        wid = None
        if resource and resource.get("shared_world") and resource.get("world_instance_id"):
            assigned_wid = resource["world_instance_id"]
            try:
                world_rec = projects.worlds.get(assigned_wid)
            except (KeyError, FileNotFoundError, OSError, ValueError):
                world_rec = None
            if world_rec is not None:
                if opts.world_instance_id and opts.world_instance_id != assigned_wid:
                    if world_rec["status"] in {"preparing", "ready", "changing"}:
                        raise HTTPException(409, "Project is already bound to another active World; remove or stop it first")
                else:
                    wid = assigned_wid
                    if world_rec["status"] == "ready" and resource.get("status") == "ready":
                        pass
                    elif world_rec["status"] == "ready":
                        raise HTTPException(
                            409,
                            f"Assigned robot runtime in World ({wid}) is in state '{resource.get('status')}'; stop or recover the World first",
                        )
                    elif world_rec["status"] in {"stopped", "interrupted", "configured"}:
                        if is_ext_single:
                            active_other = next(
                                (
                                    w for w in projects.worlds.list()
                                    if w.get("world") == project["world"]
                                    and w.get("world_instance_id") != wid
                                    and w.get("status") in {"preparing", "ready", "changing"}
                                ),
                                None,
                            )
                            if active_other is not None:
                                return _conflict_409(active_other)
                        in_roster = any(s.get("project_id") == pid for s in (world_rec.get("roster") or []))
                        if in_roster:
                            call(projects.worlds.prepare, world_rec, restart=True)
                        else:
                            if not is_single:
                                call(projects.worlds.prepare, world_rec, restart=True)
                            call(projects.worlds.bind_existing_project, wid, pid, spawn=opts.spawn)
                    else:
                        raise HTTPException(
                            409,
                            f"Assigned World ({wid}) is in state '{world_rec['status']}'; stop or recover it first",
                        )

        if wid is None:
            if opts.world_instance_id:
                target = call(projects.worlds.get, opts.world_instance_id)
                if not is_single and target["status"] in {"configured", "stopped", "interrupted"}:
                    call(projects.worlds.prepare, target, restart=True)
                bound = call(projects.worlds.bind_existing_project, target["world_instance_id"], pid, spawn=opts.spawn)
                wid = bound["world"]["world_instance_id"]
            elif is_ext_single:
                active_same = next(
                    (
                        w for w in projects.worlds.list()
                        if w.get("world") == project["world"]
                        and w.get("status") in {"preparing", "ready", "changing"}
                    ),
                    None,
                )
                if active_same is not None:
                    if (
                        active_same.get("status") == "ready"
                        and active_same.get("robot_profile") == project["robot"]
                        and not active_same.get("roster")
                    ):
                        bound = call(
                            projects.worlds.bind_existing_project,
                            active_same["world_instance_id"],
                            pid,
                            spawn=opts.spawn,
                        )
                        wid = bound["world"]["world_instance_id"]
                    else:
                        return _conflict_409(active_same)
                else:
                    wid = _create_and_bind(eff_max, prepare_first=True)
            elif is_single:
                wid = _create_and_bind(1, prepare_first=False)
            else:
                wid = _create_and_bind(eff_max, prepare_first=True)

        started = call(projects.create_run, pid, operator=True)
        return {
            "project": projects.get(pid),
            "run": started["run"],
            "session": started["session"],
            "world_instance": projects.worlds.get(wid) if wid else None,
        }

    @api.post("/api/projects/{pid}/runs")
    def run_start(pid: str, request: Request):
        operator(request)
        return call(services(get_hub())[0].create_run, pid, operator=True)

    @api.post("/api/projects/{pid}/runs/{rid}/stop")
    def run_stop(pid: str, rid: str, request: Request):
        operator(request)
        return call(services(get_hub())[0].stop_run, pid, rid)

    @api.get("/api/projects/{pid}/control")
    def control_get(pid: str):
        projects, gateway = services(get_hub())
        call(projects.get, pid)
        return call(gateway.control, pid)

    @api.post("/api/projects/{pid}/control")
    def control_update(pid: str, request: Request, payload: ControlInput):
        operator(request)
        _, gateway = services(get_hub())
        if payload.action == "pause":
            return call(gateway.pause, pid)
        if payload.action in {"takeover", "release"}:
            return call(gateway.set_control, pid, accepting=False, owner_id=None)
        if payload.action == "resume":
            if not payload.owner_id:
                raise HTTPException(400, "Select the Agent receiving control")
            return call(gateway.set_control, pid, accepting=True, owner_id=payload.owner_id)
        raise HTTPException(400, "Unknown operator action")

    @api.post("/api/projects/{pid}/brain")
    def reserve_brain(pid: str, request: Request, payload: dict):
        operator(request)
        if set(payload) != {"client_id"}:
            raise HTTPException(400, "Provide exactly client_id")
        return call(services(get_hub())[1].reserve, pid, payload["client_id"])

    @api.post("/api/world-instances")
    def world_create(request: Request, payload: dict):
        operator(request)
        worlds = services(get_hub())[0].worlds
        if set(payload) == {"robots"}:
            return call(worlds.configure, payload["robots"])
        if not {'scene', 'robot_profile'} <= set(payload) or set(payload) - {'scene', 'robot_profile', 'topology_policy'}:
            raise HTTPException(400, 'Provide scene, robot_profile and optional topology_policy')
        return call(worlds.create, **payload)

    @api.get('/api/world-instances')
    def worlds_list():
        return services(get_hub())[0].worlds.list()

    @api.post('/api/world-instances/{wid}/start')
    def world_start(wid: str, request: Request):
        operator(request)
        worlds = services(get_hub())[0].worlds
        return call(worlds.prepare, call(worlds.get, wid), restart=True)

    @api.get("/api/world-instances/{wid}")
    def world_get(wid: str):
        return call(services(get_hub())[0].worlds.get, wid)

    def _shared_world_url(wid: str) -> tuple[dict, str]:
        hub = get_hub()
        world = call(services(hub)[0].worlds.get, wid)
        node = hub.launcher.nodes.get(f"shared_world:{wid}")
        if node is None or not getattr(node, "url", ""):
            raise HTTPException(404, "Shared world process is not running")
        return world, str(node.url).rstrip("/")

    @api.get("/api/world-instances/{wid}/map")
    def world_map(wid: str):
        import httpx
        world, url = _shared_world_url(wid)
        try:
            resp = httpx.get(f"{url}/operator/geometry", timeout=3.0)
            resp.raise_for_status()
            raw = resp.json()
        except Exception as exc:
            raise HTTPException(503, f"World geometry unavailable: {exc}") from exc

        roster_by_rid = {
            r.get("robot_instance_id"): r
            for r in (world.get("roster") or [])
            if isinstance(r, dict) and r.get("robot_instance_id")
        }
        boxes = []
        min_x = float("inf")
        min_y = float("inf")
        max_x = float("-inf")
        max_y = float("-inf")
        for box in raw.get("collision_geometry") or []:
            if int(box.get("body_id", -1)) != 0:
                continue
            bounds = box.get("bounds")
            if not isinstance(bounds, list) or len(bounds) != 2:
                continue
            lo, hi = bounds[0], bounds[1]
            if len(lo) < 3 or len(hi) < 3:
                continue
            x0, y0, z0 = float(lo[0]), float(lo[1]), float(lo[2])
            x1, y1, z1 = float(hi[0]), float(hi[1]), float(hi[2])
            if (x1 - x0) <= 1e-4 or (y1 - y0) <= 1e-4:
                continue
            min_x = min(min_x, x0)
            min_y = min(min_y, y0)
            max_x = max(max_x, x1)
            max_y = max(max_y, y1)
            boxes.append({
                "name": str(box.get("name") or ""),
                "min": [round(x0, 3), round(y0, 3), round(z0, 3)],
                "max": [round(x1, 3), round(y1, 3), round(z1, 3)],
            })

        robots = []
        for rid, info in (raw.get("robots") or {}).items():
            st = (info or {}).get("status") or {}
            base = st.get("base") or {}
            member = roster_by_rid.get(rid, {})
            rx = float(base.get("x", 0.0))
            ry = float(base.get("y", 0.0))
            rz = float(base.get("z", 0.0))
            min_x = min(min_x, rx - 1.0)
            min_y = min(min_y, ry - 1.0)
            max_x = max(max_x, rx + 1.0)
            max_y = max(max_y, ry + 1.0)
            robots.append({
                "robot_instance_id": rid,
                "project_id": member.get("project_id", ""),
                "project_name": member.get("project_name", rid),
                "origin": member.get("origin", "operator"),
                "x": round(rx, 3),
                "y": round(ry, 3),
                "z": round(rz, 3),
                "yaw_deg": round(float(base.get("yaw_deg", 0.0)), 1),
                "fallen": st.get("fallen"),
                "room_key": st.get("room_key", ""),
                "room_label": st.get("room_label", ""),
            })

        if not (min_x < max_x and min_y < max_y):
            min_x, min_y, max_x, max_y = -5.0, -5.0, 5.0, 5.0
        return {
            "world_instance_id": wid,
            "world": world.get("world", ""),
            "epoch": raw.get("epoch", ""),
            "topology_revision": world.get("topology_revision", 1),
            "bounds": [round(min_x, 3), round(min_y, 3), round(max_x, 3), round(max_y, 3)],
            "boxes": boxes,
            "robots": robots,
        }

    @api.get("/api/world-instances/{wid}/poses")
    def world_poses(wid: str):
        import httpx
        world, url = _shared_world_url(wid)
        try:
            resp = httpx.get(f"{url}/status", timeout=2.0)
            resp.raise_for_status()
            raw = resp.json()
        except Exception as exc:
            raise HTTPException(503, f"World status unavailable: {exc}") from exc

        roster_by_rid = {
            r.get("robot_instance_id"): r
            for r in (world.get("roster") or [])
            if isinstance(r, dict) and r.get("robot_instance_id")
        }
        robots = []
        for rid, st in (raw.get("robots") or {}).items():
            base = (st or {}).get("base") or {}
            member = roster_by_rid.get(rid, {})
            robots.append({
                "robot_instance_id": rid,
                "project_id": member.get("project_id", ""),
                "project_name": member.get("project_name", rid),
                "origin": member.get("origin", "operator"),
                "x": round(float(base.get("x", 0.0)), 3),
                "y": round(float(base.get("y", 0.0)), 3),
                "z": round(float(base.get("z", 0.0)), 3),
                "yaw_deg": round(float(base.get("yaw_deg", 0.0)), 1),
                "fallen": (st or {}).get("fallen"),
                "realtime_ratio": (st or {}).get("realtime_ratio"),
                "room_key": (st or {}).get("room_key", ""),
                "room_label": (st or {}).get("room_label", ""),
            })
        return {
            "world_instance_id": wid,
            "epoch": raw.get("epoch", ""),
            "topology_revision": world.get("topology_revision", 1),
            "robots": robots,
        }

    @api.post('/api/world-instances/{wid}/agent-topology')
    def world_agent_topology(wid: str, request: Request, payload: dict):
        operator(request)
        if set(payload) != {'allow_agent_changes', 'expected_topology_revision'}:
            raise HTTPException(400, 'Provide permission and expected topology revision')
        return call(services(get_hub())[1].discovery.set_agent_topology, wid, **payload)

    @api.post("/api/world-instances/{wid}/stop")
    def world_stop(wid: str, request: Request):
        operator(request)
        return call(services(get_hub())[0].worlds.stop, wid)

    @api.post("/api/world-instances/{wid}/robots")
    def world_add_robot(wid: str, request: Request, payload: WorldAddRobotInput):
        operator(request)
        hub = get_hub()
        projects, _core = services(hub)
        call(_ensure_project_scheme, hub, projects, payload.project_id)
        bound = call(projects.worlds.bind_existing_project, wid, payload.project_id, spawn=payload.spawn)
        started = call(projects.create_run, payload.project_id, operator=True) if payload.start_run else None
        return {
            "world": call(projects.worlds.get, wid),
            "resource": bound["resource"],
            "project": projects.get(payload.project_id),
            "run": started["run"] if started else None,
            "session": started["session"] if started else None,
        }

    @api.post("/api/world-instances/{wid}/reconfigure")
    def world_reconfigure(wid: str, request: Request, payload: WorldReconfigureInput):
        operator(request)
        return call(services(get_hub())[0].worlds.rebuild_single_world, wid, payload.world_configuration)

    @api.delete("/api/world-instances/{wid}")
    def world_delete(wid: str, request: Request):
        operator(request)
        return call(services(get_hub())[0].worlds.delete_world, wid)

    @api.get("/api/worlds/{scene}/spawns")
    def world_spawns(scene: str, robot: str = Query(""), world_instance_id: str | None = Query(None)):
        hub = get_hub()
        if world_instance_id:
            services(hub)
        return call(resolve_spawns, hub, scene, robot, world_instance_id=world_instance_id)

    @api.get("/api/robots/{body}/actions")
    def robot_actions(body: str, mode: str = Query("sim")):
        return call(resolve_robot_actions, get_hub(), body, mode)

    @api.get('/api/robot-instances')
    def robots_list():
        return services(get_hub())[1].resources.list()

    @api.get('/api/robot-instances/{rid}/observation')
    def resource_observation(rid: str, request: Request):
        operator(request)
        core = services(get_hub())[1]
        resource = call(core.resources.get, rid)
        return call(core._read_resource, resource['project_id'], 'observe')

    @api.post('/api/projects/{pid}/runtime/connect')
    def device_connect(pid: str, request: Request):
        operator(request)
        return call(services(get_hub())[1].attachments.connect, pid, operator=True)

    @api.post('/api/robot-instances/{rid}/disconnect')
    def device_disconnect(rid: str, request: Request):
        operator(request)
        return call(services(get_hub())[1].attachments.disconnect, rid, operator=True)

    @api.post('/api/robot-instances/{rid}/remove')
    def robot_remove(rid: str, request: Request):
        operator(request)
        projects, core = services(get_hub())
        resource = call(core.resources.get, rid)
        if resource['mode'] != 'sim':
            raise HTTPException(409, 'Physical robots cannot be removed by a simulation operation')
        return call(projects.worlds.remove_robot, resource)

    @api.get("/api/agent-connections")
    def connection_list():
        return services(get_hub())[1].list()

    @api.post("/api/agent-connections")
    def connection_create(request: Request, payload: ConnectionInput):
        operator(request)
        return call(services(get_hub())[1].create, **payload.model_dump())

    @api.post("/api/agent-connections/quick-pair")
    def connection_quick_pair(request: Request, payload: QuickPairInput):
        operator(request)
        hub = get_hub()
        projects, core = services(hub)
        mode = payload.mode.strip().lower()
        if not mode:
            if payload.project_id and not payload.world_instance_id:
                mode = "attach"
            elif payload.world_instance_id and not payload.project_id:
                mode = "world"
            else:
                raise HTTPException(400, "Specify mode ('attach' or 'world') with project_id or world_instance_id")
        if mode not in {"attach", "world"}:
            raise HTTPException(400, "Quick-pair mode must be 'attach' or 'world'")

        host_mode = current_mode()

        if mode == "attach":
            if not payload.project_id:
                raise HTTPException(400, "Select a project_id for attach quick-pair")
            call(projects.store.get, payload.project_id)
            call(_ensure_project_scheme, hub, projects, payload.project_id)
            paired = call(core.create, payload.name, [payload.project_id], payload.permissions)
            client_id = paired["connection"]["id"]
            try:
                binding = call(core.reserve, payload.project_id, client_id)
            except Exception:
                core.revoke(client_id)
                raise
            with core.resources.lock:
                res_rec = core.resources.for_project(payload.project_id)
                if res_rec is not None and res_rec.get("mode") == "sim":
                    core.resources.save({**res_rec, "allow_control": bool(payload.allow_control)})
            brain_id = binding["brain_instance_id"]
            cli_command, mcp_json = _mcp_snippet(client_id, brain_id=brain_id)
            return {
                "mode": "attach",
                "connection": paired["connection"],
                "brain_instance_id": brain_id,
                "project_id": payload.project_id,
                "host_mode": host_mode,
                "cli_command": cli_command,
                "mcp_json": mcp_json,
                "token": paired["token"],
            }

        # Mode B: grant an existing running/configured shared World for dynamic robot_allocate.
        if not payload.world_instance_id:
            raise HTTPException(400, "Select a world_instance_id for world quick-pair")
        wid = payload.world_instance_id
        world = call(projects.worlds.get, wid)
        if projects.worlds._backend(world) == "single_node":
            raise HTTPException(
                409,
                "Single-node scenes do not support dynamic multi-robot allocation; pair directly to the project instead",
            )
        if not world.get("topology_policy", {}).get("allow_agent_changes"):
            world = call(
                core.discovery.set_agent_topology,
                wid,
                allow_agent_changes=True,
                expected_topology_revision=world.get("topology_revision", 1),
            )

        template_pid = payload.template_project_id
        if template_pid:
            template = call(projects.store.get, template_pid)
            if (
                template["mode"] != "sim"
                or template["world"] != world["world"]
                or template["robot"] != world["robot_profile"]
                or template.get("world_configuration")
            ):
                raise HTTPException(409, "Allocation template does not match the World")
            call(_ensure_project_scheme, hub, projects, template_pid)
        else:
            existing_tpl = next(
                (
                    p for p in projects.store.list()
                    if p.get("origin") == "internal_template"
                    and p.get("mode") == "sim"
                    and p.get("world") == world["world"]
                    and p.get("robot") == world["robot_profile"]
                    and not p.get("world_configuration")
                ),
                None,
            )
            if existing_tpl is not None:
                template_pid = existing_tpl["id"]
                call(_ensure_project_scheme, hub, projects, template_pid)
            else:
                scheme = ensure_default_scheme(hub, world["robot_profile"], "sim")
                execution = (
                    {
                        "external_vlm": "external_vlm",
                        "external_skills": "external_skills",
                        "external_hybrid": "external_hybrid",
                        "external_stream": "external_stream",
                        "fixed_policy": "act",
                    }.get(scheme.template, "external_vlm")
                    if scheme is not None
                    else "external_vlm"
                )
                created_tpl = call(
                    projects.create,
                    {
                        "name": f"Template · {world['world']} ({world['robot_profile']})"[:120],
                        "mode": "sim",
                        "robot": world["robot_profile"],
                        "world": world["world"],
                        "execution": execution,
                        "scheme": scheme.id if scheme is not None else "",
                        "scheme_revision": scheme.revision if scheme is not None else 0,
                        "origin": "internal_template",
                    },
                )
                template_pid = created_tpl["id"]

        if payload.spawn_slots is not None:
            body_spec = hub.registry.bodies.get(world["robot_profile"])
            start_h = float((body_spec.actuators or {}).get("start_height", 0.0)) if body_spec else 0.0
            slots = [call(normalize_spawn_pose, slot, default_z=start_h) for slot in payload.spawn_slots]
        else:
            slots = call(
                pick_spawn_slots,
                hub,
                world["world"],
                world["robot_profile"],
                payload.max_instances,
                world_instance_id=wid,
            )

        grant = {
            "world_instance_id": wid,
            "template_project_id": template_pid,
            "max_instances": payload.max_instances,
            "spawn_slots": slots,
            "allow_control": payload.allow_control,
        }
        paired = call(core.create, payload.name, [], payload.permissions, world_grants=[grant])
        client_id = paired["connection"]["id"]
        cli_command, mcp_json = _mcp_snippet(client_id)
        return {
            "mode": "world",
            "connection": paired["connection"],
            "world_instance_id": wid,
            "template_project_id": template_pid,
            "spawn_slots": slots,
            "host_mode": host_mode,
            "cli_command": cli_command,
            "mcp_json": mcp_json,
            "token": paired["token"],
        }

    @api.post("/api/agent-connections/{connection_id}/revoke")
    def connection_revoke(connection_id: str, request: Request):
        operator(request)
        return call(services(get_hub())[1].revoke, connection_id)

    @api.post("/api/agent/transport")
    def transport(request: Request, payload: dict):
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            raise HTTPException(401, "Agent pairing is required")
        instance = getattr(request.app.state, "agent_host_instance", None)
        if instance and not secrets.compare_digest(instance, request.headers.get("x-nerv-host-instance", "")):
            raise HTTPException(409, "Host instance changed")
        if set(payload) - {"action", "brain_instance_id", "transport_id"}:
            raise HTTPException(400, "Invalid transport arguments")
        try:
            return services(get_hub())[1].transport(header[7:], payload.get("action"),
                payload.get("brain_instance_id"), payload.get("transport_id"))
        except PermissionError as error:
            raise HTTPException(403, "Agent permission denied") from error
        except (ValueError, KeyError) as error:
            raise HTTPException(409, str(error)) from error

    @api.post("/api/agent/invoke")
    def invoke(request: Request, payload: InvokeInput):
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            raise HTTPException(401, "Agent pairing is required")
        instance = getattr(request.app.state, "agent_host_instance", None)
        supplied = request.headers.get("x-nerv-host-instance", "")
        if instance and not secrets.compare_digest(instance, supplied):
            raise HTTPException(409, "Host instance changed; reconnect the MCP client")
        try:
            return services(get_hub())[1].invoke(header[7:], payload.operation, payload.arguments, payload.brain_instance_id, payload.transport_id)
        except ValidationError as error:
            raise HTTPException(400, "Invalid Agent operation arguments") from error
        except PermissionError as error:
            raise HTTPException(403, "Agent permission denied; check pairing and project scope") from error
        except KeyError as error:
            raise HTTPException(404, "Requested resource unavailable") from error
        except (ValueError, RuntimeError) as error:
            raise HTTPException(409, str(error)) from error

    return api
