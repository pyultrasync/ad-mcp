"""Per-upstream tool pins: report only, never enforcement.

With ``AD_MCP_TOOL_PIN_PATH`` set, the first listing of an upstream's configured tools
writes a fingerprint of each tool to a file outside the repository; each later listing is
compared with those pins and every change is reported as a typed ``ChangeReason``. A
change never decides what is admitted, refused or run, and existing pins are never
rewritten here.

The file holds sha256 fingerprints only: the sha256 of each tool's input schema, output
schema, annotations and description as canonical JSON. No schema or description text and no
call data are stored. An entry written before the description was pinned has no
``description`` key; it is read as well formed and its description counts as changed until
``ad-mcp repin-tools`` rewrites it. An optional top-level ``identities`` map holds, per
upstream, the sha256 of the url, command and args its config names (identity_digest); a
document without it is well formed and its upstreams are unchecked.

A refusal is typed: every failure to place, read, parse or write the file raises
``PinStoreError`` carrying a ``PinRefusal``, whose message never carries a path or
server text.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import settings, store

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FORMAT_VERSION = 1
_FILE_MODE = 0o600
_PARTS = ("input_schema", "output_schema", "annotations")
DESCRIPTION = "description"
IDENTITIES = "identities"
_ENTRY_KEYS = (frozenset(_PARTS), frozenset((*_PARTS, DESCRIPTION)))


class ChangeReason(str, Enum):
    TOOL_ADDED = "tool_added"
    TOOL_REMOVED = "tool_removed"
    INPUT_SCHEMA_CHANGED = "input_schema_changed"
    OUTPUT_SCHEMA_CHANGED = "output_schema_changed"
    ANNOTATIONS_CHANGED = "annotations_changed"
    DESCRIPTION_CHANGED = "description_changed"


_PART_REASONS = {
    "input_schema": ChangeReason.INPUT_SCHEMA_CHANGED,
    "output_schema": ChangeReason.OUTPUT_SCHEMA_CHANGED,
    "annotations": ChangeReason.ANNOTATIONS_CHANGED,
}


class PinRefusal(str, Enum):
    INSIDE_REPOSITORY = "inside_repository"
    UNREADABLE = "unreadable"
    MALFORMED = "malformed"
    WRITE_FAILED = "write_failed"


class PinStoreError(Exception):
    """A typed refusal; the message is the reason's value, never a path or server text."""

    def __init__(self, reason: PinRefusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class PinChange:
    tool: str
    reasons: tuple[ChangeReason, ...]


def _sha256(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def fingerprint(tool: Any) -> dict[str, str]:
    """The sha256 of each pinned part of a listed tool; None hashes as canonical null."""
    return {part: _sha256(getattr(tool, part)) for part in _PARTS}


def description_digest(tool: Any) -> str:
    """The sha256 of the tool's description as canonical JSON; None hashes as canonical null."""
    return _sha256(tool.description)


def identity_digest(spec: Any) -> str:
    """The sha256 of the address or command a config entry names: canonical JSON of its url,
    command and args only (never env, headers, credential or any other field)."""
    return _sha256({"url": spec.url, "command": spec.command, "args": list(spec.args)})


def identity_changed(
    path: Path | None, upstream: str, spec: Any, repo_root: Path | None = None
) -> bool:
    """The shared pre-open check: True only when a recorded identity exists for the upstream
    and is not exactly identity_digest(spec). No pin path, no file, no record for the upstream,
    a record without an identity (legacy), or a pin file refused with PinStoreError is
    unchecked: False, as Gateway._call_discovered reads it."""
    if path is None:
        return False
    try:
        recorded = read_identity(path, upstream, repo_root)
    except PinStoreError:
        return False
    return recorded is not None and recorded != identity_digest(spec)


def recorded_pins(pin_location: str, names: Iterable[str]) -> dict[str, Any]:
    """Each named upstream's recorded pins; an unset location, a missing entry or an unreadable
    pin file counts as no pins, as Gateway._call_discovered reads it."""
    recorded: dict[str, Any] = {}
    for name in names:
        pins: Any = {}
        if pin_location != "":
            try:
                pins = read_pins(Path(pin_location), name) or {}
            except PinStoreError:
                pins = {}
        recorded[name] = pins
    return recorded


def pins_of(listed: Any) -> dict[str, dict[str, str]]:
    return {t.name: {**fingerprint(t), DESCRIPTION: description_digest(t)} for t in listed}


def diff(pins: dict[str, dict[str, str]], listed: Any) -> tuple[PinChange, ...]:
    """Each change between stored pins and a listing, sorted by tool name.

    Comparison is exact string equality of the stored and current digests; a stored entry
    with no description digest always reports description_changed.
    """
    current = pins_of(listed)
    changes: list[PinChange] = []
    for name in sorted(set(pins) | set(current)):
        if name not in pins:
            changes.append(PinChange(name, (ChangeReason.TOOL_ADDED,)))
        elif name not in current:
            changes.append(PinChange(name, (ChangeReason.TOOL_REMOVED,)))
        else:
            reasons = tuple(_PART_REASONS[p] for p in _PARTS if pins[name][p] != current[name][p])
            # An entry pinned before descriptions were pinned has no key: always changed.
            if pins[name].get(DESCRIPTION) != current[name][DESCRIPTION]:
                reasons += (ChangeReason.DESCRIPTION_CHANGED,)
            if reasons:
                changes.append(PinChange(name, reasons))
    return tuple(changes)


def _checked(path: Path, repo_root: Path) -> Path:
    # Resolve symlinks and relative paths before any read or write; a location inside
    # the repository is refused.
    try:
        resolved = path.resolve()
        root = repo_root.resolve()
    except (RuntimeError, OSError):
        raise PinStoreError(PinRefusal.UNREADABLE) from None
    if resolved.is_relative_to(root):
        raise PinStoreError(PinRefusal.INSIDE_REPOSITORY)
    return path


def _well_formed(document: Any) -> bool:
    if type(document) is not dict:
        return False
    if document.get("format_version") != _FORMAT_VERSION:
        return False
    identities = document.get(IDENTITIES, {})
    if type(identities) is not dict or not all(type(v) is str for v in identities.values()):
        return False
    upstreams = document.get("upstreams")
    if type(upstreams) is not dict:
        return False
    for tools in upstreams.values():
        if type(tools) is not dict:
            return False
        for entry in tools.values():
            if type(entry) is not dict or frozenset(entry) not in _ENTRY_KEYS:
                return False
            if not all(type(v) is str for v in entry.values()):
                return False
    return True


def _read_document(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (UnicodeDecodeError, OSError):
        raise PinStoreError(PinRefusal.UNREADABLE) from None
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):
        raise PinStoreError(PinRefusal.MALFORMED) from None
    if not _well_formed(document):
        raise PinStoreError(PinRefusal.MALFORMED)
    return document


def read_pins(
    path: Path, upstream: str, repo_root: Path | None = None
) -> dict[str, dict[str, str]] | None:
    """The upstream's stored pins, or None when the file or the upstream has none."""
    _checked(path, _REPO_ROOT if repo_root is None else repo_root)
    document = _read_document(path)
    if document is None or upstream not in document["upstreams"]:
        return None
    return document["upstreams"][upstream]


def read_identity(path: Path, upstream: str, repo_root: Path | None = None) -> str | None:
    """The upstream's recorded identity digest, or None when the file or record has none."""
    _checked(path, _REPO_ROOT if repo_root is None else repo_root)
    document = _read_document(path)
    if document is None:
        return None
    return document.get(IDENTITIES, {}).get(upstream)


def write_pins(
    path: Path,
    upstream: str,
    pins: dict[str, dict[str, str]],
    repo_root: Path | None = None,
    *,
    identity: str | None = None,
) -> None:
    """Store the upstream's pins, keeping every other upstream's; parents are not created.

    identity None leaves any stored identity for the upstream unchanged.
    """
    _checked(path, _REPO_ROOT if repo_root is None else repo_root)
    document = _read_document(path)
    if document is None:
        document = {"format_version": _FORMAT_VERSION, "upstreams": {}}
    document["upstreams"][upstream] = pins
    if identity is not None:
        document.setdefault(IDENTITIES, {})[upstream] = identity
    data = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        store._replace_atomically(path, data, mode=_FILE_MODE)
    except OSError:
        raise PinStoreError(PinRefusal.WRITE_FAILED) from None


def check_listing(
    upstream: str,
    listed: Any,
    env: dict[str, str] | None = None,
    repo_root: Path | None = None,
    *,
    identity: str | None = None,
) -> tuple[PinChange, ...]:
    """Pin the listing on first sight; afterwards report each change. Report only.

    Off (returns ()) while ``AD_MCP_TOOL_PIN_PATH`` is unset or blank. Existing pins are
    never rewritten here.
    identity is recorded only on first sight.
    """
    location = settings.load_settings(env).tool_pin_path
    if location == "":
        return ()
    path = Path(location)
    stored = read_pins(path, upstream, repo_root)
    if stored is None:
        write_pins(path, upstream, pins_of(list(listed)), repo_root, identity=identity)
        return ()
    return diff(stored, listed)
