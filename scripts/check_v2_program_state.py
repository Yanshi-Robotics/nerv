"""Validate NERV 2.0.0 program invariants against STATE.json and a repository worktree.

Checks:
1. All 14 G1 locked files match ``g1_locked_files_baseline_sha256``.
2. Any populated ``frozen_contracts_sha256`` entries match files on disk.
3. ``src/nerv/platform/`` (and ``src/nerv/brain_core/`` if present) contains zero
   forbidden robot, simulator engine, or Real2Sim pipeline keywords (non-comment code).
4. Zero ``__pycache__``, ``.venv``, ``.ruff_cache``, or ``node_modules`` directories
   exist inside ``--repo-root``.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import sys
import tokenize
from typing import Any

DEFAULT_STATE_PATH = (
    Path.home() / ".nerv" / "dev-v2" / "worktrees" / "nerv-main" / "docs" / "v2.0-program" / "STATE.json"
)
MIN_G1_LOCKED_FILES = 14

FORBIDDEN_POLLUTION_DIRS: frozenset[str] = frozenset(
    {"__pycache__", ".venv", ".ruff_cache", "node_modules"}
)

FORBIDDEN_PLATFORM_REGEX = re.compile(
    r"(?<![a-z0-9])("
    r"g1|so101|lekiwi|xlerobot|tiago|rby1|galaxea|franka|aloha|piper|i2rt[-_]?yam|ur5e|ur10e|"
    r"unitree|go2|gripper|walk|orbbec|realsense|"
    r"mujoco|apt2|normal[-_]?apt|ros2|zenoh|slam|isaac|sapien|maniskill\d*|omnigibson|robocasa\d*|physx|mcap|"
    r"nerv[-_]?real2sim|real2sim|roomplan|polycam|2dgs|pgsr|fast[-_]?livo\d*|kiss[-_]?icp|digital[-_]?cousins"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)

# Existing v1.2.3 generic project-mode taxonomy line in src/nerv/platform/projects.py.
_LEGACY_PROJECTS_TAXONOMY_RE = re.compile(
    r'for\s+name\s+in\s+\(\s*"sim"\s*,\s*"real"\s*,\s*"sim2real"\s*,\s*"real2sim"\s*,\s*"sim2real2sim"\s*,\s*"real2sim2real"\s*\)'
)

# Existing v1.2.3 environment variable pass-through strings in src/nerv/platform/launcher.py.
_LEGACY_LAUNCHER_ENV_ALLOWLIST_RE = re.compile(r'"MUJOCO_(?:GL|EGL_DEVICE_ID)"')


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _resolve_locked_path(repo_root: Path, key: str) -> Path | None:
    direct = repo_root / key
    if direct.is_file():
        return direct
    under_nerv = repo_root / "src" / "nerv" / key
    if under_nerv.is_file():
        return under_nerv
    return None


def check_g1_locked_files(repo_root: Path, state: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    baseline = state.get("g1_locked_files_baseline_sha256")
    if not isinstance(baseline, dict) or len(baseline) < MIN_G1_LOCKED_FILES:
        count = len(baseline) if isinstance(baseline, dict) else 0
        failures.append(
            f"g1_locked_files_baseline_sha256 must contain at least {MIN_G1_LOCKED_FILES} entries (found {count})"
        )
        return failures

    for rel_key, expected_sha in sorted(baseline.items()):
        if not isinstance(expected_sha, str) or len(expected_sha) != 64:
            failures.append(f"G1 locked baseline hash invalid for {rel_key!r}: {expected_sha!r}")
            continue
        target = _resolve_locked_path(repo_root, rel_key)
        if target is None:
            failures.append(f"G1 locked file missing on disk: {rel_key}")
            continue
        actual = _sha256_file(target)
        if not hmac.compare_digest(actual, expected_sha.lower()):
            failures.append(
                f"G1 locked file SHA-256 mismatch for {rel_key}: expected {expected_sha.lower()}, got {actual}"
            )
    return failures


def check_frozen_contracts(repo_root: Path, state: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    frozen = state.get("frozen_contracts_sha256")
    if frozen is None:
        return failures
    if not isinstance(frozen, dict):
        return ["frozen_contracts_sha256 must be a JSON object"]

    root_resolved = repo_root.resolve()
    for rel_path, expected_sha in sorted(frozen.items()):
        if not isinstance(expected_sha, str) or len(expected_sha) != 64:
            failures.append(f"frozen_contracts_sha256 invalid digest for {rel_path!r}: {expected_sha!r}")
            continue
        candidate = (repo_root / rel_path).resolve()
        try:
            candidate.relative_to(root_resolved)
        except ValueError:
            failures.append(f"frozen_contracts_sha256 path escapes repo_root: {rel_path!r}")
            continue
        if not candidate.is_file():
            failures.append(f"Frozen contract file missing on disk: {rel_path}")
            continue
        actual = _sha256_file(candidate)
        if not hmac.compare_digest(actual, expected_sha.lower()):
            failures.append(
                f"Frozen contract SHA-256 mismatch for {rel_path}: expected {expected_sha.lower()}, got {actual}"
            )
    return failures


def _non_comment_lines(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, code_without_hash_comments)`` using Python's tokenizer."""
    stripped_by_line: dict[int, list[str]] = {}
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except tokenize.TokenError:
        return [(idx + 1, line.split("#", 1)[0]) for idx, line in enumerate(source.splitlines())]

    for tok in tokens:
        if tok.type == tokenize.COMMENT:
            continue
        if tok.type in (tokenize.NL, tokenize.NEWLINE, tokenize.ENDMARKER, tokenize.INDENT, tokenize.DEDENT):
            continue
        start_line = tok.start[0]
        stripped_by_line.setdefault(start_line, []).append(tok.string)

    return [(lineno, " ".join(parts)) for lineno, parts in sorted(stripped_by_line.items())]


def check_platform_cleanliness(repo_root: Path) -> list[str]:
    failures: list[str] = []
    platform_dir = repo_root / "src" / "nerv" / "platform"
    if not platform_dir.is_dir():
        return [f"Expected platform directory not found: {platform_dir}"]

    scan_dirs = [platform_dir]
    brain_core_dir = repo_root / "src" / "nerv" / "brain_core"
    if brain_core_dir.is_dir():
        scan_dirs.append(brain_core_dir)

    for base_dir in scan_dirs:
        for py_file in sorted(base_dir.rglob("*.py")):
            rel = py_file.relative_to(repo_root).as_posix()
            text = py_file.read_text(encoding="utf-8", errors="replace")
            raw_lines = text.splitlines()
            for lineno, code_text in _non_comment_lines(text):
                effective_text = code_text
                if rel == "src/nerv/platform/launcher.py":
                    effective_text = _LEGACY_LAUNCHER_ENV_ALLOWLIST_RE.sub('""', effective_text)
                matches = [m.group(0) for m in FORBIDDEN_PLATFORM_REGEX.finditer(effective_text)]
                if not matches:
                    continue
                if rel == "src/nerv/platform/projects.py" and lineno <= len(raw_lines):
                    raw_line = raw_lines[lineno - 1]
                    if _LEGACY_PROJECTS_TAXONOMY_RE.search(raw_line) and all(
                        m.lower() == "real2sim" for m in matches
                    ):
                        continue
                failures.append(
                    f"Forbidden keyword(s) {sorted(set(matches))} in {rel}:{lineno}"
                )
    return failures


def check_repo_hygiene(repo_root: Path) -> list[str]:
    failures: list[str] = []
    for directory, dirnames, _filenames in os.walk(repo_root):
        dirnames[:] = [d for d in dirnames if d not in (".git", "docs")]
        for dname in list(dirnames):
            if dname in FORBIDDEN_POLLUTION_DIRS or dname.startswith(".venv-"):
                rel = (Path(directory) / dname).relative_to(repo_root).as_posix()
                failures.append(f"Forbidden generated/cache directory in worktree: {rel}")
                dirnames.remove(dname)
    return failures


def run_checks(repo_root: Path, state_path: Path) -> dict[str, Any]:
    repo = repo_root.resolve()
    if not repo.is_dir():
        return {"ok": False, "failures": [f"repo_root does not exist: {repo}"]}
    if not state_path.is_file():
        return {"ok": False, "failures": [f"STATE.json not found: {state_path}"]}

    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "failures": [f"Failed to parse STATE.json: {exc}"]}

    g1_failures = check_g1_locked_files(repo, state)
    frozen_failures = check_frozen_contracts(repo, state)
    platform_failures = check_platform_cleanliness(repo)
    hygiene_failures = check_repo_hygiene(repo)

    all_failures = [*g1_failures, *frozen_failures, *platform_failures, *hygiene_failures]
    return {
        "ok": len(all_failures) == 0,
        "repo_root": str(repo),
        "state_path": str(state_path),
        "checks": {
            "g1_locked_files": "passed" if not g1_failures else "failed",
            "frozen_contracts": "passed" if not frozen_failures else "failed",
            "platform_cleanliness": "passed" if not platform_failures else "failed",
            "repo_hygiene": "passed" if not hygiene_failures else "failed",
        },
        "g1_locked_count": len(state.get("g1_locked_files_baseline_sha256") or {}),
        "frozen_contracts_count": len(state.get("frozen_contracts_sha256") or {}),
        "failures": all_failures,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify NERV 2.0.0 STATE.json locked hashes, platform cleanliness, and worktree hygiene."
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=None,
        help="Path to STATE.json (defaults to <repo-root>/docs/v2.0-program/STATE.json if present, else program STATE.json)",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Path to NERV repository worktree root",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    if args.state is not None:
        state_path = args.state
    else:
        local_state = args.repo_root.resolve() / "docs" / "v2.0-program" / "STATE.json"
        state_path = local_state if local_state.is_file() else DEFAULT_STATE_PATH

    result = run_checks(args.repo_root, state_path)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if result["ok"]:
            print(
                f"v2 program state check PASS: "
                f"{result['g1_locked_count']} G1 locked files, "
                f"{result['frozen_contracts_count']} frozen contracts, "
                f"platform clean, worktree clean."
            )
        else:
            print("v2 program state check FAIL:", file=sys.stderr)
            for item in result["failures"]:
                print(f"  - {item}", file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
