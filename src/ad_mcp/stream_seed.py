"""The registered workload stream seed, derived only from two given hashes.

Inputs: ``definition_sha256`` and ``materials_sha256``, each a bare 64-character lowercase
SHA-256 hex digest (the shape of ``registered_values.content_sha256`` and ``hashlib``'s
``hexdigest()``): no ``sha256:`` prefix, no uppercase. Anything else is refused with a typed
``SeedRefused``; nothing is stripped or normalised.

Seed: ``int.from_bytes(sha256(f"{definition_sha256}:{materials_sha256}".encode("utf-8"))
.digest()[:8], "big")``. Argument order matters. No clock, environment or random state.
"""

from __future__ import annotations

import hashlib
from enum import Enum

_HEX_DIGITS = frozenset("0123456789abcdef")


class SeedRefusal(str, Enum):
    EMPTY = "empty"
    MALFORMED = "malformed"


class SeedRefused(Exception):
    def __init__(self, reason: SeedRefusal, field: str) -> None:
        self.reason = reason
        self.field = field
        super().__init__(reason.value)


def _checked(field: str, value: object) -> str:
    if type(value) is not str:
        raise SeedRefused(SeedRefusal.MALFORMED, field)
    if value == "":
        raise SeedRefused(SeedRefusal.EMPTY, field)
    if len(value) != 64 or not set(value) <= _HEX_DIGITS:
        raise SeedRefused(SeedRefusal.MALFORMED, field)
    return value


def derive(definition_sha256: str, materials_sha256: str) -> int:
    """Return the stream seed for the two hashes: the first 8 digest bytes, big-endian.

    The definition hash is checked first, then the materials hash; the first bad one is
    refused with ``SeedRefused`` naming its field.
    """
    definition = _checked("definition_sha256", definition_sha256)
    materials = _checked("materials_sha256", materials_sha256)
    digest = hashlib.sha256(f"{definition}:{materials}".encode()).digest()
    return int.from_bytes(digest[:8], "big")
