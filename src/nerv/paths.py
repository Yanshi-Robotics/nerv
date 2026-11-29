"""Where things live on disk — the single place that knows.

Runs from a source checkout or an installed wheel. User data always lives under
``NERV_HOME`` (default ``~/.nerv``); code and bundled assets stay in the installation.
Nothing here imports the rest of ``nerv``.
"""
from __future__ import annotations

import json
import os

_PKG = os.path.dirname(os.path.abspath(__file__))          # .../src/nerv
_SRC = os.path.dirname(_PKG)                               # .../src
REPO_ROOT = os.path.dirname(_SRC)                          # repository root in a checkout

NERV_HOME = os.environ.get("NERV_HOME") or os.path.join(os.path.expanduser("~"), ".nerv")
TRUST_FILE = os.path.join(NERV_HOME, "trust.json")


def node_coordination_dir() -> str:
    """All custom homes of this OS user share one TCP allocation lock."""
    return os.path.join(os.path.expanduser("~"), ".nerv", "coordination")


_IN_CHECKOUT = os.path.isfile(os.path.join(REPO_ROOT, "pyproject.toml"))
DATA_ROOT = NERV_HOME

CACHE_DIR = os.path.join(DATA_ROOT, ".cache")
LOGS_DIR = os.path.join(DATA_ROOT, "logs")
MEMORY_DIR = os.path.join(DATA_ROOT, "memory")
SESSIONS_DIR = os.path.join(MEMORY_DIR, "sessions")
ENV_FILE = os.path.join(DATA_ROOT, ".env")

# All source, installed and external asset registries use nerv-assets/.
# Add external roots with NERV_REGISTRY_PATHS (os.pathsep-separated).
REGISTRY_ROOT = REPO_ROOT if _IN_CHECKOUT else os.path.join(_PKG, "registry")


def web_root(home: str | None = None) -> str:
    """Locate the static web UI directory (decoupled from the Python wheel in 0.9.9+)."""
    override = os.environ.get("NERV_WEB_ROOT", "").strip()
    if override and os.path.isdir(override):
        return override
    if _IN_CHECKOUT:
        return os.path.join(REPO_ROOT, "frontend", "out")
    active_file = os.path.join(home or NERV_HOME, "active.json")
    if os.path.isfile(active_file):
        try:
            active = json.loads(open(active_file, encoding="utf-8").read())
            candidate = str(active.get("web_root") or "").strip()
            if candidate and os.path.isdir(candidate):
                return candidate
        except (OSError, ValueError):
            pass
    return os.path.join(_PKG, "web")


WEB_ROOT = web_root()
BODIES_DIR = os.path.join(REGISTRY_ROOT, "bodies")


def world_registry_dir(root: str | os.PathLike[str]) -> str:
    """Use the current asset layout and reject pre-release world directories."""
    if os.path.isdir(os.path.join(root, "worlds")):
        raise ValueError("Legacy worlds/ registries are unsupported; reinstall assets using nerv-assets/.")
    return os.path.join(root, "nerv-assets")


WORLDS_DIR = world_registry_dir(REGISTRY_ROOT)
TOOLS_DIR = os.path.join(REGISTRY_ROOT, "tools")
