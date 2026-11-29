#!/usr/bin/env python3
"""Zero-checkout-pollution local development server for NERV.

Completely decoupled from the installed ``nerv`` CLI and ``~/.nerv`` user data:
- Managed Python venv under ``~/.nerv/dev/venv/<deps-hash>/`` using ``_nerv_dev.pth``
  + PEP 566 ``.dist-info`` metadata + console script shims (zero ``*.egg-info`` in checkout).
- Isolated development ``NERV_HOME`` under ``~/.nerv/dev/home/`` (also used as backend cwd
  so ``MUJOCO_LOG.TXT`` never lands in the checkout).
- Shadow Next.js 16 Turbopack workspace under ``~/.nerv/dev/frontend/<checkout-hash>/``
  with incremental ``(mtime_ns, size)`` sync and live ``fs.watch`` mirroring.

Usage:
    python3 -B scripts/dev.py
    python3 -B scripts/dev.py --api-port 8171 --ui-port 8101
    python3 -B scripts/dev.py --smoke-check
    python3 -B scripts/dev.py --print-python
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_SRC = REPO_ROOT / "frontend"
CONSTRAINTS_SIM = REPO_ROOT / "release" / "constraints" / "sim.txt"
PYTHON_VERSION = "3.12"

# Local hardware packages whose heavy optional SDKs (e.g. lerobot/torch) are NOT
# installed into the lightweight dev venv, though their metadata and source paths are mounted.
_METADATA_ONLY_PACKAGES = {"nerv-runtime-lerobot"}

_SHADOW_SKIP_DIRS = {"node_modules", ".next", "out", "temp", ".git"}
_SHADOW_SKIP_FILES = {"next-env.d.ts", ".nerv-lock-sha256"}


def dev_root() -> Path:
    override = os.environ.get("NERV_DEV_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".nerv" / "dev").resolve()


def _find_uv() -> str:
    found = shutil.which("uv")
    if found:
        return found
    candidate = Path.home() / ".nerv" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    if candidate.is_file():
        return str(candidate)
    raise SystemExit("uv was not found on PATH or in ~/.nerv/bin/uv. Install uv or NERV first.")


def _find_node_bin() -> tuple[str, str]:
    node = shutil.which("node")
    npm = shutil.which("npm")
    if node and npm:
        return node, npm
    nvm_root = Path.home() / ".nvm" / "versions" / "node"
    if nvm_root.is_dir():
        versions = sorted(nvm_root.iterdir(), reverse=True)
        for entry in versions:
            cand_node = entry / "bin" / "node"
            cand_npm = entry / "bin" / "npm"
            if cand_node.is_file() and cand_npm.is_file():
                return str(cand_node), str(cand_npm)
    raise SystemExit("node/npm were not found on PATH or in ~/.nvm/versions/node/.")


def _uv_env(root: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    shared_cache = Path.home() / ".nerv" / ".cache" / "uv"
    shared_python = Path.home() / ".nerv" / "python"
    env.setdefault("UV_CACHE_DIR", str(shared_cache if shared_cache.exists() else root / "cache" / "uv"))
    env.setdefault("UV_PYTHON_INSTALL_DIR", str(shared_python if shared_python.exists() else root / "python"))
    return env


def _read_nerv_version() -> str:
    text = (REPO_ROOT / "src" / "nerv" / "_version.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
    if not match:
        raise ValueError("Unable to parse __version__ from src/nerv/_version.py")
    return match.group(1)


def _discover_local_packages() -> list[dict]:
    """Return metadata for the root package and all workspace packages under packages/*."""
    manifests = [REPO_ROOT / "pyproject.toml"]
    packages_dir = REPO_ROOT / "packages"
    if packages_dir.is_dir():
        manifests.extend(sorted(packages_dir.glob("*/pyproject.toml")))

    records = []
    for manifest in manifests:
        if not manifest.is_file():
            continue
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        project = data.get("project", {})
        name = project["name"]
        version = project.get("version") or _read_nerv_version()
        pkg_root = manifest.parent
        src_dir = pkg_root / "src"
        if not src_dir.is_dir():
            src_dir = pkg_root
        records.append({
            "name": name,
            "dist_name": re.sub(r"[-_.]+", "_", name),
            "version": version,
            "summary": project.get("description", ""),
            "requires_python": project.get("requires-python", ">=3.11"),
            "dependencies": list(project.get("dependencies", [])),
            "optional_dependencies": {
                k: list(v) for k, v in project.get("optional-dependencies", {}).items()
            },
            "scripts": dict(project.get("scripts", {})),
            "entry_points": {
                group: dict(entries)
                for group, entries in project.get("entry-points", {}).items()
            },
            "src_dir": src_dir.resolve(),
            "manifest": manifest,
        })
    return records


def _third_party_requirements(packages: list[dict]) -> list[str]:
    local_names = {re.sub(r"[-_.]+", "-", p["name"].lower()) for p in packages}
    reqs: list[str] = ["watchfiles>=1.0"]

    def _pkg_base(spec: str) -> str:
        head = re.split(r"[<>=!~;\[\s]", spec.strip(), maxsplit=1)[0]
        return re.sub(r"[-_.]+", "-", head.lower())

    for pkg in packages:
        if pkg["name"] in _METADATA_ONLY_PACKAGES:
            continue
        candidates = list(pkg["dependencies"])
        if pkg["name"] == "nerv":
            candidates.extend(pkg["optional_dependencies"].get("sim", []))
            candidates.extend(pkg["optional_dependencies"].get("dev", []))
        for spec in candidates:
            if _pkg_base(spec) in local_names:
                continue
            reqs.append(spec)
    return sorted(dict.fromkeys(reqs))


def _deps_fingerprint(reqs: list[str]) -> str:
    h = hashlib.sha256()
    h.update(PYTHON_VERSION.encode("utf-8"))
    for req in reqs:
        h.update(req.encode("utf-8"))
        h.update(b"\n")
    if CONSTRAINTS_SIM.is_file():
        h.update(CONSTRAINTS_SIM.read_bytes())
    return h.hexdigest()[:16]


def _venv_python(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _site_packages(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Lib" / "site-packages"
    matches = sorted((venv_dir / "lib").glob("python*/site-packages"))
    if matches:
        return matches[0]
    py = _venv_python(venv_dir)
    out = subprocess.check_output(
        [str(py), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
    ).strip()
    return Path(out)


def _sync_editable_metadata(venv_dir: Path, packages: list[dict]) -> None:
    """Mount checkout src dirs + PEP 566 .dist-info + console shims without touching checkout."""
    site = _site_packages(venv_dir)
    site.mkdir(parents=True, exist_ok=True)
    bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    py = _venv_python(venv_dir)

    pth_lines = [str(pkg["src_dir"]) for pkg in packages]
    (site / "_nerv_dev.pth").write_text("\n".join(pth_lines) + "\n", encoding="utf-8")

    for pkg in packages:
        prefix = f"{pkg['dist_name']}-"
        for old in site.glob(f"{prefix}*.dist-info"):
            shutil.rmtree(old, ignore_errors=True)

        dist_info = site / f"{pkg['dist_name']}-{pkg['version']}.dist-info"
        dist_info.mkdir(parents=True, exist_ok=True)

        meta_lines = [
            "Metadata-Version: 2.1",
            f"Name: {pkg['name']}",
            f"Version: {pkg['version']}",
        ]
        if pkg["summary"]:
            meta_lines.append(f"Summary: {pkg['summary']}")
        if pkg["requires_python"]:
            meta_lines.append(f"Requires-Python: {pkg['requires_python']}")
        for dep in pkg["dependencies"]:
            meta_lines.append(f"Requires-Dist: {dep}")
        for extra, extra_deps in pkg["optional_dependencies"].items():
            meta_lines.append(f"Provides-Extra: {extra}")
            for dep in extra_deps:
                if ";" in dep:
                    req_part, marker = dep.split(";", 1)
                    meta_lines.append(f"Requires-Dist: {req_part.strip()}; ({marker.strip()}) and extra == '{extra}'")
                else:
                    meta_lines.append(f"Requires-Dist: {dep}; extra == '{extra}'")
        (dist_info / "METADATA").write_text("\n".join(meta_lines) + "\n", encoding="utf-8")
        (dist_info / "INSTALLER").write_text("nerv-dev\n", encoding="utf-8")
        (dist_info / "RECORD").write_text("", encoding="utf-8")

        ep_sections: list[str] = []
        if pkg["scripts"]:
            ep_sections.append("[console_scripts]")
            for name, target in sorted(pkg["scripts"].items()):
                ep_sections.append(f"{name} = {target}")
            ep_sections.append("")
        for group, entries in sorted(pkg["entry_points"].items()):
            ep_sections.append(f"[{group}]")
            for name, target in sorted(entries.items()):
                ep_sections.append(f"{name} = {target}")
            ep_sections.append("")
        if ep_sections:
            (dist_info / "entry_points.txt").write_text("\n".join(ep_sections), encoding="utf-8")

        for script_name, target in pkg["scripts"].items():
            module_name, func_name = target.split(":", 1)
            shim_path = bin_dir / (f"{script_name}.py" if os.name == "nt" else script_name)
            shim_body = (
                f"#!{py}\n"
                "import sys\n"
                f"from {module_name} import {func_name}\n"
                f"sys.exit({func_name}())\n"
            )
            shim_path.write_text(shim_body, encoding="utf-8")
            if os.name != "nt":
                shim_path.chmod(shim_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def ensure_dev_venv(root: Path, *, rebuild: bool = False) -> Path:
    packages = _discover_local_packages()
    reqs = _third_party_requirements(packages)
    fingerprint = _deps_fingerprint(reqs)
    venv_dir = root / "venv" / fingerprint
    ready_marker = venv_dir / ".nerv-dev-ready"

    if rebuild and venv_dir.exists():
        shutil.rmtree(venv_dir)

    if not ready_marker.is_file() or not _venv_python(venv_dir).is_file():
        uv = _find_uv()
        env = _uv_env(root)
        venv_dir.parent.mkdir(parents=True, exist_ok=True)
        print(f"[dev] Creating isolated dev venv at {venv_dir} ...", flush=True)
        subprocess.run(
            [uv, "venv", "--python", PYTHON_VERSION, "--seed", "--clear", str(venv_dir)],
            env=env,
            check=True,
        )
        cmd = [uv, "pip", "install", "--python", str(_venv_python(venv_dir))]
        if CONSTRAINTS_SIM.is_file():
            cmd.extend(["-c", str(CONSTRAINTS_SIM)])
        cmd.extend(reqs)
        print(f"[dev] Installing {len(reqs)} dev dependencies into {venv_dir} ...", flush=True)
        subprocess.run(cmd, env=env, check=True)
        ready_marker.write_text(fingerprint + "\n", encoding="utf-8")

    _sync_editable_metadata(venv_dir, packages)
    return venv_dir


def _load_release_catalog(filename: str, default: dict) -> dict:
    path = REPO_ROOT / "release" / filename
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("schema") == 1:
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return default


def ensure_dev_home(root: Path) -> Path:
    """Create isolated ~/.nerv/dev/home with a dev release manifest so all Host endpoints work."""
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    version = _read_nerv_version()
    manifest = {
        "schema": 1,
        "version": f"{version}-dev",
        "config_schema": 2,
        "dev_mode": True,
        "products": {
            "host": {"label": "NERV Host (Dev)", "files": []},
        },
        "files": {},
        "policy_catalog": _load_release_catalog(
            "policy-catalog.json", {"schema": 1, "policies": []}
        ),
        "asset_catalog": _load_release_catalog(
            "asset-catalog.json", {"schema": 1, "assets": []}
        ),
    }
    (home / "release.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return home


def _sync_frontend_shadow(shadow_dir: Path) -> None:
    """Fast incremental (mtime_ns, size) sync of frontend/ into an out-of-tree shadow directory."""
    shadow_dir.mkdir(parents=True, exist_ok=True)
    expected_rel: set[Path] = set()

    for dirpath, dirnames, filenames in os.walk(FRONTEND_SRC):
        dirnames[:] = [d for d in dirnames if d not in _SHADOW_SKIP_DIRS]
        rel_dir = Path(dirpath).relative_to(FRONTEND_SRC)
        target_dir = shadow_dir / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for fname in filenames:
            if fname in _SHADOW_SKIP_FILES:
                continue
            src_file = Path(dirpath) / fname
            rel_file = rel_dir / fname
            expected_rel.add(rel_file)
            dst_file = shadow_dir / rel_file
            src_stat = src_file.stat()
            if dst_file.exists():
                dst_stat = dst_file.stat()
                if dst_stat.st_mtime_ns == src_stat.st_mtime_ns and dst_stat.st_size == src_stat.st_size:
                    continue
            shutil.copy2(src_file, dst_file)

    for dirpath, dirnames, filenames in os.walk(shadow_dir, topdown=False):
        rel_dir = Path(dirpath).relative_to(shadow_dir)
        if rel_dir.parts and rel_dir.parts[0] in _SHADOW_SKIP_DIRS:
            continue
        dirnames[:] = [d for d in dirnames if d not in _SHADOW_SKIP_DIRS]
        for fname in filenames:
            if fname in _SHADOW_SKIP_FILES:
                continue
            rel_file = rel_dir / fname
            if rel_file not in expected_rel:
                (shadow_dir / rel_file).unlink(missing_ok=True)
        if rel_dir != Path(".") and not any(Path(dirpath).iterdir()):
            Path(dirpath).rmdir()


def ensure_frontend_shadow(root: Path, *, rebuild: bool = False) -> Path:
    checkout_hash = hashlib.sha256(str(REPO_ROOT.resolve()).encode("utf-8")).hexdigest()[:12]
    shadow_dir = root / "frontend" / checkout_hash
    if rebuild and shadow_dir.exists():
        shutil.rmtree(shadow_dir)
    _sync_frontend_shadow(shadow_dir)

    lock_file = FRONTEND_SRC / "package-lock.json"
    lock_sha = hashlib.sha256(lock_file.read_bytes()).hexdigest()
    marker = shadow_dir / ".nerv-lock-sha256"
    if not (shadow_dir / "node_modules").is_dir() or not marker.is_file() or marker.read_text().strip() != lock_sha:
        node, npm = _find_node_bin()
        env = os.environ.copy()
        env["PATH"] = f"{Path(node).parent}{os.pathsep}{env.get('PATH', '')}"
        print(f"[dev] Running npm ci in shadow frontend workspace {shadow_dir} ...", flush=True)
        subprocess.run(
            [npm, "ci", "--no-audit", "--no-fund"],
            cwd=str(shadow_dir),
            env=env,
            check=True,
        )
        marker.write_text(lock_sha + "\n", encoding="utf-8")
    return shadow_dir


_MIRROR_JS = r"""
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

const srcRoot = process.argv[2];
const dstRoot = process.argv[3];
const skipDirs = new Set(["node_modules", ".next", "out", "temp", ".git"]);
const skipFiles = new Set(["next-env.d.ts", ".nerv-lock-sha256"]);

function shouldSkip(rel) {
  const parts = rel.split(path.sep).filter(Boolean);
  if (!parts.length) return true;
  if (parts.some((p) => skipDirs.has(p))) return true;
  if (skipFiles.has(parts[parts.length - 1])) return true;
  return false;
}

function syncOne(rel) {
  if (!rel || shouldSkip(rel)) return;
  const src = path.join(srcRoot, rel);
  const dst = path.join(dstRoot, rel);
  try {
    const st = fs.statSync(src);
    if (st.isDirectory()) {
      fs.mkdirSync(dst, { recursive: true });
      return;
    }
    fs.mkdirSync(path.dirname(dst), { recursive: true });
    fs.copyFileSync(src, dst);
    fs.utimesSync(dst, st.atime, st.mtime);
  } catch (err) {
    if (err && err.code === "ENOENT") {
      try { fs.rmSync(dst, { recursive: true, force: true }); } catch {}
    }
  }
}

let localeTimer = null;
function scheduleLocales() {
  if (localeTimer) clearTimeout(localeTimer);
  localeTimer = setTimeout(() => {
    try {
      execFileSync(process.execPath, [path.join(srcRoot, "scripts", "gen-locales.mjs")], {
        cwd: srcRoot,
        stdio: "inherit",
      });
      syncOne(path.join("lib", "locales.generated.ts"));
    } catch (err) {
      console.error("[dev-mirror] gen-locales failed:", err.message);
    }
  }, 150);
}

const watcher = fs.watch(srcRoot, { recursive: true }, (_event, filename) => {
  if (!filename) return;
  const rel = filename.toString();
  if (shouldSkip(rel)) return;
  syncOne(rel);
  if (rel.startsWith(`locales${path.sep}`) && rel.endsWith(".json")) {
    scheduleLocales();
  }
});

process.on("SIGTERM", () => { watcher.close(); process.exit(0); });
process.on("SIGINT", () => { watcher.close(); process.exit(0); });
"""


def _port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def _ensure_port_available(host: str, port: int, role: str, flag: str) -> None:
    if not _port_in_use(host, port):
        return
    extra = ""
    if role == "API":
        try:
            with urllib.request.urlopen(f"http://{host}:{port}/api/status", timeout=1.5) as resp:
                if resp.status == 200:
                    extra = " (an installed NERV server appears to be running there)"
        except Exception:
            pass
    alt = port + 1
    raise SystemExit(
        f"[dev] {role} port {host}:{port} is already in use{extra}.\n"
        f"      Leave it running and pass {flag} {alt} "
        f"(e.g. python3 -B scripts/dev.py {flag} {alt})."
    )


def _wait_http(url: str, timeout_s: float, procs: list[subprocess.Popen]) -> tuple[int, bytes, dict]:
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        for proc in procs:
            if proc.poll() is not None:
                raise RuntimeError(f"Dev child process exited early with code {proc.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                return resp.status, resp.read(), dict(resp.headers.items())
        except urllib.error.HTTPError as err:
            return err.code, err.read(), dict(err.headers.items())
        except Exception as err:
            last_err = err
            time.sleep(0.25)
    raise TimeoutError(f"Timed out waiting for {url}: {last_err}")


def _terminate_procs(procs: list[subprocess.Popen]) -> None:
    for proc in reversed(procs):
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + 8.0
    for proc in reversed(procs):
        if proc.poll() is None:
            remaining = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=3.0)
                except OSError:
                    pass


def _run_gen_locales() -> int:
    node, _ = _find_node_bin()
    return subprocess.call([node, str(FRONTEND_SRC / "scripts" / "gen-locales.mjs")], cwd=str(FRONTEND_SRC))


def _start_backend(venv_dir: Path, dev_home: Path, host: str, api_port: int, ui_port: int) -> subprocess.Popen:
    py = _venv_python(venv_dir)
    bin_dir = py.parent
    cors_origins = ",".join(dict.fromkeys([
        f"http://localhost:{ui_port}",
        f"http://127.0.0.1:{ui_port}",
        f"http://localhost:{api_port}",
        f"http://127.0.0.1:{api_port}",
    ]))
    env = os.environ.copy()
    env.update({
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "NERV_DEV_MODE": "1",
        "NERV_HOME": str(dev_home),
        "NERV_STORAGE_HOME": str(dev_home),
        "NERV_SERVE_HOST": host,
        "NERV_SERVE_PORT": str(api_port),
        "NERV_CORS_ORIGINS": cors_origins,
        "PATH": f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
    })
    cmd = [
        str(py), "-B", "-m", "uvicorn",
        "nerv.platform.server:app",
        "--host", host,
        "--port", str(api_port),
        "--reload",
        "--reload-dir", str(REPO_ROOT / "src" / "nerv"),
    ]
    return subprocess.Popen(cmd, cwd=str(dev_home), env=env)


def _start_frontend(shadow_dir: Path, host: str, api_port: int, ui_port: int) -> list[subprocess.Popen]:
    node, _ = _find_node_bin()
    env = os.environ.copy()
    env["PATH"] = f"{Path(node).parent}{os.pathsep}{env.get('PATH', '')}"
    env["NEXT_PUBLIC_API"] = f"http://{host}:{api_port}"
    env["NEXT_TELEMETRY_DISABLED"] = "1"
    env.pop("NERV_STATIC_EXPORT", None)

    mirror = subprocess.Popen(
        [node, "-e", _MIRROR_JS, str(FRONTEND_SRC), str(shadow_dir)],
        cwd=str(shadow_dir),
        env=env,
    )
    next_bin = shadow_dir / "node_modules" / "next" / "dist" / "bin" / "next"
    next_proc = subprocess.Popen(
        [node, str(next_bin), "dev", "-H", host, "-p", str(ui_port)],
        cwd=str(shadow_dir),
        env=env,
    )
    return [mirror, next_proc]


def _run_smoke_check(
    venv_dir: Path,
    dev_home: Path,
    shadow_dir: Path | None,
    host: str,
    api_port: int,
    ui_port: int,
    backend_only: bool,
    frontend_only: bool,
) -> int:
    procs: list[subprocess.Popen] = []
    try:
        if not frontend_only:
            procs.append(_start_backend(venv_dir, dev_home, host, api_port, ui_port))
            status, body, _ = _wait_http(f"http://{host}:{api_port}/api/status", 30.0, procs)
            assert status == 200, f"/api/status returned {status}: {body!r}"
            for path in ("/api/registry", "/api/modules", "/api/system"):
                code, payload, _ = _wait_http(f"http://{host}:{api_port}{path}", 15.0, procs)
                assert code == 200, f"{path} returned {code}: {payload[:200]!r}"

            # Verify CORS preflight for 127.0.0.1:<ui_port>
            ui_origin = f"http://127.0.0.1:{ui_port}"
            req = urllib.request.Request(
                f"http://{host}:{api_port}/api/status",
                method="OPTIONS",
                headers={
                    "Origin": ui_origin,
                    "Access-Control-Request-Method": "POST",
                },
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                allowed = resp.headers.get("access-control-allow-origin")
                assert allowed == ui_origin, f"CORS mismatch: expected {ui_origin}, got {allowed!r}"

            receipt_file = dev_home / "agent-host.json"
            assert receipt_file.is_file(), "agent-host.json was not published in dev mode"
            receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
            assert not receipt.get("stopped") and receipt.get("instance_id"), f"Bad receipt: {receipt}"
            print(f"[smoke] Backend OK on http://{host}:{api_port} (agent-host published)", flush=True)

        if not backend_only and shadow_dir is not None:
            procs.extend(_start_frontend(shadow_dir, host, api_port, ui_port))
            code, html, _ = _wait_http(f"http://{host}:{ui_port}/", 45.0, procs)
            assert code == 200 and b"<html" in html.lower(), f"Frontend returned {code}"
            print(f"[smoke] Frontend OK on http://{host}:{ui_port}", flush=True)
    finally:
        _terminate_procs(procs)

    if not frontend_only:
        receipt_file = dev_home / "agent-host.json"
        if receipt_file.is_file():
            receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
            assert receipt.get("stopped") is True, f"agent-host.json not marked stopped: {receipt}"
            print("[smoke] agent-host.json cleanly marked stopped on shutdown", flush=True)

    clean = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts" / "check_source_clean.py")],
        cwd=str(REPO_ROOT),
    )
    if clean.returncode != 0:
        return clean.returncode
    print("[smoke] All dev-server smoke checks passed with zero checkout pollution.", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NERV zero-pollution local dev server")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback host to bind (default: 127.0.0.1)")
    parser.add_argument("--api-port", type=int, default=8170, help="Backend API port (default: 8170)")
    parser.add_argument("--ui-port", type=int, default=8100, help="Frontend Next.js port (default: 8100)")
    parser.add_argument("--backend-only", action="store_true", help="Run only the FastAPI backend")
    parser.add_argument("--frontend-only", action="store_true", help="Run only the Next.js frontend")
    parser.add_argument("--smoke-check", action="store_true", help="Boot, verify health/CORS/cleanliness, and exit")
    parser.add_argument("--gen-locales", action="store_true", help="Regenerate frontend/lib/locales.generated.ts and exit")
    parser.add_argument("--rebuild-env", action="store_true", help="Rebuild dev venv and shadow frontend node_modules")
    parser.add_argument("--print-python", action="store_true", help="Ensure dev venv is ready and print its python path")
    args = parser.parse_args(argv)

    if args.gen_locales:
        return _run_gen_locales()

    if args.backend_only and args.frontend_only:
        raise SystemExit("Cannot combine --backend-only and --frontend-only.")

    root = dev_root()
    venv_dir = ensure_dev_venv(root, rebuild=args.rebuild_env)
    if args.print_python:
        print(_venv_python(venv_dir))
        return 0

    dev_home = ensure_dev_home(root)
    if not args.frontend_only:
        _ensure_port_available(args.host, args.api_port, "API", "--api-port")
    if not args.backend_only:
        _ensure_port_available(args.host, args.ui_port, "UI", "--ui-port")

    shadow_dir = None if args.backend_only else ensure_frontend_shadow(root, rebuild=args.rebuild_env)

    if args.smoke_check:
        return _run_smoke_check(
            venv_dir, dev_home, shadow_dir,
            args.host, args.api_port, args.ui_port,
            args.backend_only, args.frontend_only,
        )

    procs: list[subprocess.Popen] = []
    stopping = False

    def _handle_signal(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        if not args.frontend_only:
            print(f"[dev] Backend  → http://{args.host}:{args.api_port}  (NERV_HOME={dev_home})", flush=True)
            procs.append(_start_backend(venv_dir, dev_home, args.host, args.api_port, args.ui_port))
        if not args.backend_only and shadow_dir is not None:
            print(f"[dev] Frontend → http://{args.host}:{args.ui_port}  (shadow={shadow_dir})", flush=True)
            procs.extend(_start_frontend(shadow_dir, args.host, args.api_port, args.ui_port))

        while not stopping:
            for proc in procs:
                if proc.poll() is not None:
                    print(f"[dev] Process exited with code {proc.returncode}; shutting down.", flush=True)
                    return proc.returncode or 1
            time.sleep(0.25)
    finally:
        _terminate_procs(procs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
