"""World-owned schemas and isolated asset generation. No scene knowledge lives here."""
from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import sys
from pathlib import Path

from jsonschema import ValidationError, validate


def _matches_when(condition: dict, values: dict) -> bool:
    for key, expected in condition.items():
        actual = values.get(key)
        if isinstance(expected, list):
            if actual not in expected:
                return False
        elif actual != expected:
            return False
    return True


def resolve_configuration(descriptor, supplied):
    if not isinstance(supplied, dict):
        raise ValidationError("Configuration values must be a JSON object")
    schema = descriptor.get("schema", {"type": "object", "properties": {}, "additionalProperties": False})
    all_props = schema.get("properties", {})

    # Pass 1: resolve unconditional (driver) properties from defaults and supplied values.
    driver_values = {
        key: field["default"]
        for key, field in all_props.items()
        if "x-when" not in field and "default" in field
    }
    for key, value in supplied.items():
        if key in all_props and "x-when" not in all_props[key]:
            driver_values[key] = value

    # Pass 2: select active properties whose optional x-when condition matches driver_values.
    active_props = {}
    for key, field in all_props.items():
        cond = field.get("x-when")
        if cond is None or (isinstance(cond, dict) and _matches_when(cond, driver_values)):
            active_props[key] = field

    values = {key: field["default"] for key, field in active_props.items() if "default" in field}
    values.update(supplied)
    effective_schema = {**schema, "properties": active_props}
    validate(values, effective_schema)
    return values


def build_instance(world, request_path, *, body_name: str = ""):
    request = json.loads(Path(request_path).read_text(encoding="utf-8"))
    values = resolve_configuration(world.configuration, request["values"])
    resolved_body = str(body_name or request.get("body") or "")
    builder = world.configuration.get("builder")
    if not builder:
        if values:
            raise ValueError("This world has no configuration builder")
        return None, {"configuration": values}
    # Built-in plugins live inside nerv.world.plugins (zero code loaded from World Packs).
    # Checkout-local builders may still live under world.assets_root.
    root = Path(world.assets_root).resolve()
    module_name = builder["module"]
    if not module_name.startswith("nerv.") and str(root) not in sys.path:
        sys.path.insert(0, str(root))
    output = Path(request_path).parent / "scene.xml"
    function = getattr(importlib.import_module(module_name), builder["function"])
    kwargs = dict(builder.get("arguments", {}))
    sig = inspect.signature(function)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if resolved_body and ("body" in sig.parameters or has_var_kw):
        kwargs["body"] = resolved_body
    if "assets_root" in sig.parameters or has_var_kw:
        kwargs["assets_root"] = str(root)
    meta = function(output=output, values=values, **kwargs)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    source_sha = {}
    for name in builder.get("source_files", []):
        candidate = root / name
        if candidate.is_file():
            source_sha[name] = hashlib.sha256(candidate.read_bytes()).hexdigest()
    receipt = {
        "configuration": values,
        "arena_sha256": digest,
        "source_sha256": source_sha,
        "descriptor_sha256": hashlib.sha256(
            json.dumps(world.configuration, sort_keys=True).encode()
        ).hexdigest(),
    }
    if resolved_body:
        receipt["body"] = resolved_body
    if isinstance(meta, dict) and isinstance(meta.get("scene_controls"), dict):
        receipt["scene_controls"] = meta["scene_controls"]
    (output.parent / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return str(output), receipt
