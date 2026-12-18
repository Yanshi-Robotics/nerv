import os
import socket
import sys
import threading
import time

import httpx
import pytest


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(app, port: int):
    """Run a FastAPI app on a background thread; returns (server, thread) after /health answers."""
    import uvicorn
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    srv = uvicorn.Server(cfg)
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                return srv, th
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError("server did not come up")


_EGL_ENV_KEYS = (
    "MUJOCO_GL",
    "MUJOCO_EGL_DEVICE_ID",
    "LIBGL_ALWAYS_SOFTWARE",
    "NERV_RENDER_MODE",
)


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, tmp_path_factory, monkeypatch):
    saved_egl = {key: os.environ.get(key) for key in _EGL_ENV_KEYS}
    rendering_mod = sys.modules.get("nerv.world.rendering")
    saved_backend = rendering_mod._ACTIVE_BACKEND if rendering_mod is not None else None
    monkeypatch.delenv("NERV_STORAGE_HOME", raising=False)
    monkeypatch.setenv("NERV_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("NERV_TRUST_ALL", "1")
    monkeypatch.setenv("NERV_SESSION_ROOT", str(tmp_path / "sessions"))
    from nerv import paths
    from nerv.platform.session import log
    # Tests share a suite-local allocation mutex, never the installed Host's
    # user-home lock. The production path stays shared across all channels.
    monkeypatch.setattr(paths, "node_coordination_dir",
                        lambda: str(tmp_path_factory.getbasetemp() / "coordination"))
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(paths, "DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(paths, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(paths, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(log, "_DIR", str(tmp_path / "logs" / "sessions"))
    try:
        yield
    finally:
        for key, value in saved_egl.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        mod = sys.modules.get("nerv.world.rendering")
        if mod is not None:
            mod._ACTIVE_BACKEND = saved_backend if saved_backend is not None else "uninitialized"
