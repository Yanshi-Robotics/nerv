"""Built-in tabletop-workbench arena generator reading pure-data JSON + meshes from assets_root.

Allows the ``tabletop-workbench`` World Pack to remain 100% data-only (zero ``.py`` files)
while preserving full 4-preset switching, 5 swappable rigid/compliant props, 3 bench sizes,
and live ``move_prop`` / ``randomize_props`` bounds.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET

IDENTIFIER = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
DISK_COLORS = [
    (0.65, 0.25, 0.7, 1),
    (0.25, 0.45, 0.9, 1),
    (0.2, 0.7, 0.6, 1),
    (0.95, 0.65, 0.2, 1),
    (0.9, 0.3, 0.3, 1),
]


def _vec(values):
    return " ".join(f"{float(v):.9g}" for v in values)


def _element(parent, tag, **attributes):
    return ET.SubElement(
        parent,
        tag,
        {k: _vec(v) if isinstance(v, (list, tuple)) else str(v) for k, v in attributes.items()},
    )


def _camera_axes(position, target, up):
    import numpy as np

    z = np.asarray(position, float) - np.asarray(target, float)
    z /= np.linalg.norm(z)
    x = np.cross(np.asarray(up, float), z)
    if np.linalg.norm(x) < 1e-8:
        raise ValueError("camera up vector is parallel to viewing direction")
    x /= np.linalg.norm(x)
    y = np.cross(z, x)
    return [*x, *y]


def _locate_data_files(assets_root: Path) -> tuple[Path, Path]:
    root = Path(assets_root).resolve()
    candidates = [
        (root / "config.json", root / "objects.json"),
        (root / "scenes" / "tabletop_workbench" / "config.json", root / "scenes" / "tabletop_workbench" / "objects.json"),
    ]
    for cfg_path, cat_path in candidates:
        if cfg_path.is_file() and cat_path.is_file():
            return cfg_path, cat_path
    raise FileNotFoundError(f"tabletop-workbench data files (config.json, objects.json) not found under {root}")


def read_configuration(config_path: Path, catalog_path: Path):
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    objects = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    if cfg.get("schema_version") != 2:
        raise ValueError("unsupported workbench configuration schema")
    if not cfg.get("robots"):
        raise ValueError("workbench configuration must declare at least one robot profile")
    for key, obj in objects.items():
        if not IDENTIFIER.fullmatch(key):
            raise ValueError(f"invalid object identifier: {key}")
        if obj["kind"] not in ("box", "cylinder", "flex_volume", "flex_sheet", "mesh"):
            raise ValueError(f"unsupported object kind: {obj['kind']}")
        for value in [*obj["size_m"], obj["mass_kg"]]:
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{key}: sizes and mass must be finite positive numbers")
        if obj["kind"].startswith("flex_"):
            dim = 3 if obj["kind"] == "flex_volume" else 2
            if len(obj["grid"]) != 3 or any(int(n) != n or n < 2 for n in obj["grid"][:dim]):
                raise ValueError(f"{key}: invalid flex grid")
            if not 0 <= obj["poisson"] < 0.5 or obj["young_pa"] <= 0:
                raise ValueError(f"{key}: invalid elasticity")
            if dim == 2 and obj["grid"][2] != 1:
                raise ValueError(f"{key}: sheet grid must have one layer")
        if obj["kind"] == "mesh":
            mesh = Path(obj["mesh_file"]).expanduser()
            obj["mesh_file"] = str((Path(catalog_path).resolve().parent / mesh).resolve())
    return cfg, objects


def resolve_robot(cfg, body=None):
    robots = cfg["robots"]
    body_name = body or cfg["default_robot"]
    if body_name not in robots:
        raise ValueError(f"unknown robot profile {body_name!r}; supported: {sorted(robots)}")
    return body_name, robots[body_name]


def resolve_table(cfg, robot_spec, table_size=None):
    sizes = cfg.get("table_sizes") or {}
    size_key = table_size or robot_spec.get("default_table_size") or cfg.get("default_table_size", "compact")
    if size_key not in sizes:
        raise ValueError(f"unknown table_size {size_key!r}; supported: {sorted(sizes)}")
    merged = {
        **cfg["table"],
        **{k: v for k, v in sizes[size_key].items() if k in ("center_xy", "size_xy", "height_m", "thickness_m", "leg_width_m", "rgba")},
        **(robot_spec.get("table_override") or {}),
    }
    return size_key, merged


def _transform_xy(xy, robot_spec):
    scale = float(robot_spec.get("workspace_scale", 1.0))
    ox, oy = robot_spec.get("workspace_offset_xy", [0.0, 0.0])
    return [float(xy[0]) * scale + float(ox), float(xy[1]) * scale + float(oy)]


def compute_prop_bounds(table_spec, robot_spec):
    cx, cy = table_spec["center_xy"]
    sx, sy = table_spec["size_xy"]
    margin = 0.06
    rx = float(robot_spec["position_xy"][0])
    base_clear = float(robot_spec.get("base_clearance_x_m", 0.10))
    x_min = max(cx - sx / 2 + margin, rx + base_clear)
    x_max = cx + sx / 2 - margin
    y_min = cy - sy / 2 + margin
    y_max = cy + sy / 2 - margin
    return {
        "x_m": [round(x_min, 4), round(x_max, 4)],
        "y_m": [round(y_min, 4), round(y_max, 4)],
        "min_spacing_m": 0.06,
    }


def _add_basket(world, basket, spec, surface):
    x, y = basket["xy"]
    sx, sy = spec["inner_size_xy"]
    h = spec["height_m"]
    w = spec["wall_m"]
    body = _element(world, "body", name=basket["id"], pos=[x, y, surface])
    walls = [
        ("bottom", [0, 0, w / 2], [sx / 2 + w, sy / 2 + w, w / 2]),
        ("left", [-sx / 2 - w / 2, 0, h / 2], [w / 2, sy / 2 + w, h / 2]),
        ("right", [sx / 2 + w / 2, 0, h / 2], [w / 2, sy / 2 + w, h / 2]),
        ("back", [0, -sy / 2 - w / 2, h / 2], [sx / 2, w / 2, h / 2]),
        ("front", [0, sy / 2 + w / 2, h / 2], [sx / 2, w / 2, h / 2]),
    ]
    for name, pos, size in walls:
        _element(
            body,
            "geom",
            name=f"{basket['id']}_{name}",
            type="box",
            pos=pos,
            size=size,
            rgba=basket["rgba"],
        )
    return {**basket, "inner_size_xy": [sx, sy], "bottom_z": surface + w, "rim_z": surface + h}


def _add_object(world, asset, slot, spec, cfg, output):
    name = slot["id"]
    sx, sy, sz = spec["size_m"]
    radius = spec.get("radius_m", 0)
    z = cfg["table"]["height_m"] + sz / 2 + radius + cfg["validation"]["surface_tolerance_m"]
    common = {"name": name, "pos": [*slot["xy"], z]}
    contact = {
        "friction": cfg["physics"]["object_friction"],
        "solref": cfg["physics"]["contact_solref"],
    }
    kind = spec["kind"]
    if kind.startswith("flex_"):
        grid = spec["grid"]
        dim = 3 if kind == "flex_volume" else 2
        spacing = [s / (n - 1) if n > 1 else sz for s, n in zip(spec["size_m"], grid)]
        if dim == 2:
            spacing[2] = max(spacing[:2])
        flex = _element(
            world,
            "flexcomp",
            **common,
            type="grid",
            dim=dim,
            count=grid,
            spacing=spacing,
            mass=spec["mass_kg"],
            radius=radius,
            rgba=spec["rgba"],
        )
        _element(
            flex,
            "elasticity",
            young=spec["young_pa"],
            poisson=spec["poisson"],
            damping=spec["elastic_damping_s"],
            **({"thickness": sz} if dim == 2 else {}),
        )
        _element(flex, "contact", selfcollide=spec["self_collision"], **contact)
    else:
        body = _element(world, "body", **common)
        _element(body, "freejoint", name=f"{name}_free")
        kwargs = {
            "type": kind,
            "size": [sx / 2, sy / 2, sz / 2] if kind == "box" else [sx / 2, sz / 2],
        }
        if kind == "mesh":
            meshfile = Path(spec["mesh_file"]).expanduser().resolve()
            if not meshfile.is_file():
                raise ValueError(f"object mesh missing: {meshfile}")
            _element(
                asset,
                "mesh",
                name=f"{name}_mesh",
                file=os.path.relpath(meshfile, output.parent),
                scale=spec.get("mesh_scale", [1, 1, 1]),
            )
            kwargs = {"type": "mesh", "mesh": f"{name}_mesh"}
        _element(
            body,
            "geom",
            name=f"{name}_geom",
            mass=spec["mass_kg"],
            rgba=spec["rgba"],
            **contact,
            **kwargs,
        )
    return {
        **slot,
        "kind": kind,
        "label": spec["label"],
        "size_m": spec["size_m"],
        "mass_kg": spec["mass_kg"],
        "flex": name if kind.startswith("flex_") else None,
        "body": None if kind.startswith("flex_") else name,
        "material_note": spec.get("note", "Rigid collision approximation."),
    }


def _add_hanoi(world, asset, spec, surface):
    base_h = spec["base_height_m"]
    peg_h = spec["peg_height_m"]
    h = spec["disk_height_m"]
    for i, xy in enumerate(spec["peg_xy"]):
        _element(
            world,
            "geom",
            name=f"peg_base_{i}",
            type="cylinder",
            pos=[*xy, surface + base_h / 2],
            size=[max(spec["disk_radii_m"]) + spec["peg_radius_m"], base_h / 2],
            rgba=[0.55, 0.4, 0.25, 1],
        )
        _element(
            world,
            "geom",
            name=f"peg_{i}",
            type="cylinder",
            pos=[*xy, surface + base_h + peg_h / 2],
            size=[spec["peg_radius_m"], peg_h / 2],
            rgba=[0.85, 0.85, 0.8, 1],
        )
    disks = []
    count = spec["segments"]
    inner = spec["hole_radius_m"]
    if inner <= spec["peg_radius_m"] or count < 8:
        raise ValueError("disk hole must clear peg; ring needs >=8 sectors")
    for i, r in enumerate(spec["disk_radii_m"]):
        if r <= inner:
            raise ValueError("disk radius must exceed hole radius")
        name = f"disk_{i}"
        body = _element(
            world,
            "body",
            name=name,
            pos=[*spec["peg_xy"][spec["source_peg"]], surface + base_h + (i + 0.5) * h],
        )
        _element(body, "freejoint", name=f"{name}_free")
        for k in range(count):
            angles = [2 * math.pi * k / count, 2 * math.pi * (k + 1) / count]
            points = [
                [rad * math.cos(a), rad * math.sin(a), z]
                for z in (-h / 2, h / 2)
                for rad in (inner, r)
                for a in angles
            ]
            mesh = f"{name}_sector_{k}"
            _element(asset, "mesh", name=mesh, vertex=[v for p in points for v in p])
            _element(
                body,
                "geom",
                name=mesh,
                type="mesh",
                mesh=mesh,
                mass=spec["mass_kg"] / count,
                rgba=DISK_COLORS[i % len(DISK_COLORS)],
            )
        disks.append({"body": name, "radius_m": r, "height_m": h})
    return {
        **spec,
        "disks": disks,
        "base_z": surface + base_h,
        "minimum_symbolic_moves": 2 ** len(disks) - 1,
    }


def build(preset, output, *, assets_root, replacements=None, body=None, table_size=None):
    root = Path(assets_root).resolve()
    cfg_path, cat_path = _locate_data_files(root)
    cfg, objects = read_configuration(cfg_path, cat_path)
    if preset not in cfg["presets"]:
        raise ValueError(f"unknown preset {preset!r}")
    body_name, robot_spec = resolve_robot(cfg, body)
    size_key, table = resolve_table(cfg, robot_spec, table_size)
    scene = copy.deepcopy(cfg["presets"][preset])
    replacements = dict(replacements or {})
    slots = {obj["id"] for obj in scene["objects"]}
    if set(replacements) - slots:
        raise ValueError(f"unknown object slots: {set(replacements) - slots}")
    for obj in scene["objects"]:
        obj["type"] = replacements.get(obj["id"], obj["type"])
        if obj["type"] not in objects:
            raise ValueError(f"unknown object {obj['type']!r}")
        obj["xy"] = _transform_xy(obj["xy"], robot_spec)
    for basket in scene["baskets"]:
        basket["xy"] = _transform_xy(basket["xy"], robot_spec)

    out = Path(output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    robot_path = (root / robot_spec["model"]).resolve()
    if not robot_path.is_relative_to(root) or not robot_path.is_file():
        raise ValueError(f"robot model missing or escapes assets_root: {robot_spec['model']}")
    robot = ET.parse(robot_path).getroot()
    model = ET.Element("mujoco", model=f"{cfg.get('world_name', 'tabletop-workbench')}-{preset}")
    compiler = copy.deepcopy(robot.find("compiler"))
    compiler.set(
        "meshdir",
        os.path.relpath(robot_path.parent / compiler.get("meshdir", "assets"), out.parent),
    )
    model.append(compiler)
    physics = cfg["physics"]
    _element(
        model,
        "option",
        timestep=physics["timestep_s"],
        gravity=physics["gravity"],
        integrator=physics["integrator"],
        iterations=physics["iterations"],
    )
    for child in robot:
        if child.tag in ("default", "asset", "contact", "equality", "actuator", "sensor"):
            model.append(copy.deepcopy(child))
    asset = model.find("asset")
    if asset is None:
        asset = ET.SubElement(model, "asset")
    _element(
        asset,
        "texture",
        name="bench_grid",
        type="2d",
        builtin="checker",
        rgb1=[0.19, 0.22, 0.27],
        rgb2=[0.23, 0.26, 0.31],
        width=256,
        height=256,
    )
    _element(asset, "material", name="floor_material", texture="bench_grid", texrepeat=[4, 4])
    world = ET.SubElement(model, "worldbody")
    surface = table["height_m"]
    for child in robot.find("worldbody"):
        c = copy.deepcopy(child)
        if c.tag == "body" and c.get("name") == robot_spec["base_body"]:
            c.set("pos", _vec([*robot_spec["position_xy"], surface]))
            yaw = robot_spec["yaw_rad"]
            c.set("quat", _vec([math.cos(yaw / 2), 0, 0, math.sin(yaw / 2)]))
            wrist_cam_name = robot_spec.get("wrist_camera")
            if wrist_cam_name:
                camera = next(
                    cam for cam in c.iter("camera") if cam.get("name") == wrist_cam_name
                )
                camera.set("name", "wrist")
        world.append(c)
    _element(world, "light", pos=[0, -0.3, 2], dir=[0, 0, -1], diffuse=[0.8, 0.8, 0.8])
    _element(world, "geom", name="floor", type="plane", size=[2, 2, 0.02], material="floor_material")
    x, y = table["center_xy"]
    sx, sy = table["size_xy"]
    t = table["thickness_m"]
    _element(
        world,
        "geom",
        name="table",
        type="box",
        pos=[x, y, surface - t / 2],
        size=[sx / 2, sy / 2, t / 2],
        rgba=table["rgba"],
    )
    leg = table["leg_width_m"]
    for i, (dx, dy) in enumerate(((-1, -1), (-1, 1), (1, -1), (1, 1))):
        _element(
            world,
            "geom",
            name=f"leg_{i}",
            type="box",
            pos=[x + dx * (sx / 2 - leg), y + dy * (sy / 2 - leg), (surface - t) / 2],
            size=[leg / 2, leg / 2, (surface - t) / 2],
            rgba=[0.22, 0.25, 0.3, 1],
        )
    cameras = {**cfg["cameras"], **(robot_spec.get("cameras_override") or {})}
    for name, cam in cameras.items():
        _element(
            world,
            "camera",
            name=name,
            pos=cam["position"],
            xyaxes=_camera_axes(cam["position"], cam["target"], cam["up"]),
            fovy=cam["fovy_deg"],
        )

    prop_bounds = compute_prop_bounds(table, robot_spec)
    scatterable_props = [slot["id"] for slot in scene["objects"]] if scene.get("scatterable") else []
    metadata = {
        "schema_version": 2,
        "robot": body_name,
        "preset": preset,
        "table_size": size_key,
        "label": scene["label"],
        "source_config_sha256": hashlib.sha256(cfg_path.read_bytes()).hexdigest(),
        "source_catalog_sha256": hashlib.sha256(cat_path.read_bytes()).hexdigest(),
        "surface_z": surface,
        "objects": [],
        "baskets": [],
        "validation": cfg["validation"],
        "initial_joints": robot_spec["initial_joints"],
        "scene_controls": {
            "prop_bounds": prop_bounds,
            "scatterable_props": scatterable_props,
        },
    }
    for basket in scene["baskets"]:
        metadata["baskets"].append(_add_basket(world, basket, cfg["basket"], surface))
    for slot in scene["objects"]:
        metadata["objects"].append(_add_object(world, asset, slot, objects[slot["type"]], cfg, out))
    if preset == "hanoi-five":
        hanoi_spec = copy.deepcopy(cfg["hanoi"])
        hanoi_spec["peg_xy"] = [_transform_xy(xy, robot_spec) for xy in hanoi_spec["peg_xy"]]
        metadata["hanoi"] = _add_hanoi(world, asset, hanoi_spec, surface)
    visual = _element(model, "visual")
    _element(visual, "headlight", ambient=[0.3, 0.3, 0.3], diffuse=[0.6, 0.6, 0.6])
    _element(visual, "global", offwidth=1280, offheight=960)
    ET.indent(model)
    ET.ElementTree(model).write(out, encoding="utf-8", xml_declaration=True)
    metadata["arena"] = out.name
    out.with_suffix(".json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    return metadata


def build_configured(*, output, values, assets_root, preset=None, body=None):
    cfg_path, cat_path = _locate_data_files(Path(assets_root))
    cfg, _ = read_configuration(cfg_path, cat_path)
    values = dict(values or {})
    selected_preset = values.pop("preset", preset or cfg["default_preset"])
    selected_table_size = values.pop("table_size", None)
    return build(
        selected_preset,
        output,
        assets_root=assets_root,
        replacements=values,
        body=body,
        table_size=selected_table_size,
    )
