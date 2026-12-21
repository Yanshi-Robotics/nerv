"""Cryptographic Skill OS TrustStore defaulting to v2 operator pins with opt-in v3 Ed25519."""
from __future__ import annotations

import base64
from collections.abc import Iterable
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nerv_runtime_sdk.skill_v2 import SkillIntegrityError, SkillPackageManifest

STORE_VERSION_V2: Literal[2] = 2
STORE_VERSION_V3: Literal[3] = 3
SIGNATURE_FILENAME = "skill.sig.json"
_MANIFEST_DOMAIN_PREFIX = b"NERV-SKILL-V2-MANIFEST\n"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")


class TrustVerificationError(RuntimeError):
    """Base fail-closed error raised when a skill package fails TrustStore verification."""


class TrustDowngradeError(TrustVerificationError):
    """Raised on store-version or semantic-version downgrade attack."""


class TrustKeyError(TrustVerificationError):
    """Raised when a v3 Ed25519 signing key is missing or unknown."""


class TrustKeyRevokedError(TrustVerificationError):
    """Raised when a v3 Ed25519 signing key or v2 operator hash pin has been revoked."""


class TrustSignatureError(TrustVerificationError):
    """Raised when a v3 Ed25519 cryptographic signature is invalid or tampered."""


class SkillSignatureBundle(BaseModel):
    """Detached Ed25519 signature envelope over a canonical ``SkillPackageManifest``."""

    model_config = ConfigDict(extra="forbid")

    store_version: int = Field(ge=1, le=10)
    algorithm: Literal["ed25519"] = "ed25519"
    skill_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    key_id: str = Field(min_length=1, max_length=128)
    manifest_sha256: str = Field(min_length=64, max_length=64)
    signature_b64: str = Field(min_length=1)
    signed_at_ns: int = Field(default=0, ge=0)

    @field_validator("manifest_sha256")
    @classmethod
    def _validate_digest(cls, value: str) -> str:
        low = value.strip().lower()
        if not _SHA256_RE.match(low):
            raise ValueError(f"Invalid manifest_sha256 digest: {value!r}")
        return low


@dataclass(frozen=True, slots=True)
class TrustVerificationReceipt:
    """Immutable audit receipt produced on successful TrustStore verification."""

    ok: bool
    store_version: Literal[2, 3]
    skill_id: str
    version: str
    manifest_sha256: str
    verified_files: int
    key_id: str = ""
    operator_id: str = ""
    verified_at_ns: int = 0


def _parse_semver(version: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    """Parse ``major.minor.patch[-prerelease]`` per SemVer 2.0.0 precedence rules.

    Release versions outrank any pre-release of the same ``major.minor.patch``.
    Dot-separated pre-release identifiers compare numerically when all-digit
    (with numeric identifiers lower precedence than alphanumeric identifiers).
    """
    m = _SEMVER_RE.match(version.strip())
    if not m:
        raise TrustVerificationError(f"Invalid semantic version: {version!r}")
    pre_raw = m.group(4)
    if pre_raw is None:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 1, ())
    parts = pre_raw.split(".")
    if any(not p for p in parts):
        raise TrustVerificationError(f"Invalid empty pre-release identifier in semantic version: {version!r}")
    pre_key: list[tuple[int, int | str]] = []
    for part in parts:
        if part.isdigit():
            pre_key.append((0, int(part)))
        else:
            pre_key.append((1, part))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, tuple(pre_key))


def _assert_no_symlink_in_path(path: Path) -> Path:
    """Reject symlinks on the target path or any ancestor directory without following symlinks."""
    abs_path = Path(os.path.abspath(path))
    cur = Path(abs_path.anchor)
    for part in abs_path.parts[1:]:
        cur = cur / part
        if cur.is_symlink():
            raise SkillIntegrityError(f"Refusing to traverse symlink component in path: {cur}")
    return abs_path


def canonical_manifest_payload(manifest: SkillPackageManifest) -> bytes:
    """Serialize a ``SkillPackageManifest`` into deterministic domain-separated signing bytes."""
    body = json.dumps(
        manifest.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return _MANIFEST_DOMAIN_PREFIX + body


def compute_manifest_sha256(manifest: SkillPackageManifest) -> str:
    """Compute canonical SHA-256 hex digest covering manifest metadata and ``sha256_tree``."""
    return hashlib.sha256(canonical_manifest_payload(manifest)).hexdigest()


def _assert_no_symlinks_in_dir(root: Path) -> Path:
    if root.is_symlink() or not root.is_dir():
        raise SkillIntegrityError(f"Skill package root must be a non-symlink directory: {root}")
    for cur_root, dirs, files in os.walk(root, followlinks=False):
        base = Path(cur_root)
        for name in (*dirs, *files):
            p = base / name
            if p.is_symlink():
                raise SkillIntegrityError(f"Symlink forbidden inside skill package: {p.relative_to(root).as_posix()}")
    return root.resolve()


def generate_ed25519_keypair() -> tuple[bytes, bytes]:
    """Generate a real Ed25519 keypair ``(private_key_32b, public_key_32b)`` via ``cryptography``."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    priv_raw = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub_raw = pub.public_bytes(Encoding.Raw, PublicFormat.Raw)
    return priv_raw, pub_raw


def sign_skill_manifest(
    manifest: SkillPackageManifest,
    private_key_bytes: bytes,
    *,
    key_id: str,
    package_dir: Path | str | None = None,
    signed_at_ns: int | None = None,
) -> SkillSignatureBundle:
    """Create a real Ed25519 detached ``SkillSignatureBundle`` over ``manifest`` (+ tree check)."""
    if len(private_key_bytes) != 32:
        raise TrustKeyError(f"Ed25519 raw private key must be 32 bytes, got {len(private_key_bytes)}")
    if not key_id or not key_id.strip():
        raise TrustKeyError("key_id must be a non-empty string")
    if package_dir is not None:
        root = _assert_no_symlinks_in_dir(Path(package_dir))
        manifest.verify_tree(
            root,
            strict_no_extra_files=True,
            manifest_filenames=("skill.json", "skill.yaml", SIGNATURE_FILENAME),
        )

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.from_private_bytes(private_key_bytes)
    payload = canonical_manifest_payload(manifest)
    digest = hashlib.sha256(payload).hexdigest()
    sig_raw = priv.sign(payload)
    return SkillSignatureBundle(
        store_version=STORE_VERSION_V3,
        algorithm="ed25519",
        skill_id=manifest.skill_id,
        version=manifest.version,
        key_id=key_id.strip(),
        manifest_sha256=digest,
        signature_b64=base64.b64encode(sig_raw).decode("ascii"),
        signed_at_ns=time.monotonic_ns() if signed_at_ns is None else int(signed_at_ns),
    )


class KernelTrustStore:
    """Fail-closed Skill OS TrustStore supporting v2 operator hash pins (default) and v3 Ed25519.

    - Defaults strictly to ``store_version = 2`` (manual operator SHA-256 approval pins).
    - ``store_version = 3`` enforces real ``cryptography`` Ed25519 detached signatures over
      the canonical manifest + verified SHA-256 file tree.
    - Enforces anti-downgrade on both ``store_version`` and per-skill semantic version,
      explicit key/pin revocation, and zero-symlink containment.
    """

    STORE_VERSION: Literal[2] = STORE_VERSION_V2

    def __init__(
        self,
        *,
        store_version: Literal[2, 3] = STORE_VERSION_V2,
        reject_version_downgrade: bool = True,
    ) -> None:
        if store_version not in (STORE_VERSION_V2, STORE_VERSION_V3):
            raise ValueError(f"Unsupported TrustStore version: {store_version!r} (expected 2 or 3)")
        self._lock = threading.Lock()
        self._store_version: Literal[2, 3] = store_version
        self._reject_version_downgrade = bool(reject_version_downgrade)
        # v2 pins: skill_id -> {manifest_sha256: operator_id}
        self._v2_pins: dict[str, dict[str, str]] = {}
        self._revoked_v2_pins: set[tuple[str, str]] = set()
        # v3 Ed25519 public keys: key_id -> raw 32-byte public key
        self._v3_keys: dict[str, bytes] = {}
        self._revoked_v3_keys: dict[str, str] = {}
        # Anti-downgrade semver high-water mark per skill_id
        self._verified_high_water: dict[str, str] = {}

    @property
    def store_version(self) -> Literal[2, 3]:
        return self._store_version

    def approve_v2_pin(
        self,
        skill_id: str,
        manifest_sha256: str,
        *,
        operator_id: str = "operator",
    ) -> None:
        """Pin an operator-approved canonical manifest SHA-256 for TrustStore v2."""
        digest = manifest_sha256.strip().lower()
        if not _SHA256_RE.match(digest):
            raise ValueError(f"Invalid SHA-256 hex digest: {manifest_sha256!r}")
        with self._lock:
            if (skill_id, digest) in self._revoked_v2_pins:
                raise TrustKeyRevokedError(
                    f"Cannot re-approve revoked operator v2 hash pin for {skill_id!r} ({digest[:12]}...)"
                )
            self._v2_pins.setdefault(skill_id, {})[digest] = str(operator_id or "operator")

    def approve_v2_manifest(
        self,
        manifest: SkillPackageManifest,
        *,
        operator_id: str = "operator",
    ) -> str:
        """Compute canonical SHA-256 of ``manifest`` and pin it under TrustStore v2."""
        digest = compute_manifest_sha256(manifest)
        self.approve_v2_pin(manifest.skill_id, digest, operator_id=operator_id)
        return digest

    def revoke_v2_pin(self, skill_id: str, manifest_sha256: str) -> None:
        """Revoke an operator v2 hash pin immediately."""
        digest = manifest_sha256.strip().lower()
        with self._lock:
            if skill_id in self._v2_pins:
                self._v2_pins[skill_id].pop(digest, None)
            self._revoked_v2_pins.add((skill_id, digest))

    def add_trusted_public_key(self, key_id: str, public_key_bytes: bytes) -> None:
        """Register a raw 32-byte Ed25519 public key for TrustStore v3."""
        kid = key_id.strip()
        if not kid:
            raise TrustKeyError("key_id must be non-empty")
        if len(public_key_bytes) != 32:
            raise TrustKeyError(f"Ed25519 raw public key must be 32 bytes, got {len(public_key_bytes)}")
        with self._lock:
            if kid in self._revoked_v3_keys:
                raise TrustKeyRevokedError(f"Cannot re-add revoked key_id {kid!r}")
            self._v3_keys[kid] = bytes(public_key_bytes)

    def revoke_public_key(self, key_id: str, *, reason: str = "revoked") -> None:
        """Permanently revoke an Ed25519 key_id so all signatures from it fail closed."""
        kid = key_id.strip()
        with self._lock:
            self._v3_keys.pop(kid, None)
            self._revoked_v3_keys[kid] = str(reason or "revoked")

    def is_key_revoked(self, key_id: str) -> bool:
        with self._lock:
            return key_id.strip() in self._revoked_v3_keys

    def _load_detached_signature(self, root: Path) -> SkillSignatureBundle:
        sig_path = root / SIGNATURE_FILENAME
        if sig_path.is_symlink():
            raise SkillIntegrityError(f"Symlink forbidden for detached signature: {SIGNATURE_FILENAME}")
        if not sig_path.is_file():
            raise TrustDowngradeError(
                f"TrustStore v3 requires detached Ed25519 signature {SIGNATURE_FILENAME}; "
                "unsigned or v2-only package rejected (downgrade blocked)."
            )
        try:
            raw = json.loads(sig_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TrustSignatureError(f"Malformed detached signature file {SIGNATURE_FILENAME}: {exc}") from exc
        if isinstance(raw, dict) and raw.get("store_version", 0) < STORE_VERSION_V3:
            raise TrustDowngradeError(
                f"Signature store_version={raw.get('store_version')!r} rejected by TrustStore v3 (downgrade blocked)."
            )
        try:
            return SkillSignatureBundle.model_validate(raw)
        except Exception as exc:
            raise TrustSignatureError(f"Invalid SkillSignatureBundle schema: {exc}") from exc

    def verify_package(
        self,
        manifest: SkillPackageManifest,
        package_dir: Path | str,
        *,
        signature: SkillSignatureBundle | dict[str, Any] | None = None,
        strict_no_extra_files: bool = True,
        allow_meta_files: Iterable[str] = ("skill.json", "skill.yaml", SIGNATURE_FILENAME),
    ) -> TrustVerificationReceipt:
        """Verify package path hygiene, file SHA-256 tree, anti-downgrade, and v2/v3 trust."""
        root = _assert_no_symlinks_in_dir(Path(package_dir))
        verified_tree = manifest.verify_tree(
            root,
            strict_no_extra_files=strict_no_extra_files,
            manifest_filenames=allow_meta_files,
        )
        payload = canonical_manifest_payload(manifest)
        digest = hashlib.sha256(payload).hexdigest()

        with self._lock:
            store_ver = self._store_version
            prev_ver = self._verified_high_water.get(manifest.skill_id)
            if self._reject_version_downgrade and prev_ver is not None:
                if _parse_semver(manifest.version) < _parse_semver(prev_ver):
                    raise TrustDowngradeError(
                        f"Semantic version downgrade rejected for {manifest.skill_id!r}: "
                        f"{manifest.version!r} < previously trusted {prev_ver!r}"
                    )

            if store_ver == STORE_VERSION_V2:
                if (manifest.skill_id, digest) in self._revoked_v2_pins:
                    raise TrustKeyRevokedError(
                        f"Operator v2 hash pin for {manifest.skill_id!r} ({digest[:12]}...) is revoked"
                    )
                pinned = self._v2_pins.get(manifest.skill_id, {})
                matched_op: str | None = None
                for pin_hex, op_id in pinned.items():
                    if hmac.compare_digest(pin_hex, digest):
                        matched_op = op_id
                        break
                if matched_op is None:
                    raise TrustVerificationError(
                        f"Skill {manifest.skill_id!r}@{manifest.version} ({digest[:12]}...) "
                        "is not approved in TrustStore v2 operator hash pins"
                    )
                self._verified_high_water[manifest.skill_id] = manifest.version
                return TrustVerificationReceipt(
                    ok=True,
                    store_version=STORE_VERSION_V2,
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    manifest_sha256=digest,
                    verified_files=len(verified_tree),
                    operator_id=matched_op,
                    verified_at_ns=time.monotonic_ns(),
                )

            # Store version 3: real Ed25519 verification.
            if signature is None:
                sig_bundle = self._load_detached_signature(root)
            elif isinstance(signature, SkillSignatureBundle):
                sig_bundle = signature
            else:
                if isinstance(signature, dict) and signature.get("store_version", 0) < STORE_VERSION_V3:
                    raise TrustDowngradeError(
                        f"Signature store_version={signature.get('store_version')!r} rejected by TrustStore v3"
                    )
                sig_bundle = SkillSignatureBundle.model_validate(signature)

            if sig_bundle.store_version < STORE_VERSION_V3:
                raise TrustDowngradeError(
                    f"Signature store_version={sig_bundle.store_version} rejected by TrustStore v3 (downgrade blocked)"
                )
            if sig_bundle.skill_id != manifest.skill_id or sig_bundle.version != manifest.version:
                raise TrustSignatureError(
                    f"Signature target {sig_bundle.skill_id}@{sig_bundle.version} does not match "
                    f"manifest {manifest.skill_id}@{manifest.version}"
                )
            if not hmac.compare_digest(sig_bundle.manifest_sha256, digest):
                raise TrustSignatureError(
                    f"Manifest digest mismatch: signature has {sig_bundle.manifest_sha256}, actual {digest}"
                )
            kid = sig_bundle.key_id
            if kid in self._revoked_v3_keys:
                raise TrustKeyRevokedError(
                    f"Signing key {kid!r} is revoked ({self._revoked_v3_keys[kid]})"
                )
            pub_raw = self._v3_keys.get(kid)
            if pub_raw is None:
                raise TrustKeyError(f"Unknown Ed25519 signing key_id: {kid!r}")

        # Run cryptographic Ed25519 verify outside lock.
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        try:
            sig_bytes = base64.b64decode(sig_bundle.signature_b64, validate=True)
        except Exception as exc:
            raise TrustSignatureError(f"Malformed base64 signature: {exc}") from exc
        if len(sig_bytes) != 64:
            raise TrustSignatureError(f"Ed25519 signature must be 64 bytes, got {len(sig_bytes)}")

        pub = Ed25519PublicKey.from_public_bytes(pub_raw)
        try:
            pub.verify(sig_bytes, payload)
        except InvalidSignature as exc:
            raise TrustSignatureError(
                f"Invalid Ed25519 signature for {manifest.skill_id!r}@{manifest.version} (key_id={kid!r})"
            ) from exc

        with self._lock:
            if kid in self._revoked_v3_keys:
                raise TrustKeyRevokedError(
                    f"Signing key {kid!r} was revoked concurrently ({self._revoked_v3_keys[kid]})"
                )
            if self._v3_keys.get(kid) != pub_raw:
                raise TrustKeyError(f"Signing key {kid!r} was removed or rotated concurrently")
            prev_ver = self._verified_high_water.get(manifest.skill_id)
            if self._reject_version_downgrade and prev_ver is not None:
                if _parse_semver(manifest.version) < _parse_semver(prev_ver):
                    raise TrustDowngradeError(
                        f"Semantic version downgrade rejected for {manifest.skill_id!r}: {manifest.version!r}"
                    )
            self._verified_high_water[manifest.skill_id] = manifest.version

        return TrustVerificationReceipt(
            ok=True,
            store_version=STORE_VERSION_V3,
            skill_id=manifest.skill_id,
            version=manifest.version,
            manifest_sha256=digest,
            verified_files=len(verified_tree),
            key_id=kid,
            verified_at_ns=time.monotonic_ns(),
        )

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "store_version": self._store_version,
                "reject_version_downgrade": self._reject_version_downgrade,
                "v2_pins": {sid: dict(pins) for sid, pins in self._v2_pins.items()},
                "revoked_v2_pins": sorted([list(item) for item in self._revoked_v2_pins]),
                "v3_keys": {kid: base64.b64encode(raw).decode("ascii") for kid, raw in self._v3_keys.items()},
                "revoked_v3_keys": dict(self._revoked_v3_keys),
                "verified_high_water": dict(self._verified_high_water),
            }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> KernelTrustStore:
        ver = int(data.get("store_version", STORE_VERSION_V2))
        if ver not in (STORE_VERSION_V2, STORE_VERSION_V3):
            raise ValueError(f"Unsupported store_version: {ver!r}")
        store = cls(
            store_version=ver,  # type: ignore[arg-type]
            reject_version_downgrade=bool(data.get("reject_version_downgrade", True)),
        )
        for sid, pins in (data.get("v2_pins") or {}).items():
            for digest, op in pins.items():
                store.approve_v2_pin(sid, digest, operator_id=op)
        for item in data.get("revoked_v2_pins") or []:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                store.revoke_v2_pin(str(item[0]), str(item[1]))
        for kid, b64 in (data.get("v3_keys") or {}).items():
            store.add_trusted_public_key(str(kid), base64.b64decode(b64))
        for kid, reason in (data.get("revoked_v3_keys") or {}).items():
            store.revoke_public_key(str(kid), reason=str(reason))
        with store._lock:
            for sid, ver_s in (data.get("verified_high_water") or {}).items():
                store._verified_high_water[str(sid)] = str(ver_s)
        return store

    def save(self, path: Path | str) -> None:
        target = _assert_no_symlink_in_path(Path(path))
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True).encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(target), flags, 0o600)
        except OSError as exc:
            raise SkillIntegrityError(f"Refusing to write TrustStore safely to {target}: {exc}") from exc
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    @classmethod
    def load(cls, path: Path | str) -> KernelTrustStore:
        src = _assert_no_symlink_in_path(Path(path))
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(src), flags)
        except OSError as exc:
            raise SkillIntegrityError(f"Refusing to load TrustStore safely from {src}: {exc}") from exc
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read().decode("utf-8")
        return cls.from_dict(json.loads(raw))
