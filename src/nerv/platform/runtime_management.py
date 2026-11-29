"""Operator-requested management and capability resolution in isolated provider interpreters."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

from .. import paths

MANAGEMENT_TIMEOUT_S = 180  # Bounded model load; no hardware work is allowed here.


def installations(home: Path | str | None = None):
    """Read launcher-installed environments without importing or starting a provider."""
    base = Path(home) if home is not None else Path(paths.NERV_HOME)
    result = []
    for record in sorted((base / "runtimes").glob("*.json")):
        try:
            value = json.loads(record.read_text(encoding="utf-8"))
            if (isinstance(value, dict)
                    and all(isinstance(value.get(key), str) for key in ("provider", "python", "label"))
                    and value.get("product", record.stem) == record.stem
                    and Path(value["python"]).is_file()):
                item = {
                    key: value[key]
                    for key in ("provider", "python", "label", "platform", "version", "provides")
                    if key in value
                }
                if isinstance(item.get("provides"), list):
                    item["provides"] = [str(cap) for cap in item["provides"] if isinstance(cap, str)]
                # Legacy discovery accepts arbitrary filenames. Only the original
                # same-name provider or an explicitly named product is a setup choice.
                if value.get("product", value["provider"]) == record.stem:
                    item["product"] = record.stem
                result.append(item)
        except (ValueError, OSError, KeyError, TypeError):
            continue
    return result


def installed_products(home: Path | str | None = None):
    items = installations() if home is None else installations(home)
    return {item["product"]: item for item in items if "product" in item}


def _inferred_capabilities(item: dict) -> set[str]:
    caps = set(item.get("provides") or ())
    provider = item.get("provider") or ""
    product = item.get("product") or ""
    if provider and provider != product:
        caps.add(f"bus:{provider}")
    elif provider and not provider.startswith("sim-"):
        caps.add(f"bus:{provider}")
    if product.startswith("sim-"):
        caps.add(f"sim:{product.removeprefix('sim-')}")
    return caps


def resolve_capability(capability: str, *, available: dict | None = None) -> dict | None:
    """Resolve an installed component declaring ``capability`` (e.g. ``sim:<engine>``)."""
    if not capability:
        return None
    products = available if available is not None else installed_products()
    matches = [item for item in products.values() if capability in _inferred_capabilities(item)]
    if not matches:
        return None
    # Prefer the lightest matching component (fewest extra capabilities) for deterministic selection.
    matches.sort(key=lambda item: (len(_inferred_capabilities(item)), item.get("product", "")))
    return matches[0]


def resolve_provider(identifier: str, *, bound_python: str | None = None, available: dict | None = None) -> dict | None:
    """Resolve an installed component by exact component ID first, then by provider ID.

    Uninstalled optional variants (whose ID does not equal any installed ``provider``)
    never fall back to a base component.
    """
    products = available if available is not None else installed_products()
    if bound_python is not None:
        return next(
            (
                item for item in products.values()
                if item["python"] == bound_python and identifier in (item["provider"], item["product"])
            ),
            None,
        )
    exact = products.get(identifier)
    if exact is not None:
        return exact
    # Never resolve an uninstalled component pointer file to a different component.
    if (Path(paths.NERV_HOME) / "runtimes" / f"{identifier}.json").exists():
        return None
    by_provider = [item for item in products.values() if item.get("provider") == identifier]
    if not by_provider:
        return None
    by_provider.sort(key=lambda item: (len(_inferred_capabilities(item)), item.get("product", "")))
    return by_provider[0]


def resolve_world_python(world, body=None, registry=None) -> str:
    """Resolve the interpreter for a simulation world process strictly by world engine.

    Never falls back to a non-builtin bus driver interpreter.
    """
    if getattr(world, "python", ""):
        return world.python
    engine = getattr(world, "engine", "") or ""
    if engine:
        cap = resolve_capability(f"sim:{engine}")
        if cap is not None:
            return cap["python"]
    # Explicit per-body builtin sim interpreter (legacy / test fixtures only).
    sim_bus = body.buses.get("sim") if body is not None else None
    if sim_bus and sim_bus.provider == "builtin" and sim_bus.python:
        return sim_bus.python
    if registry is not None:
        for candidate_name in (getattr(world, "supports", None) or {}):
            candidate = registry.bodies.get(candidate_name)
            candidate_sim = candidate.buses.get("sim") if candidate is not None else None
            if candidate_sim and candidate_sim.provider == "builtin" and candidate_sim.python:
                return candidate_sim.python
    return ""


def resolve_bus_python(body, mode: str, world=None) -> str:
    """Resolve the interpreter for a robot body bus endpoint."""
    ep = body.buses[mode]
    if ep.python:
        return ep.python
    if ep.provider == "builtin":
        if mode == "sim":
            engine = getattr(world, "engine", "") or ""
            if engine:
                cap = resolve_capability(f"sim:{engine}")
                if cap is not None:
                    return cap["python"]
        return ""
    installed = resolve_provider(ep.provider)
    if installed is not None:
        return installed["python"]
    for sibling in body.buses.values():
        if sibling.provider == ep.provider and sibling.python and Path(sibling.python).is_file():
            return sibling.python
    return ""


def capability_available(capability: str, *, available: dict | None = None) -> bool:
    """Report whether ``capability`` is satisfied by an installed component or current interpreter."""
    if resolve_capability(capability, available=available) is not None:
        return True
    if capability.startswith("sim:"):
        engine = capability.split(":", 1)[1]
        if engine and importlib.util.find_spec(engine) is not None:
            return True
    elif capability.startswith("bus:"):
        provider = capability.split(":", 1)[1]
        if resolve_provider(provider, available=available) is not None:
            return True
        try:
            from nerv_runtime_sdk.worker import providers
            return provider in providers()
        except Exception:
            return False
    return False


def check_interpreter(python):
    from .. import install_system, install_plan
    executable = Path(python).expanduser().absolute()
    receipt = executable.parent.parent / 'nerv-install.json'
    record = json.loads(receipt.read_text()) if receipt.exists() else {}
    result = install_system.receipt_compatible(record, install_system.detect())
    if result['compatible'] is False:
        raise ValueError(result['reason'])
    if record.get('platform'):
        install_plan.runtime_check(executable, record)
    return result


def manage(python: str, provider: str, operation: str, payload: dict, *, extra_env: dict | None = None):
    if provider == 'onnx-motion':
        from ..motion_policies import manage as manage_motion
        return manage_motion(paths.NERV_HOME, operation, payload, python)
    executable = Path(python).expanduser().absolute()
    # Preserve a venv executable symlink: resolving it selects the system Python.
    if not executable.is_file():
        raise ValueError("select the runtime Python executable")
    same_python = os.path.abspath(str(executable)) == os.path.abspath(sys.executable)
    env = environment(extra_env=extra_env, inherit_pythonpath=same_python)
    from ..managed import lease, storage_root
    with lease(storage_root(paths.NERV_HOME), [executable.parent.parent], child=True) as reservation:
        try:
            check_interpreter(executable)
            process = subprocess.Popen([str(executable), "-m", "nerv_runtime_sdk.worker", "manage", "--provider", provider,
                "--operation", operation, "--home", paths.NERV_HOME], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env)
        except BaseException:
            reservation.failed_to_start()
            raise
        reservation.started(process.pid)
        try:
            output, error = process.communicate(json.dumps(payload), timeout=MANAGEMENT_TIMEOUT_S)
        except BaseException:
            process.kill()
            process.communicate()
            raise
    if process.returncode:
        raise ValueError(error.strip().splitlines()[-1] if error.strip() else "runtime management failed")
    return json.loads(output.strip().splitlines()[-1])


def environment(extra_env: dict | None = None, *, inherit_pythonpath: bool = False):
    from .launcher import _expand_env_map
    safe = ("PATH", "HOME", "USER", "LANG", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE",
            "APPDATA", "LOCALAPPDATA", "LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES", "PYTHONDONTWRITEBYTECODE")
    if inherit_pythonpath:
        safe = (*safe, "PYTHONPATH")
    env = {k: v for k, v in os.environ.items() if k.upper() in safe}
    for key, val in _expand_env_map(extra_env).items():
        if key in ("PATH", "LD_LIBRARY_PATH", "PYTHONPATH"):
            parts = [p for p in (env.get(key, "").split(os.pathsep) + val.split(os.pathsep)) if p.strip()]
            if parts:
                env[key] = os.pathsep.join(dict.fromkeys(parts))
        else:
            env[key] = val
    env["NERV_HOME"] = paths.NERV_HOME
    from ..managed import storage_root
    env["NERV_STORAGE_HOME"] = str(storage_root(paths.NERV_HOME))
    env["PYTHONUTF8"] = "1"
    return env
