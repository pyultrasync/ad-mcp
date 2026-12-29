"""Load an operator's operation file for ``ad-mcp run-operation`` and parse its arguments.

The file must sit outside the repository. A model-written operation (trust_tier
``generated_unreviewed``) and any operation whose effect_class is not ``read_only`` are
refused, whatever any setting says: this module reads no setting. Loading opens no network
connection. Every refusal is an ``OperationFileError`` naming only a reason and a field.
``load_submission`` applies the same file checks and the read_only check, then sets
trust_tier to ``generated_unreviewed`` whatever the file claims, and returns the claim
apart from the operation. It is ``read_submission`` (file checks only) followed by
``submission_from_data`` (content checks only); ``ad-mcp run-submitted-code`` calls the
first, and ``cli.run_submitted_operation`` the second.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
# The repository's typed mark of model-written code, the same value runner.py checks.
_MODEL_WRITTEN_TIER = "generated_unreviewed"
_READ_ONLY = "read_only"
_TRUST_TIERS = ("primitive", "generated_unreviewed", "promoted_reviewed")


class OperationFileReason(str, Enum):
    INSIDE_REPOSITORY = "inside_repository"
    UNREADABLE = "unreadable"
    NOT_JSON = "not_json"
    NOT_AN_OBJECT = "not_an_object"
    MODEL_WRITTEN = "model_written"
    NOT_READ_ONLY = "not_read_only"
    MALFORMED_ARGUMENT = "malformed_argument"
    ARGUMENT_NOT_JSON = "argument_not_json"
    DUPLICATE_ARGUMENT = "duplicate_argument"


class OperationFileError(Exception):
    """A refused operation file or argument; the message names only reason and field."""

    def __init__(self, reason: OperationFileReason, field: str) -> None:
        # Never the file's contents or an argument value: this text may be logged.
        super().__init__(f"{reason.value}: {field}")
        self.reason = reason
        self.field = field


def _read_object(path: Path, repo_root: Path) -> dict[str, Any]:
    """Read ``path`` as one JSON object from outside ``repo_root``, or refuse."""
    if path.resolve().is_relative_to(repo_root.resolve()):
        raise OperationFileError(OperationFileReason.INSIDE_REPOSITORY, "operation")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise OperationFileError(OperationFileReason.UNREADABLE, "operation") from None
    try:
        data = json.loads(text)
    except ValueError:
        raise OperationFileError(OperationFileReason.NOT_JSON, "operation") from None
    if type(data) is not dict:
        raise OperationFileError(OperationFileReason.NOT_AN_OBJECT, "operation")
    return data


def load_operation(path: Path, repo_root: Path = _REPO_ROOT) -> dict[str, Any]:
    """Read the operation at ``path``, refusing in a fixed order of checks."""
    data = _read_object(path, repo_root)
    if data.get("trust_tier") == _MODEL_WRITTEN_TIER:
        raise OperationFileError(OperationFileReason.MODEL_WRITTEN, "trust_tier")
    if data.get("effect_class") != _READ_ONLY:
        raise OperationFileError(OperationFileReason.NOT_READ_ONLY, "effect_class")
    return data


@dataclass(frozen=True)
class Submission:
    """A submitted operation, forced to model-written, and the trust_tier it claimed."""

    operation: dict[str, Any]
    claimed_trust_tier: str | None


def read_submission(path: Path, repo_root: Path = _REPO_ROOT) -> dict[str, Any]:
    """Read a submitted operation file: the file checks only, no check on its content."""
    return _read_object(path, repo_root)


def submission_from_data(data: dict[str, Any]) -> Submission:
    """Check a submitted operation's content; its trust_tier is always ``generated_unreviewed``."""
    if data.get("effect_class") != _READ_ONLY:
        raise OperationFileError(OperationFileReason.NOT_READ_ONLY, "effect_class")
    claimed = data.get("trust_tier")
    return Submission(
        operation={**data, "trust_tier": _MODEL_WRITTEN_TIER},
        claimed_trust_tier=claimed if type(claimed) is str and claimed in _TRUST_TIERS else None,
    )


def load_submission(path: Path, repo_root: Path = _REPO_ROOT) -> Submission:
    """Read a submitted operation; its trust_tier is always ``generated_unreviewed``."""
    return submission_from_data(_read_object(path, repo_root))


def parse_arguments(pairs: Sequence[str]) -> dict[str, Any]:
    """Parse ``NAME=JSON`` pairs; every value must be exactly one JSON value."""
    parsed: dict[str, Any] = {}
    for index, pair in enumerate(pairs):
        name, sep, raw = pair.partition("=")
        if sep == "" or not name.isidentifier():
            raise OperationFileError(OperationFileReason.MALFORMED_ARGUMENT, f"arg {index}")
        if name in parsed:
            raise OperationFileError(OperationFileReason.DUPLICATE_ARGUMENT, f"arg {index}")
        try:
            parsed[name] = json.loads(raw)
        except ValueError:
            raise OperationFileError(
                OperationFileReason.ARGUMENT_NOT_JSON, f"arg {index}"
            ) from None
    return parsed
