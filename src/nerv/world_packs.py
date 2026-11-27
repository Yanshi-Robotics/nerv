"""Official data-only World Packs v2: content-addressed storage and native Registry loading.

Storage layout:
- Shared content-addressed payload: ``<storage_root>/resources/worlds/<id>/<pack_sha>/``
- Per-home activation pointer:      ``$NERV_HOME/world-packs/<id>.json`` (NEVER ``$NERV_HOME/worlds/``)

Security invariant: World Packs are 100% pure data (XML, meshes, textures, JSON, WebP/PNG, licenses).
Executable scripts and native libraries are unconditionally rejected during extraction and validation.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
import zipfile

from . import managed, paths
from .install_system import atomic_json

PACK_SCHEMA = 2
PACK_MANIFEST = "world-pack.json"
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_FORBIDDEN_SUFFIXES = frozenset({
    ".py", ".pyc", ".pyo", ".pyd", ".so", ".dll", ".dylib",
    ".exe", ".sh", ".bash", ".zsh", ".bat", ".cmd", ".ps1",
    ".js", ".mjs", ".cjs", ".ts", ".wasm",
})
_MEDIA_TYPES = {
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


def validate_pack_id(pack_id: str) -> str:
    if not isinstance(pack_id, str) or not _ID_RE.fullmatch(pack_id):
        raise ValueError(f"Invalid World Pack identifier: {pack_id!r}")
    return pack_id


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _check_safe_member(rel_path: str) -> Path:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise ValueError(f"Unsafe World Pack member path: {rel_path!r}")
    rel = Path(rel_path)
    if any(part in ("", ".", "..") for part in rel.parts):
        raise ValueError(f"World Pack member escapes root: {rel_path!r}")
    if rel.suffix.lower() in _FORBIDDEN_SUFFIXES:
        raise ValueError(f"Executable or code file forbidden in data-only World Pack: {rel_path!r}")
    return rel


def validate_pack_dir(pack_dir: Path) -> dict:
    """Verify an extracted World Pack directory's manifest, hashes, and zero-code invariant."""
    root = Path(pack_dir).resolve()
    manifest_path = root / PACK_MANIFEST
    if not manifest_path.is_file():
        raise ValueError(f"Missing {PACK_MANIFEST} in World Pack directory")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema") != PACK_SCHEMA:
        raise ValueError(f"Unsupported World Pack schema: {manifest.get('schema')!r}")
    pack_id = validate_pack_id(str(manifest.get("id") or ""))
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("World Pack manifest must list verified files")
    if "world.yaml" not in files:
        raise ValueError("World Pack manifest must include world.yaml")

    expected_set = set(files) | {PACK_MANIFEST}
    actual_set: set[str] = set()
    for candidate in root.rglob("*"):
        if candidate.is_symlink():
            raise ValueError(f"Symlink forbidden in World Pack: {candidate.relative_to(root)}")
        if candidate.is_dir():
            continue
        rel = candidate.relative_to(root).as_posix()
        _check_safe_member(rel)
        actual_set.add(rel)

    unexpected = actual_set - expected_set
    if unexpected:
        raise ValueError(f"Unexpected undeclared files in World Pack {pack_id}: {sorted(unexpected)[:5]}")
    missing = set(files) - actual_set
    if missing:
        raise ValueError(f"Missing files in World Pack {pack_id}: {sorted(missing)[:5]}")

    for rel, expected in sorted(files.items()):
        expected_sha = expected.get("sha256") if isinstance(expected, dict) else str(expected)
        if not _SHA256_RE.fullmatch(str(expected_sha or "")):
            raise ValueError(f"Invalid file digest in World Pack {pack_id}: {rel}")
        actual_sha = _sha256_file(root / rel)
        if actual_sha != expected_sha:
            raise ValueError(f"World Pack checksum mismatch for {rel}")

    return manifest


def install_pack(
    home: str | Path,
    archive: str | Path,
    *,
    expected_sha256: str | None = None,
    world_id: str | None = None,
) -> dict:
    """Verify, extract into shared content-addressed storage, and activate a World Pack."""
    home_path = Path(home).expanduser().resolve()
    archive_path = Path(archive).expanduser().resolve()
    if not archive_path.is_file():
        raise FileNotFoundError(f"World Pack archive not found: {archive_path}")

    pack_sha = _sha256_file(archive_path)
    if expected_sha256 is not None and pack_sha != expected_sha256:
        raise ValueError(f"World Pack archive checksum mismatch (expected {expected_sha256}, got {pack_sha})")

    with zipfile.ZipFile(archive_path) as bundle:
        for info in bundle.infolist():
            if info.is_dir():
                continue
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f"Symlink forbidden in World Pack archive: {info.filename}")
            _check_safe_member(info.filename)
        if PACK_MANIFEST not in bundle.namelist():
            raise ValueError(f"World Pack archive missing {PACK_MANIFEST}")
        raw_manifest = json.loads(bundle.read(PACK_MANIFEST).decode("utf-8"))
        pack_id = validate_pack_id(str(raw_manifest.get("id") or ""))
        if world_id is not None and pack_id != world_id:
            raise ValueError(f"World Pack id mismatch: expected {world_id!r}, archive has {pack_id!r}")

    storage = managed.storage_root(home_path)
    target_dir = storage / "resources" / "worlds" / pack_id / pack_sha
    target_dir.parent.mkdir(parents=True, exist_ok=True)

    if target_dir.is_dir():
        manifest = validate_pack_dir(target_dir)
    else:
        with tempfile.TemporaryDirectory(dir=target_dir.parent, prefix=f".unpack-{pack_id}-") as tmp:
            stage = Path(tmp) / "pack"
            stage.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(archive_path) as bundle:
                for info in bundle.infolist():
                    if info.is_dir():
                        continue
                    rel = _check_safe_member(info.filename)
                    out = stage / rel
                    if not out.resolve().is_relative_to(stage.resolve()):
                        raise ValueError(f"Unsafe archive member: {info.filename}")
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(bundle.read(info.filename))
            manifest = validate_pack_dir(stage)
            if not target_dir.exists():
                os.replace(stage, target_dir)

    pointer = {
        "schema": PACK_SCHEMA,
        "id": pack_id,
        "version": str(manifest.get("version") or "1"),
        "revision": str(manifest.get("revision") or pack_sha),
        "pack_sha256": pack_sha,
        "path": str(target_dir),
        "files_count": len(manifest.get("files") or {}),
        "installed_at": time.time(),
    }
    # Activate strictly under $NERV_HOME/world-packs/<id>.json (never $NERV_HOME/worlds/).
    pointer_path = home_path / "world-packs" / f"{pack_id}.json"
    atomic_json(pointer_path, pointer)
    return pointer


def list_installed_packs(home: str | Path | None = None) -> list[dict]:
    home_path = Path(home or paths.NERV_HOME).expanduser().resolve()
    packs_dir = home_path / "world-packs"
    if not packs_dir.is_dir():
        return []
    out: list[dict] = []
    for pointer_file in sorted(packs_dir.glob("*.json")):
        try:
            record = json.loads(pointer_file.read_text(encoding="utf-8"))
            pack_id = validate_pack_id(str(record.get("id") or ""))
            if pack_id != pointer_file.stem:
                continue
            pack_dir = Path(record["path"])
            if not pack_dir.is_dir() or not (pack_dir / PACK_MANIFEST).is_file():
                continue
            out.append(record)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


def _rewrite_media_url(world_id: str, raw_url: str, pack_dir: Path) -> str:
    if not raw_url:
        return ""
    media_dir = pack_dir / "media"
    if not media_dir.is_dir():
        return raw_url
    candidate_name = Path(raw_url).name
    if candidate_name and (media_dir / candidate_name).is_file():
        return f"/api/worlds/{world_id}/media/{candidate_name}"
    return raw_url


def _rewrite_configuration_media(world_id: str, configuration: dict, pack_dir: Path) -> dict:
    if not isinstance(configuration, dict):
        return configuration
    schema = configuration.get("schema")
    if not isinstance(schema, dict):
        return configuration
    props = schema.get("properties")
    if not isinstance(props, dict):
        return configuration
    updated_props = {}
    for key, field in props.items():
        if isinstance(field, dict) and isinstance(field.get("oneOf"), list):
            new_choices = []
            for choice in field["oneOf"]:
                if isinstance(choice, dict) and choice.get("preview_image"):
                    choice = {
                        **choice,
                        "preview_image": _rewrite_media_url(world_id, str(choice["preview_image"]), pack_dir),
                    }
                new_choices.append(choice)
            updated_props[key] = {**field, "oneOf": new_choices}
        else:
            updated_props[key] = field
    return {**configuration, "schema": {**schema, "properties": updated_props}}


def load_world_pack_specs(home: str | Path | None = None) -> tuple[dict, list[dict]]:
    """Load all activated World Packs under ``$NERV_HOME/world-packs/`` as native ``WorldSpec`` objects."""
    from .platform.registry.schema import WorldSpec

    specs: dict[str, WorldSpec] = {}
    errors: list[dict] = []
    for record in list_installed_packs(home):
        pack_id = record["id"]
        pack_dir = Path(record["path"]).resolve()
        try:
            world_file = pack_dir / "world.yaml"
            data = json.loads(world_file.read_text(encoding="utf-8"))
            data["name"] = pack_id
            data["assets_root"] = str(pack_dir)
            data["dir"] = str(pack_dir)
            guidance_file = pack_dir / "guidance.md"
            if guidance_file.is_file():
                data.setdefault("guidance", guidance_file.read_text(encoding="utf-8").strip())
            if data.get("cover"):
                data["cover"] = _rewrite_media_url(pack_id, str(data["cover"]), pack_dir)
            if data.get("configuration"):
                data["configuration"] = _rewrite_configuration_media(pack_id, data["configuration"], pack_dir)
            data["asset"] = {
                "id": pack_id,
                "version": str(record.get("version") or "1"),
                "revision": str(record.get("revision") or record.get("pack_sha256") or ""),
                "pack_sha256": str(record.get("pack_sha256") or ""),
                "files_count": int(record.get("files_count") or 0),
                "kind": "world_pack",
                "current": True,
            }
            specs[pack_id] = WorldSpec(**data)
        except (OSError, ValueError, KeyError, TypeError) as error:
            errors.append({"id": pack_id, "reason": str(error)})
    return specs, errors


def resolve_media_file(spec, filename: str) -> tuple[Path, str]:
    """Safely resolve a World Pack (or checkout) media file and return ``(path, media_type)``."""
    clean = str(filename or "").strip().lstrip("/")
    if not clean or "\\" in clean or ".." in Path(clean).parts:
        raise ValueError("Invalid media filename")
    suffix = Path(clean).suffix.lower()
    media_type = _MEDIA_TYPES.get(suffix)
    if not media_type:
        raise ValueError("Unsupported world media type")

    candidates = []
    if getattr(spec, "assets_root", ""):
        candidates.append(Path(spec.assets_root).resolve() / "media")
    if getattr(spec, "dir", ""):
        candidates.append(Path(spec.dir).resolve() / "media")
    if paths._IN_CHECKOUT:
        candidates.append(Path(paths.REPO_ROOT) / "frontend" / "public" / "worlds" / spec.name)

    for base in candidates:
        if not base.is_dir():
            continue
        target = (base / clean).resolve()
        if target.is_relative_to(base.resolve()) and target.is_file() and not target.is_symlink():
            return target, media_type
    raise FileNotFoundError(f"World media file not found: {clean}")
