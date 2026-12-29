"""Typed code, status and retry flag taken from an error-marked external result.

Reached only from ``gateway.Gateway._call_external`` when the config names
``error_detail``. Only the three configured locations are read, and an excluded value is
named by a typed reason, never by its text.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any

from ad_mcp.external_admission import credential_in
from ad_mcp.external_config import ErrorDetailLocations, Secret

CODE_MAX_CHARS = 64
CODE_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")  # used only with fullmatch
STATUS_MIN = 0
STATUS_MAX = 999


class ExclusionReason(str, Enum):
    MISSING = "error_detail_missing"
    WRONG_TYPE = "error_detail_wrong_type"
    OUT_OF_BOUNDS = "error_detail_out_of_bounds"
    NOT_IDENTIFIER = "error_detail_not_identifier"
    CONTAINS_CREDENTIAL = "error_detail_contains_credential"


_TYPES = {"code": str, "status": int, "retryable": bool}
_ABSENT = object()


def extract(
    value: dict[str, Any], locations: ErrorDetailLocations, credential: Secret
) -> dict[str, dict[str, Any]]:
    """The values that pass every check, and a typed reason for each that does not."""
    values: dict[str, Any] = {}
    excluded: dict[str, str] = {}
    for name in ("code", "status", "retryable"):
        found = _at(value, getattr(locations, name))
        reason = _exclusion(name, found, credential)
        if reason is None:
            values[name] = found
        else:
            excluded[name] = reason.value
    return {"values": values, "excluded": excluded}


def _at(value: Any, path: tuple[str, ...]) -> Any:
    for key in path:
        if type(value) is not dict or key not in value:
            return _ABSENT
        value = value[key]
    return value


def _exclusion(name: str, found: Any, credential: Secret) -> ExclusionReason | None:
    """The first failed check, in a fixed order, or None when the value is carried."""
    if found is _ABSENT:
        return ExclusionReason.MISSING
    # Exact type: a bool is never a status and an int is never a retry flag.
    if type(found) is not _TYPES[name]:
        return ExclusionReason.WRONG_TYPE
    if credential_in(credential, found):
        return ExclusionReason.CONTAINS_CREDENTIAL
    if name == "code" and len(found) > CODE_MAX_CHARS:
        return ExclusionReason.OUT_OF_BOUNDS
    if name == "status" and not STATUS_MIN <= found <= STATUS_MAX:
        return ExclusionReason.OUT_OF_BOUNDS
    if name == "code" and CODE_PATTERN.fullmatch(found) is None:
        return ExclusionReason.NOT_IDENTIFIER
    return None
