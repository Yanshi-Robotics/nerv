"""Simulation property/command boundary, separate from robot actions and observations."""
from __future__ import annotations

import math
import threading

from jsonschema import validate

EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}
# Reject live prop placement when MuJoCo reports penetration deeper than 2 mm
# (clears settled flex resting sag <= 1.4 mm while catching 3 mm peg & wall collisions).
MAX_PENETRATION_M = 0.002


def _actuated_roots(model, mujoco) -> set[int]:
    return {
        int(model.body_rootid[model.jnt_bodyid[model.actuator_trnid[a, 0]]])
        for a in range(model.nu)
        if int(model.actuator_trntype[a]) in (
            int(mujoco.mjtTrn.mjTRN_JOINT),
            int(mujoco.mjtTrn.mjTRN_JOINTINPARENT),
        )
    }


def _axis_index(axis) -> int | None:
    best = max(range(3), key=lambda idx: abs(float(axis[idx])))
    if abs(float(axis[best]) - 1.0) > 1e-4:
        return None
    if any(abs(float(axis[i])) > 1e-4 for i in range(3) if i != best):
        return None
    return best


def _discover_props(sim) -> dict[str, dict]:
    model = getattr(sim, "model", None)
    if model is None or getattr(sim, "data", None) is None:
        return {}
    import mujoco
    import numpy as np

    actuated = _actuated_roots(model, mujoco)
    props: dict[str, dict] = {}

    for fid in range(model.nflex):
        name = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_FLEX, fid)
        if not name:
            continue
        adr, cnt = int(model.flex_vertadr[fid]), int(model.flex_vertnum[fid])
        if cnt <= 0:
            continue
        bodies = [int(b) for b in np.unique(model.flex_vertbodyid[adr : adr + cnt])]
        if any(b <= 0 or int(model.body_rootid[b]) in actuated for b in bodies):
            continue
        body_axes: dict[int, tuple[int, int, int, int, int, int]] = {}
        valid = True
        for b in bodies:
            jadr, jnum = int(model.body_jntadr[b]), int(model.body_jntnum[b])
            if jnum != 3:
                valid = False
                break
            q_map: dict[int, int] = {}
            v_map: dict[int, int] = {}
            for j in range(jadr, jadr + jnum):
                if int(model.jnt_type[j]) != int(mujoco.mjtJoint.mjJNT_SLIDE):
                    valid = False
                    break
                axis_i = _axis_index(model.jnt_axis[j])
                if axis_i is None or axis_i in q_map:
                    valid = False
                    break
                q_map[axis_i] = int(model.jnt_qposadr[j])
                v_map[axis_i] = int(model.jnt_dofadr[j])
            if not valid or len(q_map) != 3:
                valid = False
                break
            body_axes[b] = (q_map[0], q_map[1], q_map[2], v_map[0], v_map[1], v_map[2])
        if not valid:
            continue
        props[name] = {
            "name": name,
            "kind": "flex",
            "flex_id": fid,
            "vert_adr": adr,
            "vert_num": cnt,
            "body_axes": body_axes,
        }

    for jid in range(model.njnt):
        if int(model.jnt_type[jid]) != int(mujoco.mjtJoint.mjJNT_FREE):
            continue
        bid = int(model.jnt_bodyid[jid])
        if bid <= 0 or int(model.body_rootid[bid]) in actuated:
            continue
        name = (
            mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_BODY, bid)
            or mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_JOINT, jid)
        )
        if not name or name in props:
            continue
        geoms = {int(g) for g in np.flatnonzero(model.geom_bodyid == bid)}
        props[name] = {
            "name": name,
            "kind": "rigid",
            "body_id": bid,
            "qadr": int(model.jnt_qposadr[jid]),
            "dadr": int(model.jnt_dofadr[jid]),
            "geoms": geoms,
        }
    return props


def _scene_controls(sim) -> dict:
    phys = getattr(sim, "phys", None) or {}
    receipt = getattr(sim, "instance_receipt", None) or {}
    from_receipt = receipt.get("scene_controls") if isinstance(receipt, dict) else None
    merged: dict = {}
    for key in ("prop_bounds", "scatterable_props"):
        if key in phys:
            merged[key] = phys[key]
    if isinstance(from_receipt, dict):
        merged.update(from_receipt)
    return merged


def _prop_center(model, data, prop: dict):
    if prop["kind"] == "flex":
        adr, cnt = prop["vert_adr"], prop["vert_num"]
        return data.flexvert_xpos[adr : adr + cnt].mean(axis=0).copy()
    qadr = prop["qadr"]
    return data.qpos[qadr : qadr + 3].copy()


def _apply_delta(model, data, prop: dict, dx_m: float, dy_m: float, dz_m: float, yaw_deg: float) -> None:
    import mujoco
    import numpy as np

    if prop["kind"] == "rigid":
        qadr, dadr = prop["qadr"], prop["dadr"]
        data.qpos[qadr] += dx_m
        data.qpos[qadr + 1] += dy_m
        data.qpos[qadr + 2] += dz_m
        if abs(yaw_deg) > 1e-9:
            half = math.radians(yaw_deg) * 0.5
            qz = np.array([math.cos(half), 0.0, 0.0, math.sin(half)], dtype=float)
            q_cur = np.array(data.qpos[qadr + 3 : qadr + 7], dtype=float)
            q_out = np.zeros(4, dtype=float)
            mujoco.mju_mulQuat(q_out, qz, q_cur)
            norm = float(np.linalg.norm(q_out))
            if norm > 0:
                q_out /= norm
            data.qpos[qadr + 3 : qadr + 7] = q_out
        data.qvel[dadr : dadr + 6] = 0.0
        return

    adr, cnt = prop["vert_adr"], prop["vert_num"]
    verts = data.flexvert_xpos[adr : adr + cnt].copy()
    ctr = verts.mean(axis=0)
    vert_xy_by_body: dict[int, tuple[float, float]] = {}
    for i in range(cnt):
        b = int(model.flex_vertbodyid[adr + i])
        if b not in vert_xy_by_body:
            vert_xy_by_body[b] = (float(verts[i, 0]), float(verts[i, 1]))
    cos_t = math.cos(math.radians(yaw_deg))
    sin_t = math.sin(math.radians(yaw_deg))
    for b, (qx, qy, qz, vx, vy, vz) in prop["body_axes"].items():
        rot_dx, rot_dy = 0.0, 0.0
        if abs(yaw_deg) > 1e-9 and b in vert_xy_by_body:
            px, py = vert_xy_by_body[b]
            rx, ry = px - float(ctr[0]), py - float(ctr[1])
            nx = float(ctr[0]) + cos_t * rx - sin_t * ry
            ny = float(ctr[1]) + sin_t * rx + cos_t * ry
            rot_dx = nx - px
            rot_dy = ny - py
        data.qpos[qx] += rot_dx + dx_m
        data.qpos[qy] += rot_dy + dy_m
        data.qpos[qz] += dz_m
        data.qvel[vx] = 0.0
        data.qvel[vy] = 0.0
        data.qvel[vz] = 0.0


def _penetration_collider(model, data, props: list[dict], max_penetration_m: float = MAX_PENETRATION_M) -> str | None:
    import mujoco

    flex_ids = {p["flex_id"] for p in props if p["kind"] == "flex"}
    geom_ids = set().union(*(p["geoms"] for p in props if p["kind"] == "rigid"))
    for i in range(int(data.ncon)):
        c = data.contact[i]
        if float(c.dist) >= -max_penetration_m:
            continue
        f0, f1 = int(c.flex[0]), int(c.flex[1])
        g0, g1 = int(c.geom[0]), int(c.geom[1])
        if f0 >= 0 and f0 == f1:
            continue  # Same-flex self-contact
        hit0 = (f0 in flex_ids) or (g0 in geom_ids)
        hit1 = (f1 in flex_ids) or (g1 in geom_ids)
        if not (hit0 or hit1):
            continue
        other_g = g1 if hit0 else g0
        other_f = f1 if hit0 else f0
        if other_f >= 0:
            return mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_FLEX, other_f) or f"flex:{other_f}"
        if other_g >= 0:
            return mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_GEOM, other_g) or f"geom:{other_g}"
        return "scene geometry"
    return None


def _within_bounds(center, bounds: dict | None) -> bool:
    if not isinstance(bounds, dict):
        return True
    xm = bounds.get("x_m")
    ym = bounds.get("y_m")
    if isinstance(xm, (list, tuple)) and len(xm) == 2:
        if not (float(xm[0]) <= float(center[0]) <= float(xm[1])):
            return False
    if isinstance(ym, (list, tuple)) and len(ym) == 2:
        if not (float(ym[0]) <= float(center[1]) <= float(ym[1])):
            return False
    return True


def _reset_prop_to_initial(data, initial_qpos, prop: dict) -> None:
    if prop["kind"] == "rigid":
        qadr, dadr = prop["qadr"], prop["dadr"]
        data.qpos[qadr : qadr + 7] = initial_qpos[qadr : qadr + 7]
        data.qvel[dadr : dadr + 6] = 0.0
        return
    for qx, qy, qz, vx, vy, vz in prop["body_axes"].values():
        data.qpos[qx] = initial_qpos[qx]
        data.qpos[qy] = initial_qpos[qy]
        data.qpos[qz] = initial_qpos[qz]
        data.qvel[vx] = 0.0
        data.qvel[vy] = 0.0
        data.qvel[vz] = 0.0


class WorldController:
    def __init__(self, sim):
        self.sim, self.revision = sim, 0
        self.lock = threading.RLock()
        self.receipts = {}

    def _props(self) -> dict[str, dict]:
        return _discover_props(self.sim)

    def _scatterable(self, props: dict[str, dict]) -> tuple[list[dict], dict | None]:
        sc = _scene_controls(self.sim)
        names = sc.get("scatterable_props") or []
        bounds = sc.get("prop_bounds")
        if not isinstance(names, list) or not isinstance(bounds, dict):
            return [], None
        selected = [props[n] for n in names if n in props]
        return selected, bounds

    def describe(self):
        commands = [
            {
                "name": "reset",
                "description": "Restore this instance's initial state and selected objects.",
                "parameters": EMPTY,
                "effect": "invalidate_observations",
            }
        ]
        if self.sim.scene_operator:
            commands.append(
                {
                    "name": "time",
                    "description": "Change the simulation lighting phase.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "phase": {
                                "type": "string",
                                "enum": list(self.sim.scene_operator.runtime.phases),
                            }
                        },
                        "required": ["phase"],
                        "additionalProperties": False,
                    },
                    "effect": "invalidate_observations",
                }
            )
        props = self._props()
        if props:
            prop_names = list(props)
            commands.append(
                {
                    "name": "move_prop",
                    "description": "Shift or rotate a movable scene prop live without rebuilding the simulation.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "prop": {
                                "type": "string",
                                "title": "Prop",
                                "title_locales": {"zh": "目标小物品"},
                                "enum": prop_names,
                                "default": prop_names[0],
                            },
                            "dx_cm": {
                                "type": "number",
                                "title": "Shift X (cm)",
                                "title_locales": {"zh": "前后平移 X (cm)"},
                                "minimum": -25.0,
                                "maximum": 25.0,
                                "default": 0.0,
                            },
                            "dy_cm": {
                                "type": "number",
                                "title": "Shift Y (cm)",
                                "title_locales": {"zh": "左右平移 Y (cm)"},
                                "minimum": -25.0,
                                "maximum": 25.0,
                                "default": 0.0,
                            },
                            "dz_cm": {
                                "type": "number",
                                "title": "Lift Z (cm)",
                                "title_locales": {"zh": "向上抬升 Z (cm)"},
                                "minimum": 0.0,
                                "maximum": 15.0,
                                "default": 0.0,
                            },
                            "yaw_deg": {
                                "type": "number",
                                "title": "Rotate yaw (deg)",
                                "title_locales": {"zh": "水平旋转角度 (°)"},
                                "minimum": -180.0,
                                "maximum": 180.0,
                                "default": 0.0,
                            },
                        },
                        "required": ["prop"],
                        "additionalProperties": False,
                    },
                    "effect": "invalidate_observations",
                }
            )
            scatterable, _bounds = self._scatterable(props)
            if scatterable:
                commands.append(
                    {
                        "name": "randomize_props",
                        "description": "Randomize movable tabletop item poses within safe collision-free bounds.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "radius_cm": {
                                    "type": "number",
                                    "title": "Scatter radius (cm)",
                                    "title_locales": {"zh": "随机偏移半径 (cm)"},
                                    "minimum": 1.0,
                                    "maximum": 12.0,
                                    "default": 4.0,
                                },
                                "seed": {
                                    "type": "integer",
                                    "title": "Random seed (optional)",
                                    "title_locales": {"zh": "随机种子（可选）"},
                                    "minimum": 0,
                                    "maximum": 2147483647,
                                },
                            },
                            "additionalProperties": False,
                        },
                        "effect": "invalidate_observations",
                    }
                )
        state = dict(getattr(self.sim, "instance_receipt", {}) or {})
        if props:
            state["props"] = {name: {"kind": info["kind"]} for name, info in props.items()}
        return {
            "domain": "world_control",
            "mode": "sim",
            "instance_id": self.sim.epoch,
            "revision": self.revision,
            "commands": commands,
            "state": state,
        }

    def _invoke_move_prop(self, arguments: dict) -> dict:
        import mujoco
        import numpy as np

        props = self._props()
        name = arguments["prop"]
        if name not in props:
            raise ValueError(f"Unknown movable prop {name!r}")
        prop = props[name]
        dx_m = float(arguments.get("dx_cm", 0.0)) / 100.0
        dy_m = float(arguments.get("dy_cm", 0.0)) / 100.0
        dz_m = float(arguments.get("dz_cm", 0.0)) / 100.0
        yaw_deg = float(arguments.get("yaw_deg", 0.0))
        if not all(math.isfinite(v) for v in (dx_m, dy_m, dz_m, yaw_deg)):
            raise ValueError("Prop adjustment values must be finite numbers")
        bounds = _scene_controls(self.sim).get("prop_bounds")
        with self.sim._lock:
            model, data = self.sim.model, self.sim.data
            qpos_bak = data.qpos.copy()
            qvel_bak = data.qvel.copy()
            try:
                _apply_delta(model, data, prop, dx_m, dy_m, dz_m, yaw_deg)
                mujoco.mj_forward(model, data)
                if not np.isfinite(data.qpos).all():
                    raise ValueError("Prop move produced non-finite physics state")
                center = _prop_center(model, data, prop)
                if not _within_bounds(center, bounds):
                    raise ValueError(
                        f"Target pose for {name} is outside the safe workbench bounds"
                    )
                collider = _penetration_collider(model, data, [prop])
                if collider is not None:
                    raise ValueError(
                        f"Target pose for {name} collides with {collider}; adjust offset or lift dz_cm"
                    )
                return {
                    "props": {
                        name: {"kind": prop["kind"], "pos_m": [round(float(v), 4) for v in center]}
                    }
                }
            except Exception:
                data.qpos[:] = qpos_bak
                data.qvel[:] = qvel_bak
                mujoco.mj_forward(model, data)
                raise

    def _invoke_randomize_props(self, arguments: dict) -> dict:
        import mujoco
        import numpy as np

        props = self._props()
        scatterable, bounds = self._scatterable(props)
        if not scatterable or bounds is None:
            raise ValueError("This world has no scatterable props configured")
        radius_m = float(arguments.get("radius_cm", 4.0)) / 100.0
        seed = arguments.get("seed")
        rng = np.random.default_rng(int(seed) if seed is not None else None)
        min_spacing = float(bounds.get("min_spacing_m", 0.06))
        with self.sim._lock:
            model, data = self.sim.model, self.sim.data
            qpos_bak = data.qpos.copy()
            qvel_bak = data.qvel.copy()
            initial_qpos = np.array(getattr(self.sim, "_initial_qpos", model.qpos0), dtype=float)
            tmp = mujoco.MjData(model)
            tmp.qpos[:] = initial_qpos
            mujoco.mj_forward(model, tmp)
            initial_centers = {p["name"]: _prop_center(model, tmp, p) for p in scatterable}
            try:
                for _attempt in range(48):
                    for p in scatterable:
                        _reset_prop_to_initial(data, initial_qpos, p)
                    mujoco.mj_forward(model, data)
                    placed_xy: list[tuple[float, float]] = []
                    ok = True
                    for p in scatterable:
                        base = initial_centers[p["name"]]
                        angle = float(rng.uniform(0.0, 2.0 * math.pi))
                        dist = float(rng.uniform(0.0, radius_m))
                        dx = dist * math.cos(angle)
                        dy = dist * math.sin(angle)
                        tx = float(base[0]) + dx
                        ty = float(base[1]) + dy
                        if not _within_bounds((tx, ty, float(base[2])), bounds):
                            ok = False
                            break
                        if any(math.hypot(tx - ox, ty - oy) < min_spacing for ox, oy in placed_xy):
                            ok = False
                            break
                        yaw_deg = float(rng.uniform(-180.0, 180.0))
                        _apply_delta(model, data, p, dx, dy, 0.0, yaw_deg)
                        placed_xy.append((tx, ty))
                    if not ok:
                        continue
                    mujoco.mj_forward(model, data)
                    if not np.isfinite(data.qpos).all():
                        continue
                    if _penetration_collider(model, data, scatterable) is not None:
                        continue
                    summary = {}
                    for p in scatterable:
                        c = _prop_center(model, data, p)
                        summary[p["name"]] = {
                            "kind": p["kind"],
                            "pos_m": [round(float(v), 4) for v in c],
                        }
                    return {"props": summary}
                raise ValueError("Could not find a collision-free random placement; reduce radius_cm")
            except Exception:
                data.qpos[:] = qpos_bak
                data.qvel[:] = qvel_bak
                mujoco.mj_forward(model, data)
                raise

    def invoke(self, request):
        with self.lock:
            if request.get("instance_id") != self.sim.epoch:
                raise ValueError("World instance changed")
            request_id = request.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                raise ValueError("A request ID is required")
            if request_id in self.receipts:
                previous, receipt = self.receipts[request_id]
                if previous != request:
                    raise ValueError("Request ID was reused with different contents")
                return receipt
            if request.get("revision") != self.revision:
                raise ValueError("World revision changed; refresh before applying")
            command = next(
                (c for c in self.describe()["commands"] if c["name"] == request.get("command")),
                None,
            )
            if command is None:
                raise ValueError("World does not declare this command")
            arguments = request.get("arguments", {})
            validate(arguments, command["parameters"])
            extra: dict = {}
            if command["name"] == "reset":
                self.sim.reset()
            elif command["name"] == "time":
                def apply(renderer):
                    with self.sim._lock:
                        self.sim.scene_operator.revoke("world_control")
                        self.sim.scene_operator.runtime.set_time(arguments["phase"], renderer)

                self.sim.render.run(apply)
            elif command["name"] == "move_prop":
                extra = self._invoke_move_prop(arguments)
            elif command["name"] == "randomize_props":
                extra = self._invoke_randomize_props(arguments)
            self.revision += 1
            result = {
                "ok": True,
                "instance_id": self.sim.epoch,
                "revision": self.revision,
                "message": "World change applied; prior observations invalidated",
                **extra,
            }
            self.receipts[request_id] = (dict(request), result)
            return result
