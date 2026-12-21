"""Runtime Protocol 3.3 constants and backward-compatible peer negotiation helpers."""
from __future__ import annotations

from .contracts import (
    ACCEPTED_PROTOCOL_MINORS,
    CAPABILITIES_URI,
    CONFIG_URI,
    CONTROL_META_KEY,
    CONTROL_TRANSPORT,
    ENTRY_POINT_GROUP,
    GUIDANCE_PROMPT,
    MUTATING_KINDS,
    NON_MUTATING_KINDS,
    OBSERVATION_URI,
    PROTOCOL_MAJOR,
    PROTOCOL_MINOR,
    RuntimeManifest,
    is_protocol_compatible,
)

PROTOCOL_VERSION: tuple[int, int] = (PROTOCOL_MAJOR, PROTOCOL_MINOR)
ACCEPTED_PROTOCOL_VERSIONS: frozenset[tuple[int, int]] = frozenset(
    (PROTOCOL_MAJOR, minor) for minor in ACCEPTED_PROTOCOL_MINORS
)


def check_peer_protocol(protocol_major: int, protocol_minor: int) -> None:
    """Validate that a peer protocol version is compatible with Protocol 3.3 (accepts 3.1, 3.2, 3.3)."""
    if isinstance(protocol_major, bool) or not isinstance(protocol_major, int):
        raise ValueError("incompatible runtime protocol major")
    if isinstance(protocol_minor, bool) or not isinstance(protocol_minor, int):
        raise ValueError("incompatible runtime protocol minor")
    if protocol_major != PROTOCOL_MAJOR:
        raise ValueError(
            f"incompatible runtime protocol major: expected {PROTOCOL_MAJOR}, got {protocol_major}"
        )
    if protocol_minor not in ACCEPTED_PROTOCOL_MINORS:
        raise ValueError(
            f"incompatible runtime protocol minor: expected one of {sorted(ACCEPTED_PROTOCOL_MINORS)}, "
            f"got {protocol_minor}"
        )


__all__ = [
    "ACCEPTED_PROTOCOL_MINORS",
    "ACCEPTED_PROTOCOL_VERSIONS",
    "CAPABILITIES_URI",
    "CONFIG_URI",
    "CONTROL_META_KEY",
    "CONTROL_TRANSPORT",
    "ENTRY_POINT_GROUP",
    "GUIDANCE_PROMPT",
    "MUTATING_KINDS",
    "NON_MUTATING_KINDS",
    "OBSERVATION_URI",
    "PROTOCOL_MAJOR",
    "PROTOCOL_MINOR",
    "PROTOCOL_VERSION",
    "RuntimeManifest",
    "check_peer_protocol",
    "is_protocol_compatible",
]
