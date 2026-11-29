"""End-to-end World Packs v2, built-in tabletop plugin, G1 aux_models, and 6-robot showroom tests."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import zipfile

from fastapi.testclient import TestClient
import pytest

from nerv import paths, world_packs
from nerv.brain_core.worlds import source_revision
from nerv.platform.registry import Registry
from nerv.world.configuration import build_instance

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "nerv-assets"
G1_XML_SHA256 = "2170db4ad90406d45ed71a8df3083ab1200c263b1f40d0ec15f7198e320e02a5"

_pkg_spec = importlib.util.spec_from_file_location("package_scene", ROOT / "scripts" / "package_scene.py")
package_scene = importlib.util.module_from_spec(_pkg_spec)
_pkg_spec.loader.exec_module(package_scene)


def _build_pack(tmp_path: Path, world_id: str) -> tuple[Path, dict]:
    recipe = json.loads((ROOT / "release" / "world-packs" / f"{world_id}.json").read_text(encoding="utf-8"))
    out_zip = tmp_path / f"{world_id}-pack.zip"
    report = package_scene.pack_world_pack(ASSETS, recipe, out_zip, repo_root=ROOT)
    return out_zip, report


def test_tabletop_workbench_world_pack_is_pure_data_and_builds_all_four_presets(tmp_path, monkeypatch):
    import mujoco

    archive, report = _build_pack(tmp_path, "tabletop-workbench")
    assert report["id"] == "tabletop-workbench"
    with zipfile.ZipFile(archive) as z:
        assert not any(name.endswith(".py") for name in z.namelist())

    home = tmp_path / "isolated-home"
    pointer = world_packs.install_pack(home, archive, expected_sha256=report["sha256"])
    assert (home / "world-packs" / "tabletop-workbench.json").is_file()
    # Critical invariant: NEVER create $NERV_HOME/worlds/.
    assert not (home / "worlds").exists()

    # Load strictly via isolated Registry with zero NERV_REGISTRY_PATHS and zero checkout assets!
    monkeypatch.setattr(paths, "NERV_HOME", str(home))
    monkeypatch.delenv("NERV_REGISTRY_PATHS", raising=False)
    empty_reg = tmp_path / "host-registry"
    empty_reg.mkdir()
    reg = Registry(roots=[str(empty_reg)])
    assert "tabletop-workbench" in reg.worlds
    spec = reg.world("tabletop-workbench")
    assert spec.cover == "/api/worlds/tabletop-workbench/media/cover.webp"
    assert spec.asset["kind"] == "world_pack"
    assert spec.asset["pack_sha256"] == pointer["pack_sha256"]
    assert spec.required_capabilities == ["sim:mujoco"]

    # Fast-path source_revision works without rescanning files.
    rev = source_revision(spec)
    assert rev["sha256"] == pointer["revision"]

    # Verify built-in nerv.world.plugins.tabletop_workbench builds all 4 presets + bench sizes from pure data!
    for preset, extra in (
        ("pick-place", {"snack": "cloth", "table_size": "standard"}),
        ("sort-snacks", {"chips": "cookie_box", "cookies": "soft_snack", "drink": "drink_can"}),
        ("hanoi-five", {"table_size": "compact"}),
        ("empty", {"table_size": "large"}),
    ):
        req_dir = tmp_path / f"req-{preset}"
        req_dir.mkdir()
        req = req_dir / "request.json"
        req.write_text(json.dumps({"values": {"preset": preset, **extra}, "body": "arm-lerobot-so101"}))
        xml_path, receipt = build_instance(spec, req, body_name="arm-lerobot-so101")
        assert Path(xml_path).is_file()
        assert receipt["configuration"]["preset"] == preset
        assert "scene_controls" in receipt
        model = mujoco.MjModel.from_xml_path(xml_path)
        assert model.nq > 0 and model.nu > 0

    # Verify World Pack media endpoint serves cover & preset images.
    from nerv.platform import server
    monkeypatch.setattr(server.nerv, "registry", reg)
    client = TestClient(server.app)
    for fname in ("cover.webp", "preset-hanoi-five.webp"):
        resp = client.get(f"/api/worlds/tabletop-workbench/media/{fname}")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/webp"


def test_apt_world_pack_preserves_g1_xml_sha256_and_scene_profile(tmp_path, monkeypatch):
    archive, report = _build_pack(tmp_path, "apt")
    home = tmp_path / "home"
    pointer = world_packs.install_pack(home, archive, expected_sha256=report["sha256"])
    pack_dir = Path(pointer["path"])

    g1_xml = pack_dir / "robots" / "g1" / "g1.xml"
    assert g1_xml.is_file()
    assert hashlib.sha256(g1_xml.read_bytes()).hexdigest() == G1_XML_SHA256
    assert (pack_dir / "robots" / "g1" / "meshes").is_dir()

    monkeypatch.setattr(paths, "NERV_HOME", str(home))
    empty_reg = tmp_path / "empty-reg"
    empty_reg.mkdir()
    reg = Registry(roots=[str(empty_reg)])
    apt = reg.world("apt")
    assert apt.scene_profile == "apt"
    assert "humanoid-unitree-g1" in apt.supports
    # Pure-data World Packs must materialize checkout layout.py spawns into numeric x/y/yaw + presets.
    assert apt.spawn.get("source") != "layout"
    assert isinstance(apt.spawn.get("x"), (int, float))
    assert isinstance(apt.spawn.get("y"), (int, float))
    assert isinstance(apt.spawn.get("yaw"), (int, float))
    assert isinstance(apt.spawn.get("presets"), list) and len(apt.spawn["presets"]) >= 2
    from nerv.platform.spawns import resolve_spawns
    from types import SimpleNamespace
    resolved = resolve_spawns(SimpleNamespace(registry=reg), "apt")
    assert len(resolved["presets"]) >= 2


def test_city_sandbox_world_pack_supports_lekiwi_and_kite1_with_ros2_capabilities(tmp_path, monkeypatch):
    archive, report = _build_pack(tmp_path, "city-sandbox")
    home = tmp_path / "home"
    pointer = world_packs.install_pack(home, archive, expected_sha256=report["sha256"])
    pack_dir = Path(pointer["path"])
    for body_name in ("mobile-lekiwi", "mobile-manipulator-lekiwi", "drone-kite1"):
        meta_json = pack_dir / "arenas" / f"{body_name}.json"
        assert meta_json.is_file(), f"Missing sidecar metadata next to arenas/{body_name}.xml"
        meta = json.loads(meta_json.read_text(encoding="utf-8"))
        assert meta.get("scene") == "city-sandbox"

    monkeypatch.setattr(paths, "NERV_HOME", str(home))
    empty_reg = tmp_path / "empty-reg"
    empty_reg.mkdir()
    reg = Registry(roots=[str(empty_reg)])
    city = reg.world("city-sandbox")
    assert set(city.supports) == {"mobile-lekiwi", "mobile-manipulator-lekiwi", "drone-kite1"}
    assert set(city.required_capabilities) == {"sim:mujoco", "sim:mujoco-ros2-bridge", "bus:ros2"}


def test_world_pack_catalog_install_cli_and_storage_api(tmp_path, monkeypatch):
    from nerv.platform import cli, server

    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    recipe = json.loads((ROOT / "release" / "world-packs" / "tabletop-workbench.json").read_text(encoding="utf-8"))
    zip_name = "tabletop-workbench-1.0.0.zip"
    zip_path = bundle_dir / zip_name
    report = package_scene.pack_world_pack(ASSETS, recipe, zip_path, repo_root=ROOT)
    entry = {
        **recipe,
        "archive": {
            "name": zip_name,
            "bytes": report["bytes"],
            "sha256": report["sha256"],
            "url": f"https://github.com/Yanshi-Robotics/nerv-assets/releases/download/worlds-v1.0.0/{zip_name}",
        },
    }
    manifest_path = bundle_dir / "manifest-v2.json"
    manifest_path.write_text(json.dumps({"schema": 2, "version": "1.0.0", "world_catalog": [entry]}), encoding="utf-8")

    # Reject non-official release origin URLs.
    bad_entry = {**entry, "archive": {**entry["archive"], "url": f"https://example.com/{zip_name}"}}
    with pytest.raises(ValueError, match="official nerv-assets"):
        world_packs.validate_catalog_entry(bad_entry, require_archive=True)

    home = tmp_path / "cli-home"
    home.mkdir()
    assert cli.main([
        "worlds", "install-pack", "tabletop-workbench",
        "--home", str(home), "--manifest", str(manifest_path), "--bundle", str(bundle_dir),
    ]) == 0
    installed = world_packs.list_installed_packs(home)
    assert [row["id"] for row in installed] == ["tabletop-workbench"]

    monkeypatch.setattr(paths, "NERV_HOME", str(home))
    (home / "manifest-v2.json").write_text(manifest_path.read_text(encoding="utf-8"), encoding="utf-8")
    client = TestClient(server.app)
    resp = client.get("/api/storage/world-packs")
    assert resp.status_code == 200
    body = resp.json()
    assert body["catalog"][0]["id"] == "tabletop-workbench"
    assert body["catalog"][0]["installed"] is True
    assert len(body["installed"]) == 1

    assert cli.main(["worlds", "remove-pack", "tabletop-workbench", "--home", str(home)]) == 0
    assert world_packs.list_installed_packs(home) == []


def test_world_pack_rejects_code_files_and_tampering(tmp_path):
    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as z:
        z.writestr("world-pack.json", json.dumps({"schema": 2, "id": "evil", "files": {"evil.py": {"sha256": "0" * 64}}}))
        z.writestr("evil.py", "print('nope')\n")
    with pytest.raises(ValueError, match="forbidden"):
        world_packs.install_pack(tmp_path / "home", bad_zip)

    archive, report = _build_pack(tmp_path, "tabletop-workbench")
    with pytest.raises(ValueError, match="checksum"):
        world_packs.install_pack(tmp_path / "home", archive, expected_sha256="0" * 64)


def test_all_six_robots_have_complete_showroom_assets_and_licenses():
    robots_dir = ROOT / "frontend" / "public" / "robots"
    expected = {
        "g1": "model.glb",
        "go2": "model.glb",
        "kite1": "model.glb",
        "lekiwi-base": "model.glb",
        "lekiwi-full": "model.glb",
        "so101": "so101.glb",
    }
    for folder, glb in expected.items():
        d = robots_dir / folder
        for fname in (glb, "poster.webp", "view.json", "NOTICE.md", "LICENSE"):
            assert (d / fname).is_file(), f"Missing showroom file: {folder}/{fname}"
