"""Operator-owned World lifecycle and serialized membership transactions."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import threading
import time
import uuid

from ..platform.projects import _write, _id
from ..platform.registry.compat import check as compat_check
from ..platform.registry.schema import world_effective_max_robots, world_is_single_node
from ..platform.spawns import normalize_spawn_pose, pick_spawn_slots


def source_revision(spec):
    """Pin scene inputs before launch, including meshes/textures and generators."""
    root = Path(spec.assets_root).resolve()
    if not root.is_dir():
        raise ValueError('Registered scene assets are unavailable')
    # Fast-path immutable installed World Packs verified by SHA-256 at install time.
    asset = getattr(spec, 'asset', None) or {}
    if asset.get('kind') == 'world_pack' and asset.get('pack_sha256'):
        pack_manifest = root / 'world-pack.json'
        if not pack_manifest.is_file():
            raise ValueError('Installed World Pack manifest is missing; reinstall the World Pack')
        return {
            'sha256': str(asset.get('revision') or asset['pack_sha256']),
            'pack_sha256': str(asset['pack_sha256']),
            'files': int(asset.get('files_count') or 0),
        }
    digest = hashlib.sha256()
    count = 0
    extensions = {'.xml', '.obj', '.stl', '.png', '.jpg', '.jpeg', '.webp', '.yaml', '.yml', '.json', '.py'}
    for path in sorted(root.rglob('*')):
        relative = path.relative_to(root)
        if any(part.startswith('.') or part == '__pycache__' for part in relative.parts):
            continue
        if path.suffix.lower() not in extensions or not path.is_file():
            continue
        if not path.resolve().is_relative_to(root):
            raise ValueError('Scene input escapes its registered asset root')
        digest.update(relative.as_posix().encode() + b'\0')
        with path.open('rb') as stream:
            file_hash = hashlib.file_digest(stream, 'sha256').digest()
        digest.update(file_hash)
        count += 1
    if not count:
        raise ValueError('Registered scene has no revisionable inputs')
    return {'sha256':digest.hexdigest(), 'files':count}


class WorldInstances:
    def __init__(self, projects):
        self.projects, self.hub = projects, projects.hub
        self.root = projects.store.root.parent / 'world-instances'
        self.lock = threading.RLock()
        self._health_lock = threading.Lock()
        self._last_health = 0.0
        # No process resurrection or movement after Host recovery.
        for path in self.root.glob('world_*.json'):
            value = json.loads(path.read_text())
            was_active = value['status'] in {'preparing', 'ready', 'changing', 'stopping'}
            if was_active:
                value.update(status='interrupted', reason='Host restarted; operator restart required')
            if was_active or value.get('health', {}).get('state') == 'healthy':
                if value.get('health'):
                    value['last_known_health'] = value['health']
                value['health'] = dict(state='unknown', reason='host_restarted', observed_at=None,
                    process_alive=None, expected_epoch=value.get('epoch'), observed_epoch=None)
                _write(path, value)

    def get(self, wid):
        return json.loads((self.root / (_id(wid) + '.json')).read_text())

    def save(self, value):
        _write(self.root / (value['world_instance_id'] + '.json'), value)

    def for_run(self, run):
        if run and run.get('shared_world'):
            return self.get(run['world_instance_id'])
        return None

    def _backend(self, world, spec=None):
        declared = world.get('backend')
        if declared in {'single_node', 'shared_world'}:
            return declared
        if spec is None:
            spec = self.hub.registry.worlds.get(world.get('world', ''))
        return 'single_node' if (spec is not None and world_is_single_node(spec)) else 'shared_world'

    def _capacity(self, world, spec=None):
        if spec is None:
            spec = self.hub.registry.worlds.get(world.get('world', ''))
        if self._backend(world, spec) == 'single_node':
            return 1
        spec_max = world_effective_max_robots(spec) if spec is not None else 4
        spec_declared_max = getattr(spec, 'max_robots', None) if spec is not None else None
        policy_max = world.get('topology_policy', {}).get('max_robots')
        if type(policy_max) is int and policy_max >= 1:
            if spec_declared_max is not None:
                return min(policy_max, spec_declared_max)
            return policy_max
        return spec_max if spec_declared_max is not None else 2

    def _check_external_single_instance_guard(self, wid, spec):
        if not (bool(getattr(spec, 'command', None)) and world_effective_max_robots(spec) == 1):
            return
        for other in self.list():
            if (other['world_instance_id'] != wid
                    and other.get('world') == spec.name
                    and other.get('status') in {'preparing', 'ready', 'changing'}):
                raise ValueError(
                    f"Scene '{spec.name}' already has an active instance ({other['world_instance_id']}); "
                    "stop it before starting another"
                )

    def create(self, scene, robot_profile, *, topology_policy=None):
        """Operator-created empty World. A profile selects the scene's template only."""
        spec = self.hub.registry.world(scene)
        body = self.hub.registry.body(robot_profile)
        if spec.kind != 'sim' or body.name not in spec.supports:
            raise ValueError('Select a compatible simulation scene and robot template')
        backend = 'single_node' if world_is_single_node(spec) else 'shared_world'
        policy = dict(topology_policy or {})
        if set(policy) - {'allow_agent_changes', 'max_robots'}:
            raise ValueError('Unknown World topology policy')
        if type(policy.get('allow_agent_changes', False)) is not bool:
            raise ValueError('Specify whether Agent topology requests are allowed')
        if type(policy.get('max_robots', 1 if backend == 'single_node' else 2)) is not int or policy.get('max_robots', 1 if backend == 'single_node' else 2) < 1:
            raise ValueError('World capacity must be a positive integer')
        if backend == 'single_node' and policy.get('max_robots', 1) > 1:
            raise ValueError('Single-node scenes support at most one robot')
        spec_declared_max = getattr(spec, 'max_robots', None)
        if spec_declared_max is not None and 'max_robots' in policy and policy['max_robots'] > spec_declared_max:
            raise ValueError(f"World '{scene}' supports at most {spec_declared_max} robot(s)")
        world = dict(world_instance_id='world_' + uuid.uuid4().hex, world=scene,
                     robot_profile=robot_profile, backend=backend, status='configured', generation=1,
                     topology_revision=1, roster=[], created_at=time.time(),
                     source_revision=source_revision(spec), topology_policy=policy)
        self.save(world)
        return world

    def start(self, wid):
        return self.prepare(self.get(wid), restart=True)

    def list(self):
        return [json.loads(path.read_text()) for path in sorted(self.root.glob('world_*.json'))]

    def add_robot(self, resource, spawn):
        """Allocate the physical entity before any Run is allowed to start."""
        with self.lock:
            world = self.get(resource['world_instance_id'])
            spec = self.hub.registry.worlds.get(world['world'])
            if len(world['roster']) >= self._capacity(world, spec):
                raise ValueError('World capacity exhausted')
            if any(r['robot_instance_id'] == resource['robot_instance_id'] for r in world['roster']):
                return world
            if world['status'] != 'ready' or world.get('health', {}).get('state') == 'unknown':
                raise ValueError('Start the existing World before allocating a robot')
            project_name = ''
            try:
                project_name = self.projects.store.get(resource['project_id']).get('name', '')
            except (KeyError, OSError, ValueError):
                project_name = ''
            slot = dict(robot_instance_id=resource['robot_instance_id'], project_id=resource['project_id'],
                        project_name=project_name, run_id=None, spawn=spawn)
            body = self.hub.registry.body(world['robot_profile'])
            result = self._change_topology(world, add=slot)
            world.update(roster=world['roster'] + [slot], topology_revision=result['topology_revision'],
                         generation=world['generation'] + 1, status='ready')
            self.save(world)
            self._sync_generation(world)
            # Keep the committed entity discoverable even if Runtime preparation fails.
            self.projects.resources.save(dict(resource, shared_world=True, status='preparing'))
            try:
                handle = self.hub.launcher.nodes[f"world:{world['world_instance_id']}/{resource['robot_instance_id']}"]
                spec = self.hub.registry.world(world['world']).model_copy(update={'name':world['world_instance_id']})
                runtime = self.hub.launcher.ensure_runtime(body.model_copy(update={'name':resource['robot_instance_id']}),
                    'sim', spec, handle, scene_profile=world['world'], robot_profile=world['robot_profile'])
                self.projects.resources.save(dict(resource, shared_world=True, status='ready', runtime_epoch=runtime.meta.get('epoch')))
            except Exception as error:
                self.projects.resources.save(dict(resource, shared_world=True, status='failed', reason=str(error)))
                world.update(status='recovery_required', reason='Entity committed but Runtime preparation failed; operator stop and restart required')
                self.save(world)
                raise
            return world

    def bind_existing_project(self, wid, pid, *, spawn=None):
        """Bind an existing simulation Project onto a World without cloning a duplicate Project."""
        with self.lock:
            world = self.get(wid)
            project = self.projects.store.get(pid)
            if project['mode'] != 'sim':
                raise ValueError('Only simulation projects can be bound to a simulation World')
            if project['world'] != world['world'] or project['robot'] != world['robot_profile']:
                raise ValueError('Project scene or robot does not match this World')
            spec = self.hub.registry.world(world['world'])
            body = self.hub.registry.body(world['robot_profile'])
            ok, reason = compat_check(spec, body)
            if not ok:
                raise ValueError(reason)
            if source_revision(spec) != world['source_revision']:
                raise ValueError('Scene inputs changed after World allocation; create a new World')

            resources = self.projects.resources
            existing_slot = next((s for s in world['roster'] if s['project_id'] == pid), None)
            existing_res = resources.for_project(pid)
            if existing_slot is not None and existing_res is not None:
                if world['status'] == 'ready' and existing_res['status'] == 'ready':
                    return {'world': world, 'resource': existing_res}
            active = self.projects.active_run(pid)
            reserved_run = None
            if active:
                if active.get('status') != 'reserved' or (
                    active.get('shared_world') and active.get('world_instance_id') not in (None, wid)
                ):
                    raise ValueError('End the active run before rebinding this project')
                reserved_run = active
            if (existing_res and existing_res.get('shared_world')
                    and existing_res.get('world_instance_id') not in (None, wid)):
                other_wid = existing_res['world_instance_id']
                try:
                    other_world = self.get(other_wid)
                except (OSError, KeyError, ValueError):
                    other_world = None
                if other_world and other_world.get('status') in {'preparing', 'ready', 'changing'}:
                    raise ValueError(f"Project is already bound to active World '{other_wid}'; remove or stop it first")
                if other_world:
                    other_world['roster'] = [s for s in other_world.get('roster', []) if s.get('project_id') != pid]
                    self.save(other_world)

            backend = self._backend(world, spec)
            start_h = float((body.actuators or {}).get('start_height', 0.0))
            if backend == 'single_node':
                if world['roster'] and any(s['project_id'] != pid for s in world['roster']):
                    raise ValueError('World capacity exhausted')
                if world['status'] not in {'configured', 'stopped', 'interrupted'}:
                    raise ValueError('World is not bindable in its current state')
                resource = existing_res or resources.reserve(project, None)
                rid = resource['robot_instance_id']
                pose = normalize_spawn_pose(spawn, default_z=start_h) if spawn is not None else {'x': 0.0, 'y': 0.0, 'z': start_h, 'yaw': 0.0}
                slot = dict(robot_instance_id=rid, project_id=pid, project_name=project['name'],
                            run_id=reserved_run['id'] if reserved_run else None, spawn=pose)
                resource.update(world_instance_id=wid, shared_world=True, status='preparing')
                resources.save(resource)
                world.update(backend='single_node', roster=[slot],
                             world_configuration=dict(project.get('world_configuration') or {}))
                self.save(world)
                world = self.prepare(world, restart=True)
                if reserved_run is not None:
                    reserved_run.update(world_instance_id=wid, shared_world=True, world_generation=world['generation'])
                    self.projects.store.save_run(pid, reserved_run)
                return {'world': world, 'resource': resources.get(rid)}

            if project.get('world_configuration'):
                raise ValueError('Shared worlds do not support per-project scene configuration overrides')
            if len(world['roster']) >= self._capacity(world, spec):
                raise ValueError('World capacity exhausted')
            if world['status'] != 'ready' or world.get('health', {}).get('state') == 'unknown':
                raise ValueError('Start the existing World before adding a project')
            if spawn is not None:
                pose = normalize_spawn_pose(spawn, default_z=start_h)
            else:
                pose = pick_spawn_slots(self.hub, world['world'], world['robot_profile'], 1, world_instance_id=wid)[0]
            prev_res = dict(existing_res) if existing_res is not None else None
            resource = existing_res or resources.reserve(project, None)
            resource.update(world_instance_id=wid, shared_world=True)
            resources.save(resource)
            try:
                world = self.add_robot(resource, pose)
            except Exception:
                latest_world = self.get(wid)
                if not any(s.get('robot_instance_id') == resource['robot_instance_id'] for s in latest_world.get('roster') or []):
                    if prev_res is not None:
                        resources.save(prev_res)
                    else:
                        resources.save(dict(resource, world_instance_id=None, shared_world=False, status='allocated'))
                raise
            if reserved_run is not None:
                reserved_run.update(world_instance_id=wid, shared_world=True, world_generation=world['generation'])
                self.projects.store.save_run(pid, reserved_run)
                for s in world['roster']:
                    if s['robot_instance_id'] == resource['robot_instance_id']:
                        s['run_id'] = reserved_run['id']
                self.save(world)
            return {'world': world, 'resource': resources.get(resource['robot_instance_id'])}

    def _change_topology(self, world, **change):
        world['status'] = 'changing'
        self.save(world)
        try:
            self._quiesce(world)
            return self.hub.launcher.change_shared_world(world, **change)
        except ValueError:
            # Backend validation/rollback confirmed no structural commit.
            world['status'] = 'ready'
            self.save(world)
            raise
        except Exception:
            world.update(status='recovery_required', reason='Topology outcome unknown; inspect World receipt')
            self.save(world)
            raise

    def _sync_generation(self, world):
        for slot in world['roster']:
            run = self.projects.active_run(slot['project_id'])
            if run:
                run['world_generation'] = world['generation']
                self.projects.store.save_run(run['project_id'], run)
                if run.get('session_id'):
                    session = self.hub.store.get(run['session_id'])
                    session.world_generation = world['generation']
                    self.hub.store.save(session)

    def _quiesce(self, world):
        for slot in world['roster']:
            pid = slot['project_id']
            core = getattr(self.projects, 'brain_core', None)
            if core is not None:
                with core._lock:
                    core._invalidate_control(pid)
            run = self.projects.active_run(pid)
            if run and run.get('session_id'):
                result = self.hub.tasks.cancel(run['session_id'], reason='World topology transaction')
                if not result.get('ok'):
                    raise ValueError('Execution stop unconfirmed; World topology unchanged')
            client = self.hub.body_client(slot['robot_instance_id'])
            result = client.hold('world_topology') if client else {}
            if not result.get('stop_confirmed'):
                raise ValueError('Physical stop unconfirmed; World topology unchanged')

    def remove_robot(self, resource):
        with self.lock:
            wid = resource['world_instance_id']
            world = self.get(wid)
            if self.projects.active_run(resource['project_id']):
                raise ValueError('End the robot Run before removing its entity')
            rid = resource['robot_instance_id']
            if self._backend(world) == 'single_node':
                self.hub.launcher.stop('body:' + rid)
                self.hub._bodies.pop(rid, None)
                self.hub.launcher.nodes.pop(f'world:{wid}/{rid}', None)
                self.hub._worlds.pop(f'{wid}/{rid}', None)
                self.hub.launcher.stop('shared_world:' + wid)
                world.update(
                    roster=[r for r in world['roster'] if r['robot_instance_id'] != rid],
                    topology_revision=world.get('topology_revision', 1) + 1,
                    generation=world['generation'] + 1,
                    status='stopped',
                )
                self.save(world)
                self.projects.resources.save(dict(resource, status='removed', removed_at=time.time()))
                return world
            result = self._change_topology(world, remove=rid)
            world.update(roster=[r for r in world['roster'] if r['robot_instance_id'] != rid],
                         topology_revision=result['topology_revision'], generation=world['generation'] + 1, status='ready')
            self.save(world)
            self._sync_generation(world)
            self.hub.launcher.stop('body:' + rid)
            self.hub._bodies.pop(rid, None)
            self.projects.resources.save(dict(resource, status='removed', removed_at=time.time()))
            return world

    def configure(self, slots):
        """Freeze already allocated Runs; only explicit operator API calls reach here."""
        with self.lock, self.projects._lock:
            if not isinstance(slots, list) or len(slots) < 2:
                raise ValueError('Shared World needs at least two allocated Runs')
            projects, runs, roster = [], [], []
            for slot in slots:
                if set(slot) != {'project_id', 'spawn'}:
                    raise ValueError('Each slot needs project_id and explicit spawn')
                project = self.projects.store.get(slot['project_id'])
                run = self.projects.active_run(project['id'])
                if not run or run['status'] != 'reserved' or run.get('shared_world'):
                    raise ValueError('Allocate an unstarted Brain before composing the World')
                if project['mode'] != 'sim' or project['revision'] != run['project_revision']:
                    raise ValueError('Simulation Project revision changed; allocate a new Run')
                pose = slot['spawn']
                import math
                if set(pose) != {'x', 'y', 'z', 'yaw'} or any(type(v) not in (int, float) or not math.isfinite(v) for v in pose.values()):
                    raise ValueError('Specify finite x, y, z and yaw for each spawn')
                projects.append(project)
                runs.append(run)
                roster.append({'robot_instance_id': run['robot_instance_id'], 'project_id': project['id'],
                               'run_id': run['id'], 'project_name':project['name'], 'spawn': dict(pose)})
            if len({p['id'] for p in projects}) != len(projects):
                raise ValueError('A Project controls exactly one robot')
            if len({(p['world'], p['robot'], json.dumps(p['world_configuration'], sort_keys=True)) for p in projects}) != 1:
                raise ValueError('0.9.1 shared composition requires a common scene, robot profile and configuration')
            if projects[0]['world_configuration']:
                raise ValueError('Shared composition currently requires the registered scene revision')
            wid = 'world_' + uuid.uuid4().hex
            world = {'world_instance_id': wid, 'status': 'configured', 'generation': 1,
                     'world': projects[0]['world'], 'robot_profile': projects[0]['robot'],
                     'roster': roster, 'created_at': time.time(),
                     'source_revision':source_revision(self.hub.registry.world(projects[0]['world']))}
            self.save(world)
            for run in runs:
                if hasattr(self.projects, 'resources'):
                    self.projects.resources.bind_world(run['project_id'], wid)
                run.update(world_instance_id=wid, world_generation=world["generation"], shared_world=True)
                self.projects.store.save_run(run['project_id'], run)
            return world

    def prepare(self, world, *, restart=False):
        with self.lock:
            world = self.get(world['world_instance_id'])
            if world['status'] == 'ready':
                return world
            if world['status'] in {'interrupted', 'stopped'} and restart:
                world.update(status='configured', generation=world['generation'] + 1,
                             topology_revision=world.get('topology_revision', 1) + 1)
                self.save(world)
            if world['status'] != 'configured':
                raise ValueError('World is not startable; operator recovery is required')
            hub = self.hub
            spec = hub.registry.world(world['world'])
            body = hub.registry.body(world['robot_profile'])
            self._check_external_single_instance_guard(world['world_instance_id'], spec)
            if source_revision(spec) != world['source_revision']:
                raise ValueError('Scene inputs changed after World allocation; compose a new World')
            backend = self._backend(world, spec)
            if backend == 'single_node':
                if len(world['roster']) != 1:
                    raise ValueError('Bind one project to this single-node world before starting it')
                slot = world['roster'][0]
                rid = slot['robot_instance_id']
                pid = slot['project_id']
                project = self.projects.store.get(pid)
                cfg = dict(project.get('world_configuration') or {})
                world.update(status='preparing', backend='single_node', world_configuration=cfg)
                self.save(world)
                resources = getattr(self.projects, 'resources', None)
                try:
                    handle = hub.launcher.ensure_single_managed_world(
                        spec, body, world['world_instance_id'], rid, configuration=cfg
                    )
                    shared_spec = spec.model_copy(update={'name': world['world_instance_id']})
                    wh = hub.launcher.nodes[f"world:{world['world_instance_id']}/{rid}"]
                    runtime = hub.launcher.ensure_runtime(
                        body.model_copy(update={'name': rid}), 'sim', shared_spec, wh,
                        scene_profile=world['world'], robot_profile=world['robot_profile']
                    )
                    epoch = handle.meta['epoch']
                    world.update(
                        status='ready',
                        epoch=epoch,
                        receipt=handle.meta.get('configuration', {}),
                        health={
                            'state': 'healthy',
                            'reason': 'ok',
                            'observed_at': time.time(),
                            'process_alive': True,
                            'expected_epoch': epoch,
                            'observed_epoch': epoch,
                            'generation': world['generation'],
                            'topology_revision': world.get('topology_revision', 1),
                        },
                    )
                    self.save(world)
                    self._sync_generation(world)
                    if resources is not None:
                        resource = resources.get(rid)
                        resources.save(dict(resource, status='ready', runtime_epoch=runtime.meta.get('epoch')))
                    return world
                except Exception as error:
                    hub.launcher.stop('body:' + rid)
                    hub._bodies.pop(rid, None)
                    hub.launcher.nodes.pop(f"world:{world['world_instance_id']}/{rid}", None)
                    hub._worlds.pop(f"{world['world_instance_id']}/{rid}", None)
                    hub.launcher.stop('shared_world:' + world['world_instance_id'])
                    world.update(status='failed', reason=str(error))
                    self.save(world)
                    if resources is not None:
                        try:
                            resource = resources.get(rid)
                            resources.save(dict(resource, status='failed', reason=str(error)))
                        except (OSError, KeyError, ValueError):
                            pass
                    raise
            request = {'world_instance_id': world['world_instance_id'],
                       'topology_revision': world.get('topology_revision', 1),
                       'arena': str(Path(spec.assets_root) / spec.supports[body.name]),
                       'physics': dict(spec.physics), 'source_revision':world['source_revision'],
                       'body_profile': {'actuators': body.actuators, 'dir': body.dir,
                                        'sensors':[s.model_dump(mode='json') for s in body.sensors]},
                       'roster': [dict(r) for r in world['roster']]}
            world['status'] = 'preparing'
            self.save(world)
            try:
                handle = hub.launcher.ensure_shared_world(spec, body, request)
                shared_spec = spec.model_copy(update={'name': world['world_instance_id']})
                runtimes = []
                for slot in world['roster']:
                    rid = slot['robot_instance_id']
                    profile = body.model_copy(update={'name': rid})
                    wh = hub.launcher.nodes[f"world:{world['world_instance_id']}/{rid}"]
                    runtime = hub.launcher.ensure_runtime(profile, 'sim', shared_spec, wh, defer_prepare=True,
                                                          scene_profile=world['world'], robot_profile=world['robot_profile'])
                    runtimes.append(runtime)
                # Preparation needs every bus to spawn before the shared clock advances.
                # These are IO workers, not AI Agents or model calls.
                if runtimes:
                    with ThreadPoolExecutor(max_workers=len(runtimes)) as pool:
                        list(pool.map(hub.launcher._prepare_runtime, runtimes))
                epoch = handle.meta['epoch']
                world.update(
                    status='ready',
                    epoch=epoch,
                    receipt=handle.meta.get('configuration', {}),
                    health={
                        'state': 'healthy',
                        'reason': 'ok',
                        'observed_at': time.time(),
                        'process_alive': True,
                        'expected_epoch': epoch,
                        'observed_epoch': epoch,
                        'generation': world['generation'],
                        'topology_revision': world.get('topology_revision', 1),
                    },
                )
                self.save(world)
                self._sync_generation(world)
                resources = getattr(self.projects, 'resources', None)
                if resources is not None:
                    for slot, runtime in zip(world['roster'], runtimes, strict=True):
                        resource = resources.get(slot['robot_instance_id'])
                        resources.save(dict(resource, status='ready', runtime_epoch=runtime.meta.get('epoch')))
                return world
            except Exception as error:
                world.update(status='failed', reason=str(error))
                self.save(world)
                # Preserve uncertainty and let operator stop the entire World.
                raise

    def attach(self, run):
        # Run creation attaches metadata only. Starting/recovering physics and
        # attaching a Runtime belong to explicit resource lifecycle operations.
        world = self.for_run(run)
        if not world or world['status'] != 'ready':
            raise ValueError('Start the existing World before starting its Run')
        resource = self.projects.resources.for_project(run['project_id'])
        if (not resource or resource['status'] != 'ready'
                or resource['robot_instance_id'] != run['robot_instance_id']
                or resource['world_instance_id'] != world['world_instance_id']
                or not any(slot['robot_instance_id'] == run['robot_instance_id']
                           and slot['project_id'] == run['project_id'] for slot in world['roster'])):
            raise ValueError('Attach the allocated robot Runtime before starting its Run')
        p = run['snapshot']
        if p['sensors']:
            client = self.hub.world_client(world['world_instance_id'], run['robot_instance_id'])
            offered = set(client.sensors()) if client else set()
            bad = [sensor for sensor in p['sensors'] if sensor not in offered]
            if bad:
                raise ValueError(f"World does not publish sensor streams {bad}; it offers {sorted(offered)}")
        s, frozen = self.hub.store.new('operator', run['robot_instance_id'], world['world_instance_id'],
            sensors=p['sensors'], tools=[], epoch=world['epoch'], project_id=p['id'], run_id=run['id'],
            project_revision=run['project_revision'], mode='sim')
        s.robot_profile = p['robot']
        s.robot_instance_id = run['robot_instance_id']
        s.world_instance_id = world['world_instance_id']
        s.brain_instance_id = run['brain_instance_id']
        s.binding = f'{s.body}:sim:{s.world}'
        self.hub.store.save(s)
        for slot in world['roster']:
            if slot['robot_instance_id'] == run['robot_instance_id']:
                slot['run_id'] = run['id']
        self.save(world)
        return s.summary()

    def check_health(self, *, force: bool = False):
        """Observe child-process loss; never restart or reclaim a lost instance."""
        from .. import config
        failures = []
        invalidated = set()
        with self._health_lock:
            now = time.monotonic()
            if not force and now - self._last_health < config.NODE_PROBE_TIMEOUT:
                return []
            ready_worlds = []
            for path in self.root.glob('world_*.json'):
                world = json.loads(path.read_text())
                if world['status'] == 'ready':
                    ready_worlds.append(world)
            if not ready_worlds:
                return []
            self._last_health = now
            for world in ready_worlds:
                owner = self.hub.launcher.nodes.get('shared_world:' + world['world_instance_id'])
                # Process liveness and the physics thread health are separate facts.
                from ..platform.node_health import probe
                health = probe(owner.url + '/health' if owner else '', world.get('epoch'),
                               config.NODE_PROBE_TIMEOUT, alive=bool(owner and owner.alive()))
                health.update(generation=world['generation'], topology_revision=world.get('topology_revision', 1))
                healthy = health['state'] == 'healthy'
                unknown = health['state'] == 'unknown'
                with self.lock:
                    current = self.get(world['world_instance_id'])
                    if any(current.get(key) != world.get(key) for key in
                           ('status', 'generation', 'topology_revision', 'epoch')):
                        continue  # The probe predates a topology/restart transaction.
                    world = current
                    world['health'] = health
                    for slot in world['roster']:
                        runtime = self.hub.launcher.nodes.get('body:' + slot['robot_instance_id'])
                        if healthy and runtime and runtime.alive():
                            continue
                        if unknown and runtime and runtime.alive():
                            # Uncertain transport revokes motion, not resource identity.
                            # The matching instance can recover only by a fresh grant.
                            invalidated.add(slot['project_id'])
                            run = self.projects.active_run(slot['project_id'])
                            if run and run['id'] == slot['run_id'] and run['status'] == 'running':
                                self.hub.store.set_armed(run['session_id'], False)
                                task = self.hub.tasks.snapshot(run['session_id']).get('task') or {}
                                with self.hub._runs_lock:
                                    manual = self.hub._runs.get(run['session_id'])
                                if manual or task.get('status') in {'starting', 'running', 'updating', 'stopping'}:
                                    failures.append((run, 'World health unconfirmed; motion revoked'))
                            continue
                        reason = 'Shared World unavailable' if health['state'] == 'failed' else 'Robot Runtime unavailable'
                        resources = getattr(self.projects, 'resources', None)
                        if resources is not None:
                            resource = resources.get(slot['robot_instance_id'])
                            if resource['status'] not in {'removed', 'failed'}:
                                resources.save(dict(resource, status='failed', reason=reason))
                                invalidated.add(slot['project_id'])
                        run = self.projects.active_run(slot['project_id'])
                        if not run or run['id'] != slot['run_id'] or run['status'] != 'running':
                            continue
                        invalidated.add(slot['project_id'])
                        run.update(status='failed', reason=reason, ended_at=time.time())
                        self.projects.store.save_run(run['project_id'], run)
                        self.hub.store.set_armed(run['session_id'], False)
                        self.hub.store.set_status(run['session_id'], 'reconnect_required')
                        failures.append((run, reason))
                    if not healthy and not unknown:
                        world.update(status='failed', reason='Shared World unavailable', generation=world['generation']+1)
                    self.save(world)
        core = getattr(self.projects, 'brain_core', None)
        if core is not None:
            for pid in invalidated:
                with core._lock:
                    core._invalidate_control(pid)
        def stop_failed(item):
            run, reason = item
            sid = run['session_id']
            with self.hub._runs_lock:
                manual = self.hub._runs.get(sid)
                if manual:
                    manual.set()
                control = getattr(manual, 'control_token', None)
            return self.hub.tasks.cancel(sid, reason=reason, direct_stop=True, expected_runtime_control=control)
        if failures:
            with ThreadPoolExecutor(max_workers=len(failures)) as pool:
                list(pool.map(stop_failed, failures))
        return sorted(invalidated)

    def stop(self, wid):
        # Phase 1: commit 'stopping' under worlds.lock and release BEFORE any blocking
        # HTTP task cancellations or subprocess stops so unrelated worlds/watchdogs never stall.
        with self.lock:
            world = self.get(wid)
            roster = list(world.get('roster') or [])
            world.update(status='stopping')
            self.save(world)

        core = getattr(self.projects, 'brain_core', None)
        if core is not None:
            for slot in roster:
                with core._lock:
                    core._invalidate_control(slot['project_id'])

        def _stop_slot(slot):
            run = self.projects.active_run(slot['project_id'])
            if run and run['id'] != slot['run_id']:
                run = None
            result = None
            if run and run.get('session_id'):
                result = self.hub.tasks.cancel(run['session_id'], reason='Operator stopped shared World')
                self.hub.store.set_armed(run['session_id'], False)
                self.hub.store.set_status(run['session_id'], 'reconnect_required')
            if run:
                run.update(status='interrupted', reason='Shared World stopped by operator', ended_at=time.time())
                self.projects.store.save_run(run['project_id'], run)
            rid = slot['robot_instance_id']
            resources = getattr(self.projects, 'resources', None)
            if resources is not None:
                resources.save(dict(resources.get(rid), status='offline'))
            self.hub.launcher.stop('body:' + rid)
            self.hub._bodies.pop(rid, None)
            self.hub.launcher.nodes.pop(f'world:{wid}/{rid}', None)
            self.hub._worlds.pop(f'{wid}/{rid}', None)
            return result

        stops = []
        if len(roster) > 1:
            with ThreadPoolExecutor(max_workers=len(roster), thread_name_prefix='nerv-world-stop') as pool:
                stops = [r for r in pool.map(_stop_slot, roster) if r is not None]
        elif roster:
            res = _stop_slot(roster[0])
            if res is not None:
                stops.append(res)

        self.hub.launcher.stop('shared_world:' + wid)
        with self.lock:
            world = self.get(wid)
            world.update(status='stopped', generation=world['generation'] + 1)
            self.save(world)
            return {'ok': all(s.get('ok') for s in stops), 'world': world, 'stops': stops}

    def rebuild_single_world(self, wid, world_configuration, *, expected_epoch=None, current=lambda: True):
        """Reconfigure and rebuild a single-node World obeying the global lock ordering DAG."""
        from ..world.configuration import resolve_configuration
        with self.lock:
            if not current():
                raise ValueError('World change cancelled before application')
            world = self.get(wid)
            if expected_epoch is not None and world.get('epoch') != expected_epoch:
                raise ValueError('World instance changed')
            spec = self.hub.registry.world(world['world'])
            if self._backend(world, spec) != 'single_node':
                raise ValueError('Only single-node configurable worlds support live reconfiguration')
            values = resolve_configuration(spec.configuration, world_configuration or {})
            if len(world['roster']) != 1:
                raise ValueError('Single-node world has no bound project to reconfigure')
            slot = world['roster'][0]
            pid = slot['project_id']
            core = getattr(self.projects, 'brain_core', None)
            if core is not None:
                with core._lock:
                    core._invalidate_control(pid)
            self.stop(wid)
            active = self.projects.active_run(pid)
            if active:
                if active.get('session_id'):
                    self.hub.store.set_armed(active['session_id'], False)
                    self.hub.store.set_status(active['session_id'], 'reconnect_required')
                active.update(
                    status='interrupted',
                    reason='Single-node World rebuilt by operator',
                    ended_at=time.time(),
                )
                self.projects.store.save_run(pid, active)
            with self.projects._lock:
                project = self.projects.store.get(pid)
                self.projects.store.update(
                    pid,
                    {'expected_revision': project['revision'], 'world_configuration': values},
                )
            world = self.prepare(self.get(wid), restart=True)
            started = self.projects.create_run(pid, operator=True)
            return {
                'ok': True,
                'world': self.get(wid),
                'project': self.projects.get(pid),
                'run': started['run'],
                'session': started['session'],
            }

    def delete_world(self, wid):
        with self.lock:
            world = self.get(wid)
            if world['status'] in {'preparing', 'ready', 'changing', 'stopping'}:
                raise ValueError('Stop the active World before deleting it')
            owner = self.hub.launcher.nodes.get('shared_world:' + wid)
            if owner and owner.alive():
                raise ValueError('Stop the active World process before deleting it')
            for slot in world.get('roster') or []:
                run = self.projects.active_run(slot['project_id'])
                if run and run.get('world_instance_id') == wid:
                    raise ValueError('End active runs in this World before deleting it')
            resources = getattr(self.projects, 'resources', None)
            if resources is not None:
                for resource in resources.list():
                    if resource.get('world_instance_id') == wid and resource.get('status') != 'removed':
                        resources.save(dict(resource, status='removed', removed_at=time.time()))
            (self.root / (_id(wid) + '.json')).unlink()
            return {'ok': True, 'deleted': wid}
