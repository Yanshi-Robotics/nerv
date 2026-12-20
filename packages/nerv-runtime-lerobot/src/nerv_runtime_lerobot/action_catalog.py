"""Offline action declarations shared with the device runtime."""
from .standard import JOINTS


def primitive_actions(settings):
    evidence = {
        "frame_seq": {"type": "integer", "x-observation-field": "frame_seq"},
        "instance_id": {"type": "string", "x-observation-field": "instance_id"},
    }
    duration = {"type": "number", "minimum": settings["min_duration_s"], "maximum": settings["max_duration_s"]}
    targets = {
        "type": "object",
        "properties": {k: {"type": "number"} for k in JOINTS},
        "additionalProperties": False,
        "minProperties": 1,
    }
    orient_props = {
        "quat_wxyz": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
        "rpy_deg": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
        "frame": {"type": "string", "enum": ["base"], "default": "base"},
    }
    specs = [
        ("read_state", "Read a fresh observation and its frame_seq and instance_id before motion.", {}, [], "read"),
        (
            "move_joints",
            "Move standard arm joints to degree targets; reobserve afterwards.",
            {"targets": targets, "duration_s": duration, **evidence},
            ["targets", "duration_s", "frame_seq", "instance_id"],
            "primitive",
        ),
        (
            "nudge_joints",
            "Move standard arm joints by bounded degree increments.",
            {"targets": targets, "duration_s": duration, **evidence},
            ["targets", "duration_s", "frame_seq", "instance_id"],
            "primitive",
        ),
        (
            "set_gripper",
            "Set native gripper opening from 0 (closed) to 100 (open).",
            {"percent": {"type": "number", "minimum": 0, "maximum": 100}, "duration_s": duration, **evidence},
            ["percent", "duration_s", "frame_seq", "instance_id"],
            "primitive",
        ),
        (
            "move_pose",
            "Move the end-effector to a base-frame target pose solved via DLS IK.",
            {
                "x_m": {"type": "number"},
                "y_m": {"type": "number"},
                "z_m": {"type": "number"},
                **orient_props,
                "duration_s": duration,
                **evidence,
            },
            ["x_m", "y_m", "z_m", "duration_s", "frame_seq", "instance_id"],
            "primitive",
        ),
        (
            "move_delta",
            "Move the end-effector by a base-frame relative displacement solved via DLS IK.",
            {
                "dx_m": {"type": "number"},
                "dy_m": {"type": "number"},
                "dz_m": {"type": "number"},
                **orient_props,
                "duration_s": duration,
                **evidence,
            },
            ["dx_m", "dy_m", "dz_m", "duration_s", "frame_seq", "instance_id"],
            "primitive",
        ),
        (
            "deproject_pixel",
            "Deproject an image pixel (u, v) using live metric 32FC1 depth into robot base frame coordinates.",
            {
                "camera": {"type": "string", "description": "Camera name (e.g. 'camera:top' or 'camera:wrist')."},
                "u": {"type": "number", "description": "Horizontal pixel coordinate."},
                "v": {"type": "number", "description": "Vertical pixel coordinate."},
                "radius_px": {"type": "integer", "minimum": 0, "maximum": 16, "default": 0},
            },
            ["camera", "u", "v"],
            "read",
        ),
        (
            "fk_reachability_mask",
            "Compute base-frame workspace envelope and camera-plane reachability mask.",
            {
                "camera": {"type": "string", "default": "camera:top"},
                "grid_rows": {"type": "integer", "minimum": 1, "maximum": 64, "default": 16},
                "grid_cols": {"type": "integer", "minimum": 1, "maximum": 64, "default": 16},
            },
            [],
            "read",
        ),
    ]
    return [
        {
            "name": name,
            "description": description,
            "kind": kind,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": required,
                "additionalProperties": False,
            },
        }
        for name, description, props, required, kind in specs
    ]
