"""Opt-in capture of every upstream tool call to a local file.

Capture is off while ``AD_MCP_CAPTURE_FILE`` is unset or blank. When it is set, one JSON
line per upstream tool call is appended to that file: the tool name, its arguments, the
outcome, and the result or the failure kind (error). The file holds real data, unredacted.

The location must resolve outside the repository (after symlinks, ``..`` and relative
paths), or the session open fails with ``CaptureRefused``. A write or serialisation
failure costs one stderr line and never changes the call.
"""

from __future__ import annotations

import errno
import json
import os
import sys
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import settings

SETTING = "AD_MCP_CAPTURE_FILE"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_FILE_MODE = 0o600


class CaptureRefusal(str, Enum):
    """Why a capture location was refused."""

    INSIDE_REPOSITORY = "inside_repository"
    SYMLINK_LOOP = "symlink_loop"
    UNRESOLVABLE = "unresolvable"


class CaptureFailure(str, Enum):
    """Why one capture line was not written."""

    UNSERIALISABLE = "unserialisable"
    WRITE_FAILED = "write_failed"


class CaptureRefused(Exception):
    """The capture location was refused; the message names only the setting and reason."""

    def __init__(self, reason: CaptureRefusal) -> None:
        super().__init__(f"{SETTING}: {reason.value}")
        self.setting = SETTING
        self.reason = reason


def capture_path(env: dict[str, str] | None = None, repo_root: Path = _REPO_ROOT) -> Path | None:
    """Return the resolved capture file, or None while capture is off.

    Off touches no filesystem. A location inside ``repo_root`` raises ``CaptureRefused``.
    """
    value = settings.load_settings(env).capture_file
    if value == "":
        return None
    try:
        resolved = Path(value).resolve()
    except RuntimeError:
        raise CaptureRefused(CaptureRefusal.SYMLINK_LOOP) from None
    except OSError as exc:
        reason = (
            CaptureRefusal.SYMLINK_LOOP if exc.errno == errno.ELOOP else CaptureRefusal.UNRESOLVABLE
        )
        raise CaptureRefused(reason) from None
    if resolved.is_relative_to(repo_root.resolve()):
        raise CaptureRefused(CaptureRefusal.INSIDE_REPOSITORY)
    return resolved


def _open_append(path: Path) -> int:
    """Open the capture file for appending, owner-only, refusing a final symlink."""
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, _FILE_MODE)


def _fail(reason: CaptureFailure, exc: BaseException) -> None:
    """Print one stderr line naming the reason and exception class, never a path or value."""
    print(f"ad-mcp: upstream_capture_failed: {reason.value}: {type(exc).__name__}", file=sys.stderr)


def append(
    path: Path | None,
    tool: str,
    args: Any,
    *,
    result: Any = None,
    error: str | None = None,
) -> None:
    """Append one call's line to ``path``; a no-op when ``path`` is None.

    ``result`` is duck-typed (``content``, ``structured_content``, ``is_error``). Never
    raises for a serialisation or OS error.
    """
    if path is None:
        return
    entry: dict[str, Any] = {"tool": tool, "arguments": args}
    if error is not None:
        entry["outcome"] = "error"
        entry["error"] = error
    else:
        entry["outcome"] = "error" if result.is_error else "ok"
        entry["result"] = {
            "content": result.content,
            "structuredContent": result.structured_content,
            "isError": result.is_error,
        }
    try:
        line = json.dumps(
            entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=repr
        )
        data = (line + "\n").encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        _fail(CaptureFailure.UNSERIALISABLE, exc)
        return
    try:
        fd = _open_append(path)
        with os.fdopen(fd, "ab") as handle:
            os.fchmod(handle.fileno(), _FILE_MODE)
            handle.write(data)
    except OSError as exc:
        _fail(CaptureFailure.WRITE_FAILED, exc)
