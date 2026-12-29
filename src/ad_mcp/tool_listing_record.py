"""Keep a default-off, owner-readable JSON record of the tools the external server lists.

Off while ``AD_MCP_TOOL_LISTING_RECORD_PATH`` is unset or blank. Observation only: it never
changes what is admitted, refused or pinned. It holds no call input or output: per listed
tool, only its name, server, input and output schema, the sha256 of its description, first
and last seen, and one change entry per change. Each observation rewrites the whole document
with ``store._replace_atomically`` as an owner-only (0600) file, narrowing a wider one. A
failure costs exactly one stderr line naming a typed reason and, at most, the exception's
class name.
"""

from __future__ import annotations

import errno
import hashlib
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ad_mcp import settings, store

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FORMAT_VERSION = 1
_FILE_MODE = 0o600
_TRACKED_FIELDS = ("input_schema", "output_schema", "description_sha256")
_ENTRY_FIELDS = frozenset(
    {"name", "server", *_TRACKED_FIELDS, "first_seen", "last_seen", "changes"}
)


class RecordFailure(str, Enum):
    INSIDE_REPOSITORY = "inside_repository"
    UNREADABLE = "unreadable"
    MALFORMED = "malformed"
    WRITE_FAILED = "write_failed"
    SYMLINK_LOOP = "symlink_loop"


def _now() -> str:
    # The one clock seam the tests replace.
    return datetime.now(UTC).isoformat()


def _server_identity(url: str) -> str:
    # The endpoint without userinfo, query or fragment, any of which could carry a secret.
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _snapshot(tool: Any) -> dict[str, Any]:
    return {
        "input_schema": tool.input_schema,
        "output_schema": tool.output_schema,
        "description_sha256": None
        if tool.description is None
        else hashlib.sha256(tool.description.encode("utf-8")).hexdigest(),
    }


def _well_formed(document: Any) -> bool:
    if type(document) is not dict or document.get("format_version") != _FORMAT_VERSION:
        return False
    servers = document.get("servers")
    if type(servers) is not dict:
        return False
    for tools in servers.values():
        if type(tools) is not dict:
            return False
        for entry in tools.values():
            if type(entry) is not dict or set(entry) != _ENTRY_FIELDS:
                return False
            if type(entry["changes"]) is not list:
                return False
    return True


def _merge(document: dict[str, Any], server: str, listed: Any, now: str) -> None:
    # Tools recorded earlier but absent from this listing are left untouched.
    tools = document["servers"].setdefault(server, {})
    for tool in listed:
        snap = _snapshot(tool)
        entry = tools.get(tool.name)
        if entry is None:
            tools[tool.name] = {
                "name": tool.name,
                "server": server,
                **snap,
                "first_seen": now,
                "last_seen": now,
                "changes": [],
            }
            continue
        changed = [f for f in _TRACKED_FIELDS if _canonical(entry[f]) != _canonical(snap[f])]
        if changed:
            entry["changes"].append(
                {"seen": now, "fields": changed, "before": {f: entry[f] for f in changed}}
            )
            for f in changed:
                entry[f] = snap[f]
        entry["last_seen"] = now


def _fail(reason: RecordFailure, exc: BaseException | None = None) -> None:
    # Never the path or the exception text: a typed reason and the class name only.
    print(
        f"ad-mcp: tool_listing_record_failed: {reason.value}"
        + ("" if exc is None else f": {type(exc).__name__}"),
        file=sys.stderr,
    )


def _os_failure(exc: OSError, otherwise: RecordFailure) -> None:
    # A symlink loop is its own reason, the same line whichever step met it.
    if exc.errno == errno.ELOOP:
        _fail(RecordFailure.SYMLINK_LOOP)
    else:
        _fail(otherwise, exc)


_PAUSED: ContextVar[bool] = ContextVar("tool_listing_record_paused", default=False)


@contextmanager
def paused() -> Iterator[None]:
    """Inside this block ``observe`` does nothing, for a command that only reads."""
    token = _PAUSED.set(True)
    try:
        yield
    finally:
        _PAUSED.reset(token)


def observe(
    url: str, listed: Any, env: dict[str, str] | None = None, repo_root: Path = _REPO_ROOT
) -> None:
    """Merge one listing from ``url`` into the record, when the setting names one."""
    if _PAUSED.get():
        return
    location = settings.load_settings(env).tool_listing_record_path
    if location == "":
        return
    path = Path(location)
    try:
        resolved = path.resolve()
    except RuntimeError:
        # Python 3.11 and 3.12 report a symlink loop met during resolution this way.
        _fail(RecordFailure.SYMLINK_LOOP)
        return
    except OSError as exc:
        _os_failure(exc, RecordFailure.UNREADABLE)
        return
    if resolved.is_relative_to(repo_root.resolve()):
        _fail(RecordFailure.INSIDE_REPOSITORY)
        return
    try:
        text: str | None = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        text = None
    except UnicodeDecodeError as exc:
        _fail(RecordFailure.UNREADABLE, exc)
        return
    except OSError as exc:
        _os_failure(exc, RecordFailure.UNREADABLE)
        return
    if text is None:
        document: Any = {"format_version": _FORMAT_VERSION, "servers": {}}
    else:
        try:
            document = json.loads(text)
        except (ValueError, RecursionError):
            _fail(RecordFailure.MALFORMED)
            return
        if not _well_formed(document):
            # The existing file is left byte-for-byte.
            _fail(RecordFailure.MALFORMED)
            return
    _merge(document, _server_identity(url), listed, _now())
    try:
        store._replace_atomically(
            path,
            (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            mode=_FILE_MODE,
        )
    except OSError as exc:
        _os_failure(exc, RecordFailure.WRITE_FAILED)
