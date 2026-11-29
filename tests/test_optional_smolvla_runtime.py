"""Two managed products may implement the same provider without changing the ACT binding."""
import json
from pathlib import Path

import pytest

from nerv import installation, paths
from nerv.platform import module_jobs, runtime_management

ACT = "lerobot0.6.1"
SMOL = "lerobot0.6.1-smolvla"


def pointer(root, product, legacy=False):
    executable = root / "envs" / product / "test" / "bin" / "python"
    executable.parent.mkdir(parents=True)
    executable.touch()
    record = {"label": product, "python": str(executable), "provider": ACT, "version": "test"}
    if not legacy:
        record["product"] = product
    directory = root / "runtimes"
    directory.mkdir(exist_ok=True)
    for path in (directory / f"{product}.json", executable.parent.parent / "nerv-install.json"):
        path.write_text(json.dumps(record))
    return executable


def test_same_provider_isolated_pointers(tmp_path, monkeypatch):
    from nerv.platform import server
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path))
    monkeypatch.setattr(installation, "home", lambda: tmp_path)
    act = pointer(tmp_path, ACT, legacy=True)
    smol = pointer(tmp_path, SMOL)
    manifest = {"products": {product: {"label": product} for product in (ACT, SMOL)}}
    monkeypatch.setattr(installation, "read_manifest", lambda: (manifest, None))
    monkeypatch.setattr(module_jobs, "jobs", lambda: [])
    modules = {m["id"]: m for m in module_jobs.catalog()["modules"]}
    for product, executable in ((ACT, act), (SMOL, smol)):
        assert modules[product]["installed"] and not modules[product]["needs_repair"]
        assert modules[product]["installation_path"] == str(executable.parent.parent)
        assert server._setup_installation(product)["python"] == str(executable)
    assert server._setup_installation(ACT, str(smol))["product"] == SMOL
    # Corrupt just the optional pointer's receipt. The original ACT remains selectable.
    receipt = smol.parent.parent / "nerv-install.json"
    receipt.write_text(json.dumps({**json.loads(receipt.read_text()), "product": ACT}))
    with pytest.raises(server.HTTPException, match="Repair"):
        server._setup_installation(SMOL)
    assert server._setup_installation(ACT)["python"] == str(act)


def test_uninstalled_variant_never_resolves_to_base(tmp_path, monkeypatch):
    from nerv.platform import server
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path))
    monkeypatch.setattr(installation, "home", lambda: tmp_path)
    pointer(tmp_path, ACT)
    assert [r["product"] for r in runtime_management.installations()] == [ACT]
    with pytest.raises(server.HTTPException, match="Install"):
        server._setup_installation(SMOL)


def test_legacy_discovery_alias_cannot_mask_bound_act_or_register_a_variant(tmp_path, monkeypatch):
    from nerv.platform import server
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path))
    monkeypatch.setattr(installation, "home", lambda: tmp_path)
    act = pointer(tmp_path, ACT, legacy=True)
    directory = tmp_path / "runtimes"
    legacy = {"provider": ACT, "label": "Legacy alias", "python": str(act)}
    for name in ("00-legacy-alias", SMOL):
        (directory / f"{name}.json").write_text(json.dumps(legacy))
    assert runtime_management.installations().count(legacy) == 2
    assert set(runtime_management.installed_products()) == {ACT}
    assert server._setup_installation(ACT, str(act))["product"] == ACT
    with pytest.raises(server.HTTPException, match="Repair"):
        server._setup_installation(SMOL)


def test_optional_pointer_cannot_use_legacy_act_receipt(tmp_path, monkeypatch):
    from nerv.platform import server
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path))
    monkeypatch.setattr(installation, "home", lambda: tmp_path)
    act = pointer(tmp_path, ACT, legacy=True)
    pointer(tmp_path, SMOL)
    path = tmp_path / "runtimes" / f"{SMOL}.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "python": str(act)}))
    with pytest.raises(server.HTTPException, match="Repair"):
        server._setup_installation(SMOL)
    assert server._setup_installation(ACT)["python"] == str(act)


@pytest.mark.parametrize("change", ["missing_pointer_product", "wrong_digest", "missing_digest"])
def test_optional_source_pointer_and_receipt_must_match(tmp_path, monkeypatch, change):
    from nerv.platform import server
    monkeypatch.setattr(paths, "NERV_HOME", str(tmp_path))
    monkeypatch.setattr(installation, "home", lambda: tmp_path)
    smol = pointer(tmp_path, SMOL)
    path = tmp_path / "runtimes" / f"{SMOL}.json"
    receipt = smol.parent.parent / "nerv-install.json"
    record = {**json.loads(path.read_text()), "digest": "source-fingerprint"}
    verified = dict(record)
    if change == "missing_pointer_product":
        del record["product"]
    elif change == "wrong_digest":
        verified["digest"] = "other-source-fingerprint"
    else:
        del verified["digest"]
    path.write_text(json.dumps(record))
    receipt.write_text(json.dumps(verified))
    with pytest.raises(server.HTTPException, match="Repair"):
        server._setup_installation(SMOL)


def test_components_manifest_advertises_distinct_optional_install():
    components = json.loads((Path(__file__).resolve().parents[1] / "release/components.json").read_text())["components"]
    assert "extras" not in components["driver-lerobot"]
    assert components["driver-lerobot"]["provider"] == ACT
    assert components["driver-lerobot-smolvla"]["provider"] == ACT
    assert components["driver-lerobot-smolvla"]["extras"] == {"nerv-runtime-lerobot": "[smolvla]"}
    assert components["driver-lerobot-smolvla"]["verify_module"].endswith(".smolvla_install_check")
