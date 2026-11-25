"""Tests for generic WorldSpec/BusEndpoint command & env extension hooks and LeKiwi registration."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import textwrap

import pytest

from nerv import paths
from nerv.platform.launcher import Launcher, _expand_env_map
from nerv.platform.registry import Registry
from nerv.platform.registry.compat import check
from nerv.platform.registry.schema import BodySpec, BusEndpoint, WorldSpec


def test_schema_accepts_generic_env_and_command_hooks():
    ep = BusEndpoint(kind="ros2", provider="ros2", env={"CUSTOM_KEY": "val"})
    assert ep.env == {"CUSTOM_KEY": "val"}

    world = WorldSpec(
        name="custom-world",
        kind="sim",
        engine="mujoco",
        command=["{python}", "-m", "example", "--port", "{port}"],
        env={"CUSTOM_FLAG": "1"},
    )
    assert world.command == ["{python}", "-m", "example", "--port", "{port}"]
    assert world.env == {"CUSTOM_FLAG": "1"}


def test_expand_env_map_handles_set_unset_and_default(monkeypatch):
    monkeypatch.setenv("NERV_TEST_SET_VAR", "42")
    monkeypatch.delenv("NERV_TEST_UNSET_VAR", raising=False)
    expanded = _expand_env_map(
        {
            "STATIC": "/opt/example",
            "FROM_ENV": "${NERV_TEST_SET_VAR}",
            "OMITTED_IF_UNSET": "${NERV_TEST_UNSET_VAR}",
            "WITH_DEFAULT": "${NERV_TEST_UNSET_VAR:-fallback}",
            "SET_OVERRIDES_DEFAULT": "${NERV_TEST_SET_VAR:-fallback}",
        }
    )
    assert expanded == {
        "STATIC": "/opt/example",
        "FROM_ENV": "42",
        "WITH_DEFAULT": "fallback",
        "SET_OVERRIDES_DEFAULT": "42",
    }
    assert "OMITTED_IF_UNSET" not in expanded


def test_lekiwi_bodies_registered_and_compatible_with_city_sandbox():
    reg = Registry()
    assert "city-sandbox" in reg.worlds
    world = reg.world("city-sandbox")
    assert world.command and world.env

    for body_name, expected_family in (
        ("mobile-lekiwi", "mobile_base"),
        ("mobile-manipulator-lekiwi", "mobile_manipulator"),
    ):
        assert body_name in reg.bodies
        body = reg.body(body_name)
        assert body.family == expected_family
        assert body.guidance
        assert body.buses["sim"].kind == "ros2"
        assert body.buses["sim"].provider == "ros2"
        assert body.buses["sim"].verified is True
        assert body.buses["sim"].env
        assert body.buses["real"].kind == "ros2"
        assert body.buses["real"].provider == "ros2"
        assert body.buses["real"].verified is False
        ok, reason = check(world, body)
        assert ok, f"{body_name} should be compatible with city-sandbox: {reason}"


def test_real_lekiwi_refused_without_supervised_acceptance():
    reg = Registry()
    launcher = Launcher(reg)
    body = reg.body("mobile-lekiwi")
    with pytest.raises(RuntimeError, match="unverified"):
        launcher.ensure_runtime(body, "real")


def _write_echo_server_script(script_path: Path) -> None:
    script_path.write_text(
        textwrap.dedent(
            """\
            import argparse, json, os
            from http.server import BaseHTTPRequestHandler, HTTPServer

            ap = argparse.ArgumentParser()
            ap.add_argument("--host", required=True)
            ap.add_argument("--port", type=int, required=True)
            ap.add_argument("--configuration", default="")
            ap.add_argument("--world", default="")
            args = ap.parse_args()

            payload = {
                "ok": True,
                "node": "world",
                "epoch": "test-epoch-1",
                "launch_token": os.environ.get("NERV_LAUNCH_TOKEN", ""),
                "received_args": vars(args),
                "received_env": {
                    "CUSTOM_EXT_VAR": os.environ.get("CUSTOM_EXT_VAR", ""),
                    "LD_LIBRARY_PATH": os.environ.get("LD_LIBRARY_PATH", ""),
                    "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
                    "DYNAMIC_REF": os.environ.get("DYNAMIC_REF", ""),
                },
                "configuration_exists": bool(args.configuration and os.path.isfile(args.configuration)),
            }

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                def log_message(self, *a):
                    pass

            HTTPServer((args.host, args.port), Handler).serve_forever()
            """
        ),
        encoding="utf-8",
    )


def test_launcher_world_command_and_env_for_both_single_and_shared_worlds(tmp_path, monkeypatch):
    script = tmp_path / "fake_world_server.py"
    _write_echo_server_script(script)
    monkeypatch.setenv("NERV_TEST_DYNAMIC", "hello-dynamic")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/existing/lib")

    world = WorldSpec(
        name="custom-sim",
        kind="sim",
        engine="mujoco",
        assets_root=str(tmp_path),
        supports={"demo-body": "arena.xml"},
        command=[
            "{python}",
            str(script),
            "--host",
            "{host}",
            "--port",
            "{port}",
            "--world",
            "{world}",
            "--configuration",
            "{configuration}",
        ],
        env={
            "CUSTOM_EXT_VAR": "world-ok",
            "LD_LIBRARY_PATH": "/extra/lib",
            "PYTHONPATH": "/extra/site-packages",
            "DYNAMIC_REF": "${NERV_TEST_DYNAMIC}",
            "UNSET_REF": "${NERV_TEST_DEFINITELY_UNSET_XYZ}",
        },
    )
    body = BodySpec(
        name="demo-body",
        family="mobile_base",
        buses={"sim": {"kind": "custom", "provider": "builtin", "verified": True}},
    )

    launcher = Launcher(Registry(roots=[paths.REPO_ROOT]))
    launcher.log_dir = str(tmp_path / "logs")
    os.makedirs(launcher.log_dir, exist_ok=True)
    try:
        h1 = launcher.ensure_world(world, body)
        assert h1 is not None and h1.alive()
        assert h1.meta["configuration_exists"] is True
        assert h1.meta["received_args"]["world"] == "custom-sim"
        assert h1.meta["received_env"]["CUSTOM_EXT_VAR"] == "world-ok"
        assert h1.meta["received_env"]["DYNAMIC_REF"] == "hello-dynamic"
        assert "/existing/lib" in h1.meta["received_env"]["LD_LIBRARY_PATH"]
        assert "/extra/lib" in h1.meta["received_env"]["LD_LIBRARY_PATH"]
        assert "/extra/site-packages" in h1.meta["received_env"]["PYTHONPATH"]

        h2 = launcher.ensure_shared_world(
            world,
            body,
            {
                "world_instance_id": "world_test_custom",
                "topology_revision": 1,
                "arena": str(tmp_path / "arena.xml"),
                "physics": {},
                "roster": [{"robot_instance_id": "robot_1", "spawn": {"x": 0, "y": 0, "z": 0, "yaw": 0}}],
            },
        )
        assert h2.alive()
        assert h2.meta["configuration_exists"] is True
        assert h2.meta["received_env"]["CUSTOM_EXT_VAR"] == "world-ok"
        assert "world:world_test_custom/robot_1" in launcher.nodes
    finally:
        launcher.stop_all()


def test_launcher_ensure_runtime_passes_bus_env(tmp_path, monkeypatch):
    from nerv_runtime_sdk.contracts import CONTROL_TRANSPORT, PROTOCOL_MAJOR

    captured: dict = {}
    launcher = Launcher(Registry(roots=[paths.REPO_ROOT]))
    monkeypatch.setattr(launcher, "_free_port", lambda: 18999)

    def fake_spawn(key, kind, py, args, url, extra_env=None, **kwargs):
        captured["key"] = key
        captured["py"] = py
        captured["args"] = args
        captured["extra_env"] = dict(extra_env or {})
        from nerv.platform.launcher import NodeHandle

        h = NodeHandle(
            kind=kind,
            name=key,
            url=url,
            meta={"protocol_major": PROTOCOL_MAJOR, "control_transport": CONTROL_TRANSPORT},
        )
        launcher.nodes[key] = h
        return h

    monkeypatch.setattr(launcher, "_spawn", fake_spawn)
    monkeypatch.setenv("NERV_TEST_BUS_DOMAIN", "77")
    body = BodySpec(
        name="custom-bot",
        family="mobile_base",
        buses={
            "sim": {
                "kind": "custom",
                "provider": "custom-prov",
                "verified": True,
                "python": sys.executable,
                "env": {
                    "CUSTOM_BUS_VAR": "from-bus",
                    "CUSTOM_DOMAIN": "${NERV_TEST_BUS_DOMAIN}",
                    "OMITTED_VAR": "${NERV_TEST_UNSET_999}",
                },
            }
        },
    )
    handle = launcher.ensure_runtime(body, "sim", defer_prepare=True)
    assert handle.name == "body:custom-bot"
    assert captured["extra_env"]["CUSTOM_BUS_VAR"] == "from-bus"
    assert captured["extra_env"]["CUSTOM_DOMAIN"] == "77"
    assert "OMITTED_VAR" not in captured["extra_env"]


def test_resolve_command_merges_extra_path_with_system_path(tmp_path, monkeypatch):
    extra_dir = tmp_path / "extra_bin"
    sys_dir = tmp_path / "sys_bin"
    extra_dir.mkdir()
    sys_dir.mkdir()
    sys_tool = sys_dir / "demo-world-tool"
    sys_tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sys_tool.chmod(0o755)

    monkeypatch.setenv("PATH", str(sys_dir) + os.pathsep + os.environ.get("PATH", ""))
    launcher = Launcher(Registry(roots=[paths.REPO_ROOT]))
    exe, args, _check_py = launcher._resolve_command(
        ["demo-world-tool", "--port", "{port}"],
        sys.executable,
        {"port": "8120"},
        extra_env={"PATH": str(extra_dir)},
    )
    assert exe == str(sys_tool)
    assert args == ["--port", "8120"]
