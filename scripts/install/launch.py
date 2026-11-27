"""Stable entry point: the active installation changes only after successful validation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


def _installer_entry(root: Path) -> Path:
    pyz = root / "bootstrap" / "nerv-installer.pyz"
    if pyz.is_file():
        return pyz
    return root / "bootstrap" / "install.py"


def _run_windows(command: list[str]) -> int:
    # Windows os.execv spawns an asynchronous child and returns immediately to cmd.exe.
    # Run synchronously and let the child handle CTRL_C / console signals cleanly.
    process = subprocess.Popen(command)
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:
            continue


def dispatch(
    argv: list[str],
    *,
    root: Path | None = None,
    is_windows: bool | None = None,
    exec_fn=None,
    run_fn=None,
) -> int:
    home = Path(root) if root is not None else Path(os.environ.get("NERV_HOME", Path.home() / ".nerv"))
    pending_path = home / "update-pending.json"
    if pending_path.exists() and argv != ["rollback"]:
        raise SystemExit("An update was interrupted. Run nerv rollback before starting NERV.")
    record_path = home / "active.json"
    if pending_path.exists():
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        snapshot_active = Path(pending["snapshot"]) / "active.json"
        if snapshot_active.is_file():
            record_path = snapshot_active
    record = json.loads(record_path.read_text(encoding="utf-8"))
    python = record["python"]
    if pending_path.exists():
        # Recovery must not depend on the old host knowing the new transaction format.
        command = [python, str(_installer_entry(home)), "--rollback"]
    else:
        command = [python, "-I", "-m", "nerv.platform.cli", *argv]

    windows = (os.name == "nt") if is_windows is None else bool(is_windows)
    if windows:
        return int((run_fn or _run_windows)(command))
    (exec_fn or os.execv)(python, command)
    return 0


def main() -> None:
    raise SystemExit(dispatch(sys.argv[1:]))


if __name__ == "__main__":
    main()
