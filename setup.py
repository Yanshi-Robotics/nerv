"""Package all robot declarations into the host wheel (web UI ships decoupled)."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import uuid

from setuptools import setup
from setuptools.command.build import build
from setuptools.command.build_py import build_py
import yaml


def package_host_body(body: dict) -> dict:
    """Package a robot body.yaml for the Host wheel.

    Preserves both ``buses.sim`` and ``buses.real`` declarations and all
    ``managed:*`` policy skills, while stripping checkout-local file-backed
    skills (such as ``artifacts/snack_into_box/artifact.json``) that do not
    exist outside a developer checkout.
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


class IsolatedBuild(build):
    def finalize_options(self):
        self.build_base = str(Path(__file__).parent / "temp" / "release" / "builds" / uuid.uuid4().hex)
        super().finalize_options()


class BuildWithResources(build_py):
    def run(self):
        super().run()
        root = Path(__file__).parent
        package = Path(self.build_lib) / "nerv"
        bodies_src = root / "bodies"
        bodies_dst = package / "registry" / "bodies"
        bodies_dst.mkdir(parents=True, exist_ok=True)
        for body_dir in sorted(bodies_src.iterdir()):
            yaml_path = body_dir / "body.yaml"
            if not body_dir.is_dir() or not yaml_path.is_file():
                continue
            body = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
            packaged = package_host_body(body)
            target_dir = bodies_dst / body_dir.name
            target_dir.mkdir(parents=True, exist_ok=True)
            # Serialize as JSON so YAML 1.1 parsers never coerce 1e-06 into str.
            (target_dir / "body.yaml").write_text(
                json.dumps(packaged, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            guidance = body_dir / "guidance.md"
            if guidance.is_file():
                shutil.copyfile(guidance, target_dir / "guidance.md")

        # Web assets ship decoupled as nerv-web-<version>.zip in official releases;
        # embed into the wheel only when explicitly requested via NERV_EMBED_WEB=1.
        if os.environ.get("NERV_EMBED_WEB") == "1":
            web = root / "frontend" / "out"
            if not (web / "index.html").is_file():
                raise RuntimeError("Build the static UI before embedding web assets in the wheel")
            shutil.copytree(web, package / "web", dirs_exist_ok=True)


if __name__ == "__main__":
    setup(cmdclass={"build": IsolatedBuild, "build_py": BuildWithResources})
