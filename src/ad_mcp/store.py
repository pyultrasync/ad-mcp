"""Filesystem store of operation JSON documents.

Visibility follows CONTRACT.md: an operation is visible to the session
that generated it until a recorded promotion event makes it ``promoted``,
after which every session can see it.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import contract


class OperationNotFound(KeyError):
    """No stored operation matches the requested name, version and session."""


class InvalidOperationKey(ValueError):
    """``name`` or ``version`` could not be used to build a safe store path."""


class DuplicateOperationHash(ValueError):
    """A ``name@version`` already stored with a different ``code_sha256``.

    CONTRACT.md step 5a: one ``name@version`` never maps to two different
    hashes.
    """


class InvalidSearchFilter(ValueError):
    """``find`` was given both ``name`` and ``word``, or an empty or whitespace-only filter."""


class BadFileReason(str, Enum):
    """Why one store file could not be listed."""

    UNREADABLE = "unreadable"
    NOT_UTF8 = "not_utf8"
    NOT_JSON = "not_json"
    NOT_OBJECT = "not_object"
    BAD_FIELD = "missing_or_invalid_field"
    UNKNOWN_FORMAT = "unknown_format_number"


@dataclass(frozen=True)
class BadStoreFile:
    """One store file that could not be loaded or checked.

    Named by its file name in a listing, by its full path on a get, put or promote.
    """

    file: str
    reason: BadFileReason


class BadStoreFiles(ValueError):
    """``find`` met store files it could not load or check; ``problems`` names each one."""

    def __init__(self, problems: list[BadStoreFile]) -> None:
        self.problems = problems
        super().__init__(", ".join(f"{p.file}: {p.reason.value}" for p in problems))


_LISTED_FIELDS = ("name", "version", "summary")


def _visible_to(operation: dict[str, Any], session_id: str) -> bool:
    # The one visibility rule (CONTRACT.md, PEP-2): promoted, or this session's own.
    visibility = operation["visibility"]
    return visibility == "promoted" or visibility == f"session:{session_id}"


def _path_for(root: Path, name: str, version: str) -> Path:
    # name and version are normally pre-validated by contract.py's naming and
    # semver patterns, but this module builds a filesystem path from them and
    # does not assume a caller validated first: a stray "/" or ".." must
    # never let a lookup escape the store directory.
    for part, label in ((name, "name"), (version, "version")):
        if "/" in part or "\\" in part or ".." in part:
            raise InvalidOperationKey(f"{label} is not a safe path component: {part!r}")
    return root / f"{name}@{version}.json"


def _load_one(path: Path, fields: tuple[str, ...]) -> dict[str, Any]:
    # One stored file read by get, put or promote: any read or parse failure, a non-object,
    # or a missing field the caller reads becomes BadStoreFiles naming the full path, so a
    # damaged file is refused before anything is written.
    try:
        operation = json.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        reason = BadFileReason.NOT_UTF8
    # JSONDecodeError is a ValueError; an over-long integer raises plain ValueError and too-deep nesting RecursionError.
    except (ValueError, RecursionError):
        reason = BadFileReason.NOT_JSON
    except OSError:
        reason = BadFileReason.UNREADABLE
    else:
        if not isinstance(operation, dict):
            reason = BadFileReason.NOT_OBJECT
        elif not all(field in operation for field in fields):
            reason = BadFileReason.BAD_FIELD
        else:
            return operation
    raise BadStoreFiles([BadStoreFile(str(path), reason)])


def _replace_atomically(path: Path, data: bytes, mode: int | None = None) -> None:
    # Write the whole document to a hidden temporary file beside the target, then
    # swap it in with os.replace: a failed write leaves the earlier file (or no file)
    # and no temporary file. The ".tmp" suffix keeps find's "*.json" glob off it.
    # mode, when given, is set on the temporary file before any byte is written,
    # whatever the umask or the existing file's mode.
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with tmp.open("wb") as handle:
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            handle.write(data)
        if mode is None and path.exists():
            os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def put(root: Path, operation: dict[str, Any]) -> Path:
    """Write one operation document to the store, named by ``name@version``.

    Raises ``DuplicateOperationHash`` instead of writing when the path
    already holds a different ``code_sha256``: a later write with the
    same ``code_sha256`` (an idempotent retry) is allowed through.
    The write is all-or-nothing: see ``_replace_atomically``.
    Raises ``BadStoreFiles`` naming the path, before writing anything, when the
    existing file cannot be read or checked.
    """
    root.mkdir(parents=True, exist_ok=True)
    path = _path_for(root, operation["name"], operation["version"])
    if path.exists():
        existing = _load_one(path, ("code_sha256",))
        if existing["code_sha256"] != operation["code_sha256"]:
            raise DuplicateOperationHash(
                f"{operation['name']}@{operation['version']} is already stored with a "
                f"different code_sha256"
            )
    _replace_atomically(
        path, json.dumps(operation, indent=2, sort_keys=True).encode("utf-8")
    )
    return path


def read_stored_bytes(root: Path, name: str, version: str) -> bytes:
    """Return the exact bytes of the stored file for ``name@version``."""
    return _path_for(root, name, version).read_bytes()


def restore_stored_bytes(root: Path, name: str, version: str, data: bytes) -> None:
    """Put ``data`` back as the stored file for ``name@version``, byte for byte.

    All-or-nothing like ``put``; see ``_replace_atomically``. Checks nothing: the caller
    passes bytes it read with ``read_stored_bytes``.
    """
    _replace_atomically(_path_for(root, name, version), data)


def get(
    root: Path,
    name: str,
    version: str,
    session_id: str,
    *,
    require: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Load one operation, honouring visibility.

    Raises ``OperationNotFound`` when the file does not exist, or when it
    exists but its visibility is neither ``promoted`` nor this session's.
    ``require`` names further fields the caller reads. Raises ``BadStoreFiles``
    naming the path when the file cannot be read, is not a JSON object, or lacks
    ``visibility`` or a required field.
    """
    path = _path_for(root, name, version)
    if not path.exists():
        raise OperationNotFound(f"{name}@{version}")
    operation = _load_one(path, ("visibility", *require))
    if not _visible_to(operation, session_id):
        raise OperationNotFound(f"{name}@{version} not visible to session {session_id}")
    return operation


def _load_listed(path: Path, session_id: str) -> dict[str, Any] | BadStoreFile | None:
    # One file on its own: None when its valid visibility names another session (skipped,
    # as before), a BadStoreFile when it cannot be read or checked. Only these read and
    # validation errors are caught; any other exception is a real defect and propagates.
    try:
        operation = json.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        return BadStoreFile(path.name, BadFileReason.NOT_UTF8)
    except (ValueError, RecursionError):
        return BadStoreFile(path.name, BadFileReason.NOT_JSON)
    except OSError:
        return BadStoreFile(path.name, BadFileReason.UNREADABLE)
    if not isinstance(operation, dict):
        return BadStoreFile(path.name, BadFileReason.NOT_OBJECT)
    if not contract.visibility_is_valid(operation.get("visibility")):
        return BadStoreFile(path.name, BadFileReason.BAD_FIELD)
    if not _visible_to(operation, session_id):
        return None
    if not all(isinstance(operation.get(k), str) for k in _LISTED_FIELDS):
        return BadStoreFile(path.name, BadFileReason.BAD_FIELD)
    return operation


def scan(
    root: Path,
    session_id: str,
    *,
    name: str | None = None,
    word: str | None = None,
    keep: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[list[dict[str, str]], list[BadStoreFile]]:
    """List the same entries in the same shape and order as ``find``, but load each
    store file on its own.

    Returns (entries, problems): one ``BadStoreFile`` per file that could not be read
    or checked, sorted by file name. A file that shows it belongs to another session
    appears in neither list.

    ``keep``, when given, is called once per visible entry that passed the name/word
    filter; False leaves it out of entries (not a problem).
    """
    if name is not None and word is not None:
        raise InvalidSearchFilter("give name or word, not both")
    for value, label in ((name, "name"), (word, "word")):
        if value is not None and not value.strip():
            raise InvalidSearchFilter(f"{label} filter is empty")
    entries = []
    problems = []
    for path in root.glob("*.json"):
        loaded = _load_listed(path, session_id)
        if loaded is None:
            continue
        if isinstance(loaded, BadStoreFile):
            problems.append(loaded)
            continue
        operation = loaded
        if name is not None and operation["name"] != name:
            continue
        if word is not None:
            needle = word.casefold()
            in_name = needle in operation["name"].casefold()
            in_summary = needle in operation["summary"].casefold()
            if not (in_name or in_summary):
                continue
        if keep is not None and not keep(operation):
            continue
        entries.append({k: operation[k] for k in ("name", "version", "summary")})
    return (
        sorted(entries, key=lambda e: (e["name"], e["version"])),
        sorted(problems, key=lambda p: p.file),
    )


def find(
    root: Path, session_id: str, *, name: str | None = None, word: str | None = None
) -> list[dict[str, str]]:
    """List the operations visible to ``session_id``, optionally narrowed by one filter.

    ``name`` keeps only operations whose name equals it exactly. ``word`` keeps
    operations whose name or summary contains it as a case-insensitive
    substring (``str.casefold``). Giving both, or an empty or whitespace-only
    filter, raises ``InvalidSearchFilter``. Each entry holds name, version and
    summary, sorted by (name, version). No match, or no store directory, gives [].
    Raises ``BadStoreFiles`` naming every store file it could not load or check;
    ``scan`` returns them instead.
    """
    entries, problems = scan(root, session_id, name=name, word=word)
    if problems:
        raise BadStoreFiles(problems)
    return entries
