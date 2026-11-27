"""Pure-Python spawn preset resolver for simulation worlds.

Reads world descriptors, robot actuator heights, and scene layout modules
without importing any physics or rendering engine.
"""
from __future__ import annotations

import importlib.util
import math
import os
from pathlib import Path
from typing import Any

_MANIFEST_CACHE: dict[str, Any] = {}


def _is_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def normalize_spawn_pose(spawn: dict, default_z: float = 0.0) -> dict[str, float]:
    """Accept either {x, y, z, yaw} or {pos: [x, y, z], yaw_rad: yaw}."""
    if not isinstance(spawn, dict):
        raise ValueError("Spawn pose must be an object")
    if set(spawn) == {"x", "y", "z", "yaw"}:
        if any(not _is_finite_number(v) for v in spawn.values()):
            raise ValueError("Spawn coordinates must be finite numbers")
        return {
            "x": float(spawn["x"]),
            "y": float(spawn["y"]),
            "z": float(spawn["z"]),
            "yaw": float(spawn["yaw"]),
        }
    if "pos" in spawn and set(spawn) <= {"pos", "yaw_rad", "yaw"}:
        pos = spawn["pos"]
        if not isinstance(pos, (list, tuple)) or len(pos) != 3 or any(not _is_finite_number(v) for v in pos):
            raise ValueError("Spawn pos must contain three finite numbers")
        raw_yaw = spawn.get("yaw_rad", spawn.get("yaw", 0.0))
        if not _is_finite_number(raw_yaw):
            raise ValueError("Spawn yaw must be a finite number")
        z = float(pos[2]) if float(pos[2]) != 0.0 else float(default_z)
        return {"x": float(pos[0]), "y": float(pos[1]), "z": z, "yaw": float(raw_yaw)}
    raise ValueError("Specify finite x, y, z and yaw (or pos and yaw_rad) for spawn")


def _load_layout_module(assets_root: str, scene: str) -> Any | None:
    if not assets_root or not scene:
        return None
    manifest_path = str((Path(assets_root) / "scenes" / "manifest.py").resolve())
    if not os.path.isfile(manifest_path):
        return None
    mod = _MANIFEST_CACHE.get(manifest_path)
    if mod is None:
        spec = importlib.util.spec_from_file_location("nerv_platform_scene_manifest", manifest_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _MANIFEST_CACHE[manifest_path] = mod
    try:
        return mod.load_layout(scene)
    except (KeyError, FileNotFoundError, OSError):
        return None


def _point_clears_furniture(layout: Any, x: float, y: float, margin: float = 0.45) -> bool:
    furniture = getattr(layout, "FURNITURE", None)
    if not isinstance(furniture, (list, tuple)):
        return True
    for item in furniture:
        if not isinstance(item, dict):
            continue
        pos = item.get("pos")
        size = item.get("size")
        if not (isinstance(pos, (list, tuple)) and len(pos) >= 3 and isinstance(size, (list, tuple)) and len(size) >= 2):
            continue
        if not all(_is_finite_number(v) for v in (*pos[:3], *size[:2])):
            continue
        # Only consider ground-level obstacles that intersect robot foot/body height.
        if float(pos[2]) > 2.0:
            continue
        hx = abs(float(size[0])) * 0.5 + margin
        hy = abs(float(size[1])) * 0.5 + margin
        if abs(x - float(pos[0])) <= hx and abs(y - float(pos[1])) <= hy:
            return False
    return True


def _roster_xy(world_record: dict | None) -> list[tuple[float, float]]:
    if not isinstance(world_record, dict):
        return []
    points: list[tuple[float, float]] = []
    for slot in world_record.get("roster") or []:
        pose = slot.get("spawn") if isinstance(slot, dict) else None
        if not isinstance(pose, dict):
            continue
        if _is_finite_number(pose.get("x")) and _is_finite_number(pose.get("y")):
            points.append((float(pose["x"]), float(pose["y"])))
        elif isinstance(pose.get("pos"), (list, tuple)) and len(pose["pos"]) >= 2:
            px, py = pose["pos"][0], pose["pos"][1]
            if _is_finite_number(px) and _is_finite_number(py):
                points.append((float(px), float(py)))
    return points


def _too_close(x: float, y: float, existing: list[tuple[float, float]], spacing: float) -> bool:
    return any(math.hypot(x - ox, y - oy) < spacing for ox, oy in existing)


def resolve_spawns(
    hub: Any,
    scene: str,
    robot: str = "",
    *,
    world_instance_id: str | None = None,
    min_spacing_m: float = 1.0,
) -> dict:
    """Resolve collision-ranked spawn presets for a scene without importing any physics engine."""
    if robot:
        body_spec = hub.registry.body(robot)
        start_height = float((body_spec.actuators or {}).get("start_height", 0.0))
    else:
        start_height = 0.0

    if scene == "real-world":
        return {"world": "real-world", "robot": robot, "presets": []}

    world_spec = hub.registry.world(scene)
    spawn_cfg = dict(world_spec.spawn or {})
    presets: list[dict] = []
    chosen_xy: list[tuple[float, float]] = []

    def _add(pid: str, label: str, x: float, y: float, z: float, yaw: float) -> None:
        presets.append({
            "id": pid,
            "label": label,
            "spawn": {"pos": [round(float(x), 4), round(float(y), 4), round(float(z), 4)], "yaw_rad": round(float(yaw), 6)},
            "occupied": False,
        })
        chosen_xy.append((float(x), float(y)))

    if isinstance(spawn_cfg.get("presets"), list):
        for idx, item in enumerate(spawn_cfg["presets"]):
            if not isinstance(item, dict):
                continue
            pose = normalize_spawn_pose(item.get("spawn", item), default_z=start_height)
            _add(
                str(item.get("id") or f"preset_{idx + 1}"),
                str(item.get("label") or f"Preset {idx + 1}"),
                pose["x"], pose["y"], pose["z"], pose["yaw"],
            )

    if spawn_cfg.get("source") == "layout":
        layout_scene = str(spawn_cfg.get("scene") or world_spec.name)
        layout = _load_layout_module(world_spec.assets_root, layout_scene)
        if layout is not None:
            home_xy = getattr(layout, "ROBOT_HOME_XY", None)
            home_yaw = float(getattr(layout, "ROBOT_HOME_YAW", 0.0))
            start_xy = getattr(layout, "START_POS_XY", None)
            start_yaw = float(getattr(layout, "START_YAW", 0.0))

            named: list[tuple[str, str, Any, float]] = []
            if str(spawn_cfg.get("point") or "") == "home":
                named = [("home", "Home", home_xy, home_yaw), ("start", "Entrance", start_xy, start_yaw)]
            else:
                named = [("start", "Entrance", start_xy, start_yaw), ("home", "Home", home_xy, home_yaw)]
            for pid, label, xy, yaw in named:
                if isinstance(xy, (list, tuple)) and len(xy) >= 2 and _is_finite_number(xy[0]) and _is_finite_number(xy[1]):
                    px, py = float(xy[0]), float(xy[1])
                    if not _too_close(px, py, chosen_xy, 0.25):
                        _add(pid, label, px, py, start_height, yaw)

            rooms = getattr(layout, "ROOMS", None)
            if isinstance(rooms, dict):
                added_rooms = 0
                for room_key, room in rooms.items():
                    if added_rooms >= 6:
                        break
                    if not isinstance(room, dict) or room.get("floor", 0) != 0:
                        continue
                    if str(room_key).startswith("stair"):
                        continue
                    rect = room.get("rect")
                    if not (isinstance(rect, (list, tuple)) and len(rect) == 4 and all(_is_finite_number(v) for v in rect)):
                        continue
                    x0, y0, x1, y1 = (float(v) for v in rect)
                    if (x1 - x0) < 2.0 or (y1 - y0) < 2.0:
                        continue
                    cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
                    if _too_close(cx, cy, chosen_xy, max(1.2, min_spacing_m)):
                        continue
                    if not _point_clears_furniture(layout, cx, cy):
                        continue
                    label = str(room.get("label") or room_key)
                    _add(f"room:{room_key}", label, cx, cy, start_height, 0.0)
                    added_rooms += 1

    elif isinstance(spawn_cfg.get("by_body"), dict) and robot and isinstance(spawn_cfg["by_body"].get(robot), dict):
        body_spawn = spawn_cfg["by_body"][robot]
        pose_keys = {k: body_spawn[k] for k in ("pos", "yaw_rad", "yaw", "x", "y", "z") if k in body_spawn}
        if pose_keys:
            pose = normalize_spawn_pose(pose_keys, default_z=start_height)
            _add("default", "Default start", pose["x"], pose["y"], pose["z"], pose["yaw"])
    elif "pos" in spawn_cfg:
        pose_keys = {k: spawn_cfg[k] for k in ("pos", "yaw_rad", "yaw") if k in spawn_cfg}
        pose = normalize_spawn_pose(pose_keys, default_z=start_height)
        _add("default", "Default start", pose["x"], pose["y"], pose["z"], pose["yaw"])
    elif _is_finite_number(spawn_cfg.get("x")) and _is_finite_number(spawn_cfg.get("y")):
        raw_z = spawn_cfg.get("z")
        z = float(raw_z) if _is_finite_number(raw_z) and float(raw_z) != 0.0 else start_height
        raw_yaw = spawn_cfg.get("yaw", spawn_cfg.get("yaw_rad", 0.0))
        yaw = float(raw_yaw) if _is_finite_number(raw_yaw) else 0.0
        _add("default", "Default start", float(spawn_cfg["x"]), float(spawn_cfg["y"]), z, yaw)

    if not presets:
        _add("default", "Default start", 0.0, 0.0, start_height, 0.0)

    occupied_points: list[tuple[float, float]] = []
    if world_instance_id:
        projects = getattr(hub, "project_service", None)
        if projects is None or getattr(projects, "worlds", None) is None:
            raise KeyError(world_instance_id)
        try:
            world_record = projects.worlds.get(world_instance_id)
        except FileNotFoundError as error:
            raise KeyError(world_instance_id) from error
        occupied_points = _roster_xy(world_record)

    for preset in presets:
        px, py = preset["spawn"]["pos"][0], preset["spawn"]["pos"][1]
        preset["occupied"] = _too_close(px, py, occupied_points, min_spacing_m)

    presets.sort(key=lambda item: bool(item["occupied"]))
    return {"world": scene, "robot": robot, "presets": presets}


def pick_spawn_slots(
    hub: Any,
    scene: str,
    robot: str,
    count: int,
    *,
    world_instance_id: str | None = None,
    min_spacing_m: float = 1.1,
) -> list[dict[str, float]]:
    """Select `count` non-overlapping {x, y, z, yaw} spawn slots for a World."""
    if count < 1:
        raise ValueError("Spawn slot count must be positive")
    resolved = resolve_spawns(hub, scene, robot, world_instance_id=world_instance_id, min_spacing_m=min_spacing_m)
    occupied: list[tuple[float, float]] = []
    if world_instance_id:
        projects = getattr(hub, "project_service", None)
        if projects is not None and getattr(projects, "worlds", None) is not None:
            try:
                occupied = _roster_xy(projects.worlds.get(world_instance_id))
            except (KeyError, FileNotFoundError, OSError, ValueError):
                occupied = []

    slots: list[dict[str, float]] = []
    for preset in resolved["presets"]:
        if preset["occupied"]:
            continue
        pose = normalize_spawn_pose(preset["spawn"])
        if _too_close(pose["x"], pose["y"], occupied, min_spacing_m):
            continue
        slots.append(pose)
        occupied.append((pose["x"], pose["y"]))
        if len(slots) >= count:
            return slots

    # If the scene declares fewer presets than requested slots, synthesize spaced offsets around the anchor.
    anchor = (
        slots[0]
        if slots
        else (normalize_spawn_pose(resolved["presets"][0]["spawn"]) if resolved["presets"] else {"x": 0.0, "y": 0.0, "z": 0.0, "yaw": 0.0})
    )
    step = max(1.2, min_spacing_m + 0.1)
    ring = 1
    while len(slots) < count and ring <= 8:
        for dx in range(-ring, ring + 1):
            for dy in range(-ring, ring + 1):
                if max(abs(dx), abs(dy)) != ring:
                    continue
                cx = round(anchor["x"] + dx * step, 4)
                cy = round(anchor["y"] + dy * step, 4)
                if _too_close(cx, cy, occupied, min_spacing_m):
                    continue
                slots.append({"x": cx, "y": cy, "z": anchor["z"], "yaw": anchor["yaw"]})
                occupied.append((cx, cy))
                if len(slots) >= count:
                    return slots
        ring += 1
    return slots
