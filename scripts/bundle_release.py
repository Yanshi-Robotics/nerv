"""Package official modular components, web assets, and checksums after building wheels. Never publishes."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "temp/release"


def write_member(archive, name, content):
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    archive.writestr(info, content)


def canonical_wheel(source, target):
    """Ignore build-host timestamps, modes and cached source-wheel metadata."""
    with zipfile.ZipFile(source) as wheel:
        contents = [(name, wheel.read(name)) for name in sorted(wheel.namelist())]
    with zipfile.ZipFile(target, "w") as wheel:
        for name, content in contents:
            write_member(wheel, name, content)


def package_web_assets(web_dir: Path, archive_path: Path) -> dict:
    """Pack decoupled static frontend export into a deterministic zip archive."""
    if not (web_dir / "index.html").is_file():
        raise ValueError(f"Static web export missing index.html at {web_dir}")
    files = sorted(p for p in web_dir.rglob("*") if p.is_file() and not p.is_symlink())
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as z:
        for path in files:
            rel = path.relative_to(web_dir).as_posix()
            write_member(z, rel, path.read_bytes())
    raw = archive_path.read_bytes()
    return {
        "archive": archive_path.name,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
    }


def package_host_body(body: dict) -> dict:
    """Package a robot body.yaml for the Host wheel.

    Preserves both ``buses.sim`` and ``buses.real`` declarations and all
    ``managed:*`` policy skills, while stripping checkout-local file-backed
    skills (such as ``artifacts/snack_into_box/artifact.json``).
    """
    packaged = copy.deepcopy(body)
    skills = {}
    for name, skill in (packaged.get("skills") or {}).items():
        if not isinstance(skill, dict):
            continue
        policy = str(skill.get("policy") or "")
        manifest = str(skill.get("manifest") or "")
        if manifest:
            continue
        if policy and not policy.startswith("managed:"):
            continue
        skills[name] = skill
    packaged["skills"] = skills
    return packaged


def load_components(root: Path = ROOT) -> dict:
    return json.loads((root / "release" / "components.json").read_text(encoding="utf-8"))


def bundle(output=None):
    OUT = Path(output) if output is not None else ROOT / "temp/release"
    sys.path.insert(0, str(ROOT / "src"))
    from nerv._version import __version__

    OUT.mkdir(parents=True, exist_ok=True)
    versions = {"nerv": __version__}
    for package in (
        "nerv-runtime-sdk",
        "nerv-runtime-lerobot",
        "nerv-runtime-ros2",
        "nerv-bridge-mujoco-ros2",
    ):
        metadata = tomllib.loads((ROOT / "packages" / package / "pyproject.toml").read_text(encoding="utf-8"))
        versions[package.replace("-", "_")] = metadata["project"]["version"]

    wheels = []
    for package, version in versions.items():
        matches = list((OUT / "wheels").glob(f"{package}-{version}-*.whl"))
        if len(matches) != 1:
            raise ValueError(f"Expected one {package} {version} wheel, found {len(matches)}")
        wheels.extend(matches)

    names: dict[str, str] = {}
    for path in wheels:
        canonical_wheel(path, OUT / path.name)
        names[path.name.split("-", 1)[0]] = path.name

    motor_driver = next(OUT.glob("feetech_servo_sdk-1.0.0-*.whl")).name
    canonical_wheel(OUT / motor_driver, OUT / motor_driver)
    names["feetech_servo_sdk"] = motor_driver
    docopt = next(OUT.glob("docopt-0.6.2-*.whl")).name
    canonical_wheel(OUT / docopt, OUT / docopt)
    names["docopt"] = docopt

    web_assets = package_web_assets(ROOT / "frontend" / "out", OUT / f"nerv-web-{__version__}.zip")

    components_doc = load_components(ROOT)
    products: dict[str, dict] = {}
    for comp_id, spec in components_doc["components"].items():
        pkg_wheels = [names[pkg.replace("-", "_")] for pkg in spec["packages"]]
        extra_wheels = [names[w.replace("-", "_")] for w in spec.get("extra_wheels", [])]
        extras_map = {
            names[pkg.replace("-", "_")]: extra
            for pkg, extra in (spec.get("extras") or {}).items()
        }
        entry: dict = {
            "label": spec["label"],
            "label_zh": spec.get("label_zh", ""),
            "category": spec.get("category", "driver"),
            "provides": list(spec.get("provides", [])),
            "packages": pkg_wheels,
            "files": [*pkg_wheels, *extra_wheels],
            "targets": list(spec.get("targets", [])),
        }
        if spec.get("provider"):
            entry["provider"] = spec["provider"]
        if extras_map:
            entry["extras"] = extras_map
        if spec.get("verify_module"):
            entry["verify_module"] = spec["verify_module"]
        if spec.get("qualified_sim"):
            entry["qualified_sim"] = True
        if spec.get("torch_backends"):
            entry["torch_backends"] = True
        if spec.get("system_requires"):
            entry["system_requires"] = list(spec["system_requires"])
        products[comp_id] = entry

        # Compile universal hash-locked requirements for each component.
        lockname = spec["lock"]
        req_lines = []
        for pkg in spec["packages"]:
            if pkg == "nerv-runtime-sdk":
                continue  # Pulled transitively at exact pinned version
            extra = (spec.get("extras") or {}).get(pkg, "")
            pkg_ver = versions[pkg.replace("-", "_")]
            req_lines.append(f"{pkg}{extra}=={pkg_ver}")
        source_in = OUT / f"{lockname}.in"
        source_in.write_text("\n".join(req_lines) + "\n", encoding="utf-8")
        env = dict(
            os.environ,
            UV_CACHE_DIR=os.environ.get("UV_CACHE_DIR", str(OUT / "uv-cache")),
            UV_CREDENTIALS_DIR=str(OUT / "uv-credentials"),
        )
        constraints = [ROOT / "release/constraints" / f"{lockname}.txt"]
        if lockname == "real-smolvla":
            constraints.insert(0, ROOT / "release/constraints/real.txt")
        subprocess.run(
            [
                "uv", "pip", "compile", str(source_in), "--universal", "--python-version", "3.12",
                *(arg for path in constraints for arg in ("--constraint", str(path))),
                "--generate-hashes", "--no-header", "--no-annotate", "--find-links", str(OUT),
                "--output-file", str(OUT / f"{lockname}.lock"),
            ],
            check=True,
            env=env,
            stdout=subprocess.DEVNULL,
        )
        lock_path = OUT / f"{lockname}.lock"
        lock_text = lock_path.read_text(encoding="utf-8")
        for package, filename in names.items():
            normalized = package.replace("_", "-")
            digest = hashlib.sha256((OUT / filename).read_bytes()).hexdigest()
            pattern = rf"(?m)^{re.escape(normalized)}==[^\n]+ \\\n(?:[ \t]+--hash[^\n]+(?:\n|$))+"
            wheel_version = filename.split("-", 2)[1]
            replacement = f"{normalized}=={wheel_version} \\\n    --hash=sha256:{digest}\n"
            lock_text = re.sub(pattern, lambda _: replacement, lock_text)
        lock_path.write_text(lock_text, encoding="utf-8")
        entry["lock"] = f"{lockname}.lock"
        entry["files"].append(f"{lockname}.lock")

    for source, name in (
        (ROOT / "src/nerv/installation.py", "bootstrap.py"),
        (ROOT / "scripts/install/launch.py", "launch.py"),
        (ROOT / "scripts/install/install.sh", "install.sh"),
        (ROOT / "scripts/install/install.ps1", "install.ps1"),
    ):
        if name == "bootstrap.py":
            import base64
            embedded = (
                "import sys, types, base64\nfrom pathlib import Path\n"
                "sys.path[:0] = [str(p) for p in (Path(__file__).parent / 'seed').glob('*.whl')]\n"
            )
            for module_name in ("install_system", "install_downloads", "install_plan", "managed"):
                code = (ROOT / "src/nerv" / f"{module_name}.py").read_bytes()
                encoded = base64.b64encode(code).decode()
                embedded += (
                    f"_m = types.ModuleType('nerv_{module_name}'); sys.modules[_m.__name__] = _m; "
                    f"exec(compile(base64.b64decode({encoded!r}), {module_name!r}, 'exec'), _m.__dict__)\n"
                )
            body = source.read_text(encoding="utf-8").replace("from __future__ import annotations", "")
            (OUT / name).write_text(embedded + body, encoding="utf-8")
        else:
            shutil.copy2(source, OUT / name)

    published = {filename for spec in products.values() for filename in spec["files"]}
    published.update({"bootstrap.py", "launch.py", "install.sh", "install.ps1", web_assets["archive"]})
    files = {
        p.name: {"sha256": hashlib.sha256(p.read_bytes()).hexdigest(), "bytes": p.stat().st_size}
        for p in (OUT / name for name in sorted(published))
    }
    value = {
        "schema": 1,
        "version": __version__,
        "protocol_major": 3,
        "config_schema": 1,
        "base_url": f"https://github.com/Yanshi-Robotics/nerv/releases/download/v{__version__}",
        "products": products,
        "component_migrations": components_doc.get("component_migrations", {}),
        "web_assets": web_assets,
        "files": files,
    }
    catalog_path = ROOT / "release/asset-catalog.json"
    if catalog_path.exists():
        from nerv.asset_catalog import entries
        value["asset_catalog"] = json.loads(catalog_path.read_text(encoding="utf-8"))
        entries(value)
    policy_catalog = ROOT / "release/policy-catalog.json"
    if policy_catalog.exists():
        from nerv.policy_catalog import entries as policy_entries
        value["policy_catalog"] = json.loads(policy_catalog.read_text(encoding="utf-8"))
        policy_entries(value)
    (OUT / "release.json").write_text(json.dumps(value, indent=2), encoding="utf-8")
    from build_download_plans import build as build_plans
    build_plans(OUT)
    from build_bootstrap_seeds import build as build_seeds
    build_seeds(OUT)
    print(f"Release candidate: {OUT}")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUT)
    bundle(parser.parse_args().output)
