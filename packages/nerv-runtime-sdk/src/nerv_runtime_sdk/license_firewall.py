"""Cryptographic Zero-NC SPDX License & Provenance Firewall."""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import hashlib
import hmac
import json
from pathlib import Path
import re
import sys
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

LICENSE_VIOLATION_EXIT_CODE = 42

COMMERCIAL_SPDX_ALLOWLIST: frozenset[str] = frozenset(
    {
        "CC0-1.0",
        "CC-BY-4.0",
        "CC-BY-3.0",
        "Apache-2.0",
        "MIT",
        "BSD-2-Clause",
        "BSD-3-Clause",
    }
)

QUARANTINED_NC_SOURCES: frozenset[str] = frozenset(
    {
        "behavior-1k",
        "replicacad",
        "robocasa365_v1",
        "agibot-g1",
        "agibot-world",
        "galaxea-open-world",
        "unitree-g1-inspire",
        "dex-urdf-inspire",
    }
)

_CANONICAL_QUARANTINED_SLUGS: dict[str, str] = {
    re.sub(r"[\s_]+", "-", src.strip().lower()): src for src in QUARANTINED_NC_SOURCES
}

TargetPool = Literal["commercial_clean", "research_nc_eval_only"]


class LicenseViolationError(RuntimeError):
    """Fail-closed provenance or license firewall violation (exit code 42)."""

    EXIT_CODE: int = LICENSE_VIOLATION_EXIT_CODE

    def __init__(self, violations: Sequence[str], *, target_pool: str = "commercial_clean") -> None:
        self.violations = tuple(str(v) for v in violations)
        self.target_pool = target_pool
        self.exit_code = self.EXIT_CODE
        detail = "; ".join(self.violations) if self.violations else "unspecified license violation"
        super().__init__(f"LicenseFirewall rejected manifest for {target_pool!r}: {detail}")


class ProvenanceAssetRecord(BaseModel):
    """Single audited asset provenance entry with mandatory SPDX license and SHA-256."""

    model_config = ConfigDict(extra="forbid")

    asset_id: str = Field(min_length=1)
    layer: Literal["engine", "scene", "prop", "robot", "policy", "dataset", "skill"] = "prop"
    source: str = Field(min_length=1)
    spdx_license: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    file_path: str | None = None
    upstream_url: str = ""
    notes: str = ""


class LicenseAuditReport(BaseModel):
    """Machine-readable provenance audit receipt."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    target_pool: TargetPool
    checked_count: int = Field(ge=0)
    verified_hashes: int = Field(ge=0)
    violations: list[str] = Field(default_factory=list)


def _match_quarantined_source(text: str) -> str | None:
    norm = re.sub(r"[\s_]+", "-", text.strip().lower())
    if not norm:
        return None
    if norm in _CANONICAL_QUARANTINED_SLUGS:
        return _CANONICAL_QUARANTINED_SLUGS[norm]
    for slug, original in _CANONICAL_QUARANTINED_SLUGS.items():
        if re.search(rf"(?:^|[/:\s\-\.]){re.escape(slug)}(?:$|[/:\s\-\.])", norm):
            return original
    return None


def _resolve_verified_asset_path(
    asset_id: str,
    raw_file_path: str,
    base: Path | None,
) -> tuple[Path | None, str | None]:
    """Validate an asset file path against symlinks and ``base_dir`` containment."""
    raw = Path(raw_file_path)
    if base is not None:
        if raw.is_absolute():
            candidate = raw
            try:
                rel_from_base = candidate.relative_to(base)
            except ValueError:
                return None, f"asset {asset_id!r} file_path escapes base_dir: {raw_file_path!r}"
        else:
            if ".." in raw.parts:
                return None, f"asset {asset_id!r} file_path traversal escapes base_dir: {raw_file_path!r}"
            rel_from_base = raw
            candidate = base / raw

        # Reject leaf and intermediate symlink components inside base_dir.
        cur = base
        for part in rel_from_base.parts:
            cur = cur / part
            if cur.is_symlink():
                return None, f"asset {asset_id!r} symlink forbidden in file_path: {raw_file_path!r}"

        resolved = candidate.resolve()
        try:
            resolved.relative_to(base)
        except ValueError:
            return None, f"asset {asset_id!r} resolved file_path escapes base_dir: {raw_file_path!r}"
        if not resolved.is_file():
            return None, f"asset {asset_id!r} file_path not found on disk: {raw_file_path!r}"
        return resolved, None

    # No base_dir supplied: still reject leaf symlinks and relative intermediate symlinks.
    if raw.is_symlink():
        return None, f"asset {asset_id!r} symlink forbidden in file_path: {raw_file_path!r}"
    if not raw.is_absolute():
        cur = Path.cwd()
        for part in raw.parts:
            cur = cur / part
            if cur.is_symlink():
                return None, f"asset {asset_id!r} symlink forbidden in file_path: {raw_file_path!r}"
    else:
        cur = Path(raw.anchor)
        for part in raw.parts[1:]:
            cur = cur / part
            if cur.is_symlink():
                return None, f"asset {asset_id!r} symlink forbidden in file_path: {raw_file_path!r}"
    if not raw.is_file():
        return None, f"asset {asset_id!r} file_path not found on disk: {raw_file_path!r}"
    return raw, None


class LicenseFirewall:
    """Enforces SPDX allowlist, NC quarantine boundaries, and on-disk SHA-256 integrity."""

    ALLOWLIST: frozenset[str] = COMMERCIAL_SPDX_ALLOWLIST
    QUARANTINED: frozenset[str] = QUARANTINED_NC_SOURCES

    @classmethod
    def audit_manifest(
        cls,
        records: Sequence[ProvenanceAssetRecord | Mapping[str, Any]],
        target_pool: TargetPool = "commercial_clean",
        *,
        base_dir: Path | str | None = None,
        verify_files: bool = True,
    ) -> LicenseAuditReport:
        if target_pool not in ("commercial_clean", "research_nc_eval_only"):
            raise LicenseViolationError(
                [f"unsupported target_pool: {target_pool!r}"],
                target_pool=str(target_pool),
            )
        if not records:
            raise LicenseViolationError(
                ["empty provenance manifest: at least one asset record is required"],
                target_pool=target_pool,
            )

        violations: list[str] = []
        verified_hashes = 0
        base = Path(base_dir).resolve() if base_dir is not None else None

        for idx, raw in enumerate(records):
            if isinstance(raw, ProvenanceAssetRecord):
                rec = raw
            elif isinstance(raw, Mapping):
                try:
                    rec = ProvenanceAssetRecord.model_validate(raw)
                except ValidationError as exc:
                    violations.append(f"record[{idx}] invalid provenance schema: {exc}")
                    continue
            else:
                violations.append(
                    f"record[{idx}] must be ProvenanceAssetRecord or mapping, got {type(raw).__name__}"
                )
                continue

            if target_pool == "commercial_clean":
                quarantined_src = (
                    _match_quarantined_source(rec.source)
                    or _match_quarantined_source(rec.asset_id)
                    or _match_quarantined_source(rec.upstream_url)
                )
                if quarantined_src is not None:
                    violations.append(
                        f"asset {rec.asset_id!r} references quarantined NC source {quarantined_src!r}"
                    )
                if rec.spdx_license not in cls.ALLOWLIST:
                    violations.append(
                        f"asset {rec.asset_id!r} license {rec.spdx_license!r} is not in commercial_clean SPDX allowlist"
                    )

            if verify_files and rec.file_path:
                resolved, path_err = _resolve_verified_asset_path(rec.asset_id, rec.file_path, base)
                if path_err is not None or resolved is None:
                    violations.append(path_err or f"asset {rec.asset_id!r} invalid file_path")
                else:
                    actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
                    expected = rec.sha256.lower()
                    if not hmac.compare_digest(actual, expected):
                        violations.append(
                            f"asset {rec.asset_id!r} SHA-256 tamper detected: expected {expected}, got {actual}"
                        )
                    else:
                        verified_hashes += 1

        if violations:
            raise LicenseViolationError(violations, target_pool=target_pool)

        return LicenseAuditReport(
            ok=True,
            target_pool=target_pool,
            checked_count=len(records),
            verified_hashes=verified_hashes,
        )


def verify_provenance_cli(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint that audits a JSON provenance manifest and returns exit code 42 on violation."""
    parser = argparse.ArgumentParser(
        prog="nerv-verify-provenance",
        description="Verify asset provenance manifest against NERV SPDX LicenseFirewall.",
    )
    parser.add_argument("--manifest", required=True, help="Path to JSON provenance manifest file")
    parser.add_argument(
        "--target-pool",
        "--pool",
        dest="target_pool",
        default="commercial_clean",
        choices=("commercial_clean", "research_nc_eval_only"),
        help="Target compliance pool (default: commercial_clean)",
    )
    parser.add_argument(
        "--base-dir",
        default=None,
        help="Base directory for resolving relative file_path entries (defaults to manifest parent)",
    )
    parser.add_argument(
        "--no-verify-files",
        action="store_true",
        help="Skip on-disk SHA-256 verification of file_path entries",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    manifest_path = Path(args.manifest)
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2

    if isinstance(payload, list):
        records = payload
    elif isinstance(payload, dict):
        records = payload.get("records") if "records" in payload else payload.get("assets", [])
    else:
        print(
            json.dumps({"ok": False, "error": "manifest JSON must be a list or object with 'records'/'assets'"}),
            file=sys.stderr,
        )
        return 2

    base_dir = Path(args.base_dir) if args.base_dir else manifest_path.parent
    try:
        report = LicenseFirewall.audit_manifest(
            records,
            target_pool=args.target_pool,
            base_dir=base_dir,
            verify_files=not args.no_verify_files,
        )
    except LicenseViolationError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": exc.EXIT_CODE,
                    "target_pool": exc.target_pool,
                    "violations": list(exc.violations),
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return exc.EXIT_CODE

    print(report.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(verify_provenance_cli())
