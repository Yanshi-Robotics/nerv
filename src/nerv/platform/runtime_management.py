"""Operator-requested management in an isolated provider interpreter."""
import json
import os
from pathlib import Path
import subprocess

from .. import paths

MANAGEMENT_TIMEOUT_S = 180  # Bounded model load; no hardware work is allowed here.


def installations():
    """Read launcher-installed environments without importing or starting a provider."""
    result = []
    for record in sorted((Path(paths.NERV_HOME) / "runtimes").glob("*.json")):
        try:
            value = json.loads(record.read_text(encoding="utf-8"))
            if (isinstance(value, dict)
                    and all(isinstance(value.get(key), str) for key in ("provider", "python", "label"))
                    and value.get("product", record.stem) == record.stem
                    and Path(value["python"]).is_file()):
                item = {key: value[key] for key in ("provider", "python", "label", "platform", "version") if key in value}
                # Legacy discovery accepts arbitrary filenames. Only the original
                # same-name provider or an explicitly named product is a setup choice.
                if value.get("product", value["provider"]) == record.stem:
                    item["product"] = record.stem
                result.append(item)
        except (ValueError, OSError, KeyError, TypeError):
            continue
    return result


def installed_products():
    return {item["product"]: item for item in installations() if "product" in item}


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


def manage(python: str, provider: str, operation: str, payload: dict):
    if provider == 'onnx-motion':
        from ..motion_policies import manage as manage_motion
        return manage_motion(paths.NERV_HOME, operation, payload, python)
    executable = Path(python).expanduser().absolute()
    # Preserve a venv executable symlink: resolving it selects the system Python.
    if not executable.is_file():
        raise ValueError("select the runtime Python executable")
    env = environment()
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


def environment():
    safe = ("PATH", "HOME", "USER", "LANG", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE",
            "APPDATA", "LOCALAPPDATA", "LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES")
    env = {k: v for k, v in os.environ.items() if k.upper() in safe}
    env["NERV_HOME"] = paths.NERV_HOME
    from ..managed import storage_root
    env["NERV_STORAGE_HOME"] = str(storage_root(paths.NERV_HOME))
    env["PYTHONUTF8"] = "1"
    return env
