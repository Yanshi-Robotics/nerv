"""Tests for NERV 1.0.0 AI-native control plane, policy mirror support, Workspace MCP, and CLI."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from nerv import __version__, policy_sources
from nerv.platform import cli
from nerv.platform.mcp_workspace import WORKSPACE_TOOLS, WorkspaceBridge


def test_version_is_1_0_0():
    assert __version__ == "1.2.1"


def test_policy_sources_honors_https_hf_endpoint_and_rejects_bad_urls(monkeypatch):
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    assert policy_sources.hub_endpoint() == "https://huggingface.co"

    monkeypatch.setenv("HF_ENDPOINT", "https://hf-mirror.com/")
    assert policy_sources.hub_endpoint() == "https://hf-mirror.com"
    assert policy_sources.repository("https://hf-mirror.com/yanshi-robotics/g1-29dof-turn") == (
        "yanshi-robotics/g1-29dof-turn"
    )

    # Non-HTTPS or path-bearing HF_ENDPOINT must be rejected.
    for bad in ("http://hf-mirror.com", "https://hf-mirror.com/subpath", "https://hf-mirror.com?x=1", "not-a-url"):
        monkeypatch.setenv("HF_ENDPOINT", bad)
        with pytest.raises(ValueError, match="HF_ENDPOINT"):
            policy_sources.hub_endpoint()


def test_policy_sources_resolve_uses_mirror_endpoint(monkeypatch):
    monkeypatch.setenv("HF_ENDPOINT", "https://hf-mirror.com")
    commit = "a" * 40
    monkeypatch.setattr(
        policy_sources,
        "read_metadata",
        lambda path, token=None: json.dumps(
            {
                "sha": commit,
                "private": False,
                "siblings": [
                    {"rfilename": "policy.onnx", "lfs": {"sha256": "b" * 64, "size": 512}},
                ],
            }
        ).encode(),
    )
    plan = policy_sources.resolve("yanshi-robotics/demo-policy", commit)
    assert plan["files"][0]["url"] == f"https://hf-mirror.com/yanshi-robotics/demo-policy/resolve/{commit}/policy.onnx"


def test_ai_guide_endpoints_and_ui_focus_monotonic(tmp_path, monkeypatch):
    from nerv import paths
    from nerv.platform import server

    monkeypatch.setenv("NERV_HOME", str(tmp_path))
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path))

    client = TestClient(server.app)

    # 1. /llms.txt
    r_llms = client.get("/llms.txt")
    assert r_llms.status_code == 200
    assert "text/plain" in r_llms.headers.get("content-type", "")
    assert "NERV 1.2.1" in r_llms.text
    assert "nerv mcp --workspace" in r_llms.text
    assert "Authorization:" not in r_llms.text
    assert "task_update" not in r_llms.text

    # 2. /api/ai/manifest
    r_manifest = client.get("/api/ai/manifest")
    assert r_manifest.status_code == 200
    manifest = r_manifest.json()
    assert manifest["version"] == "1.2.1"
    assert manifest["schema"] == 1
    assert manifest["disk_layout"]
    assert set(manifest["mcp"]["workspace"]["tools"]) == set(WORKSPACE_TOOLS.keys())
    assert "Authorization:" not in json.dumps(manifest)

    # 3. /api/ui/focus monotonic sequence & validation
    initial = client.get("/api/ui/focus").json()
    r1 = client.post("/api/ui/focus", json={"route": "worlds/apt", "source": "test"})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["route"] == "worlds/apt"
    assert d1["seq"] == initial["seq"] + 1

    r2 = client.post("/api/ui/focus", json={"route": "#robots/so101-arm", "source": "test"})
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["route"] == "robots/so101-arm"
    assert d2["seq"] == d1["seq"] + 1

    # Reject path traversal and bearer-auth attempts.
    assert client.post("/api/ui/focus", json={"route": "../etc/passwd"}).status_code == 400
    assert (
        client.post(
            "/api/ui/focus",
            json={"route": "home"},
            headers={"Authorization": "Bearer secret"},
        ).status_code
        == 403
    )


def test_workspace_mcp_bridge_lifecycle_hardware_safety_and_token_redaction(tmp_path, monkeypatch):
    from nerv import paths
    from nerv.platform import project_api, server

    monkeypatch.setenv("NERV_HOME", str(tmp_path))
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path))
    # Reset cached per-home ProjectService/BrainCore on server.nerv so test writes strictly inside tmp_path.
    monkeypatch.setattr(project_api, "_services", {}, raising=False)
    if hasattr(server.nerv, "_project_services"):
        monkeypatch.delattr(server.nerv, "_project_services", raising=False)

    async def scenario():
        transport = httpx.ASGITransport(app=server.app)
        bridge = WorkspaceBridge(root=tmp_path, base_url="http://127.0.0.1:8170", transport=transport)
        try:
            st = await bridge.call("nerv_status")
            assert st["status"]["version"] == "1.2.1"

            reg = await bridge.call("nerv_registry")
            assert reg["bodies"] and reg["worlds"]
            lib = await bridge.call("nerv_library_status")
            assert lib["disk_layout"]

            # Create a real-hardware project and prove nerv_project_launch_sim strictly refuses it.
            real_body = next(b["name"] for b in reg["bodies"] if (b.get("buses") or {}).get("real", {}).get("enabled"))
            created_real = await bridge.call(
                "nerv_project_create",
                {
                    "name": "Physical Safety Guard Test",
                    "robot": real_body,
                    "world": "real-world",
                    "mode": "real",
                },
            )
            real_pid = created_real["id"]
            with pytest.raises(ValueError, match="hardware_connect_required"):
                await bridge.call("nerv_project_launch_sim", {"project_id": real_pid})

            # Quick-pair an agent to the project and prove raw bearer token is redacted.
            paired = await bridge.call(
                "nerv_agent_quick_pair",
                {"name": "workspace-test-agent", "mode": "attach", "project_id": real_pid},
            )
            assert "token" not in paired
            assert paired["token_redacted"] is True
            cid = paired["connection"]["id"]

            conns = await bridge.call("nerv_agent_connections_list")
            assert any(c["id"] == cid for c in conns["connections"])

            revoked = await bridge.call("nerv_agent_connection_revoke", {"connection_id": cid})
            is_revoked = bool(revoked.get("revoked") or (revoked.get("connection") or {}).get("revoked"))
            assert is_revoked is True

            # Focus browser showcase via Workspace MCP.
            focused = await bridge.call("nerv_ui_focus", {"route": "for-ai"})
            assert focused["route"] == "for-ai"
            assert focused["source"] == "workspace-mcp"

            # Create, list, and delete a simulation world instance against the real router
            # (guards against 'world' vs 'scene' API key drift).
            sim_world = next((w for w in reg["worlds"] if w.get("kind") == "sim" and w.get("supports")), None)
            if sim_world is not None:
                sim_robot = next(iter(sim_world["supports"]))
                created_world = await bridge.call(
                    "nerv_world_create",
                    {"world": sim_world["name"], "robot_profile": sim_robot, "max_robots": 1},
                )
                wid = created_world["world_instance_id"]
                listed_worlds = await bridge.call("nerv_worlds_list")
                assert any(w["world_instance_id"] == wid for w in listed_worlds["worlds"])
                deleted_world = await bridge.call("nerv_world_delete", {"world_instance_id": wid})
                assert deleted_world.get("ok") is True or deleted_world.get("deleted") is True

            # End reserved run and clean up project.
            await bridge.call("nerv_project_stop", {"project_id": real_pid})
            deleted = await bridge.call("nerv_project_delete", {"project_id": real_pid})
            assert deleted["ok"] is True
        finally:
            await bridge.close()
            project_api.shutdown(server.nerv)

    asyncio.run(scenario())


def test_cli_1_0_0_subcommands_offline(tmp_path, capsys):
    # nerv status offline
    rc = cli.main(["status", "--home", str(tmp_path)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["running"] is False
    assert out["version"] == "1.2.1"

    # nerv policy list
    rc = cli.main(["policy", "list", "--home", str(tmp_path)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["policies"] == []

    # nerv policy catalog
    rc = cli.main(["policy", "catalog"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert isinstance(out["policies"], list)
    assert any(p["id"] == "g1-29dof-turn" for p in out["policies"])

    # nerv projects list & worlds list offline
    assert cli.main(["projects", "list", "--home", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert cli.main(["worlds", "list", "--home", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == []
