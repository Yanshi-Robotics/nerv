"""Host arbitration for simulation-only world control; no world-specific properties."""
import uuid

from jsonschema import validate

from ..world.configuration import resolve_configuration
from .hub import resolve_world_spec
from .registry.schema import world_is_single_node


class WorldControls:
    def __init__(self, hub):
        self.hub = hub

    def _binding(self, sid):
        session = self.hub.store.get(sid)
        if session.mode != "sim" or not session.world:
            raise ValueError("World control is available only in simulation")
        if error := self.hub._control_error(session):
            raise ValueError(error["message"])
        world = self.hub.world_client(session.world, session.body)
        if world is None:
            raise ValueError("World unavailable")
        return session, world

    def _is_multi_robot_shared_world(self, session, spec) -> bool:
        world_instance_id = getattr(session, "world_instance_id", "")
        if not world_instance_id or session.world != world_instance_id:
            return False
        world_instance = None
        projects = getattr(self.hub, "project_service", None)
        if projects is not None and getattr(projects, "worlds", None) is not None:
            try:
                world_instance = projects.worlds.get(world_instance_id)
            except (KeyError, ValueError, OSError):
                world_instance = None
        single_node = world_is_single_node(spec) if hasattr(spec, "kind") else bool(getattr(spec, "single_node", False))
        uses_builtin_shared = not getattr(spec, "command", None) and not single_node
        if uses_builtin_shared:
            return True
        if isinstance(world_instance, dict):
            policy_max = (world_instance.get("topology_policy") or {}).get("max_robots")
            if isinstance(policy_max, int) and policy_max > 1:
                return True
            if len(world_instance.get("roster") or []) > 1:
                return True
        spec_max = getattr(spec, "max_robots", None)
        return isinstance(spec_max, int) and spec_max > 1

    def capabilities(self, sid):
        session, world = self._binding(sid)
        descriptor = world.control_get()
        spec = resolve_world_spec(self.hub, session.world)
        if spec is None:
            raise ValueError(f"Unknown world {session.world!r}")
        commands = list(descriptor.get("commands") or [])
        if self._is_multi_robot_shared_world(session, spec):
            commands = [cmd for cmd in commands if cmd.get("name") != "reset"]
        config = spec.configuration
        descriptor["configuration"] = config.get("schema", {})
        if config.get("schema", {}).get("properties"):
            commands.append({"name": "rebuild", "description":
                "End this instance and create a new one with these properties; old tasks are cancelled.",
                "parameters": config["schema"], "effect": "rebuild"})
        descriptor["commands"] = commands
        return descriptor

    def invoke(self, sid, name, arguments, *, instance_id=None, revision=None, current=lambda: True):
        session = self.hub.store.get(sid)
        if getattr(session, "project_id", ""):
            from .project_api import services
            projects, _gateway = services(self.hub)
            # Consistent Project -> node lock ordering also used by run start/end.
            with projects._lock:
                outcome = self._invoke(sid, name, arguments, instance_id=instance_id, revision=revision, current=current)
            if isinstance(outcome, tuple) and len(outcome) == 4 and outcome[0] == "_rebuild_single_world":
                _, wid, values, old_epoch = outcome
                # Lock DAG: release projects._lock and hub._node_lock before entering worlds.lock.
                rebuilt = projects.worlds.rebuild_single_world(
                    wid,
                    values,
                    expected_epoch=old_epoch if instance_id is not None else None,
                    current=current,
                )
                result = {
                    "ok": True,
                    "message": "New instance created in standby",
                    "session": rebuilt["session"],
                    "run": rebuilt["run"],
                    "world": rebuilt["world"],
                }
                self.hub.store.memory(sid).append("world_control_result", {"name": name, **result})
                self.hub.store.memory(sid).append("robot_activity", {"instance_id": old_epoch,
                    "task_id": None, "version": None, "source": "host", "type": "world_control",
                    "text": result["message"], "ok": True})
                return result
            return outcome
        return self._invoke(sid, name, arguments, instance_id=instance_id, revision=revision, current=current)

    def _invoke(self, sid, name, arguments, *, instance_id=None, revision=None, current=lambda: True):
        session, world = self._binding(sid)
        with self.hub._node_lock:
            if not current():
                raise ValueError("Agent decision superseded")
            descriptor = self.capabilities(sid)
            if instance_id is not None and instance_id != session.epoch:
                raise ValueError("World instance changed")
            if revision is not None and revision != descriptor["revision"]:
                raise ValueError("World revision changed")
            command = next((c for c in descriptor["commands"] if c["name"] == name), None)
            if command is None:
                raise ValueError("World does not declare this operation")
            rebuild_values = None
            if name == "rebuild":
                spec = resolve_world_spec(self.hub, session.world)
                if spec is None:
                    raise ValueError(f"Unknown world {session.world!r}")
                rebuild_values = resolve_configuration(spec.configuration, arguments)
            else:
                validate(arguments, command["parameters"])
            self.hub.tasks.cancel(sid, reason="World intervention", strict=True)
            self.hub.store.set_armed(sid, False)
            robot = self.hub.body_client(session.body)
            robot.set_config("armed", "false")
            self.hub.store.memory(sid).append("world_control_requested", {
                "instance_id": session.epoch, "name": name, "arguments": arguments})
            if not current():
                raise ValueError("World change cancelled before application")
            if name == "rebuild":
                values = rebuild_values
                if getattr(session, "project_id", ""):
                    if getattr(session, "world_instance_id", ""):
                        return ("_rebuild_single_world", session.world_instance_id, values, session.epoch)
                    from .project_api import services
                    projects, gateway = services(self.hub)
                    gateway.set_control(session.project_id, accepting=False, owner_id=None)
                    created = projects.rebuild(session.project_id, values)["session"]
                else:
                    handle = self.hub.launcher.nodes[f"body:{session.body}"]
                    self.hub.stop_simulation(handle.name, session.world, handle.meta["epoch"], sid)
                    created = self.hub.new_session(session.brain, session.body, session.world,
                        session.sensors, session.agent_tools, "sim", values, operator_workspace=session.brain == "operator")
                result = {"ok": True, "message": "New instance created in standby", "session": created}
            else:
                result = world.control_post({"instance_id": session.epoch,
                    "revision": descriptor["revision"], "request_id": uuid.uuid4().hex,
                    "command": name, "arguments": arguments})
            self.hub.store.memory(sid).append("world_control_result", {"name": name, **result})
            self.hub.store.memory(sid).append("robot_activity", {"instance_id": session.epoch,
                "task_id": None, "version": None, "source": "host", "type": "world_control",
                "text": result.get("message", "World change finished"), "ok": result.get("ok")})
            return result
