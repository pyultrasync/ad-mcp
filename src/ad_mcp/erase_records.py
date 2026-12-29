"""Erase named execution record files as whole files. Every path is checked before any is
erased, and a record is never opened for writing: the only change made is ``os.unlink``."""

import json
import os
import stat
from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path

from ad_mcp import cs_task_replay, record


class EraseRefusal(str, Enum):
    WITHIN_RETENTION = "record_within_retention"
    TIME_UNREADABLE = "record_time_unreadable"
    OUTSIDE_FOLDER = "record_outside_records_folder"
    MISSING = "record_missing"
    SYMLINK = "record_is_symlink"
    NOT_A_REGULAR_FILE = "record_not_a_regular_file"
    INSIDE_REPOSITORY = "record_inside_repository"
    UNREADABLE = "record_unreadable"
    NOT_A_RECORD = "not_an_execution_record"
    NAMED_TWICE = "record_named_twice"
    NOT_A_CAPTURE = "not_a_capture_file"


def _file_refusal(path: Path) -> EraseRefusal | None:
    """The reason ``path`` is not an erasable regular file outside the repository, or None."""
    try:
        st_mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return EraseRefusal.MISSING
    except OSError:
        return EraseRefusal.UNREADABLE
    if stat.S_ISLNK(st_mode):
        return EraseRefusal.SYMLINK
    if not stat.S_ISREG(st_mode):
        return EraseRefusal.NOT_A_REGULAR_FILE
    try:
        inside = cs_task_replay.inside_repository(path)
    except (OSError, RuntimeError):
        return EraseRefusal.UNREADABLE
    if inside:
        return EraseRefusal.INSIDE_REPOSITORY
    return None


def check(path: Path) -> EraseRefusal | None:
    """The reason ``path`` may not be erased, or None when it is an erasable record."""
    reason = _file_refusal(path)
    if reason is not None:
        return reason
    try:
        events = record.read(path)
    except OSError:
        return EraseRefusal.UNREADABLE
    except (ValueError, RecursionError):  # torn line, invalid JSON, undecodable bytes
        return EraseRefusal.NOT_A_RECORD
    if not events:
        return EraseRefusal.NOT_A_RECORD
    for event in events:
        try:
            record.validate_event(event)
        except record.EventValidationError:
            return EraseRefusal.NOT_A_RECORD
    return None


_CAPTURE_RESULT_KEYS = frozenset({"content", "structuredContent", "isError"})


def _is_capture_entry(entry: object) -> bool:
    """True when ``entry`` is one line exactly as upstream_capture.append writes it."""
    if not isinstance(entry, dict) or not isinstance(entry.get("tool"), str):
        return False
    keys = set(entry)
    if keys == {"tool", "arguments", "outcome", "error"}:
        return entry["outcome"] == "error" and isinstance(entry["error"], str)
    if keys == {"tool", "arguments", "outcome", "result"}:
        result = entry["result"]
        if not isinstance(result, dict) or set(result) != _CAPTURE_RESULT_KEYS:
            return False
        return entry["outcome"] == ("error" if result["isError"] else "ok")
    return False


def check_capture(path: Path) -> EraseRefusal | None:
    """The reason ``path`` may not be erased as an upstream capture file, or None when every
    line is one capture line."""
    reason = _file_refusal(path)
    if reason is not None:
        return reason
    try:
        data = path.read_bytes()
    except OSError:
        return EraseRefusal.UNREADABLE
    if not data.endswith(b"\n"):  # empty file or torn last line
        return EraseRefusal.NOT_A_CAPTURE
    for line in data.split(b"\n")[:-1]:
        try:
            entry = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            return EraseRefusal.NOT_A_CAPTURE
        if not _is_capture_entry(entry):
            return EraseRefusal.NOT_A_CAPTURE
    return None


def refusals(paths: Sequence[Path]) -> list[tuple[Path, EraseRefusal]]:
    """Every (path, reason) refusal among ``paths``, in the given order."""
    refused: list[tuple[Path, EraseRefusal]] = []
    seen: set[Path] = set()
    for path in paths:
        reason = check(path)
        if reason is not None:
            refused.append((path, reason))
            continue
        resolved = path.resolve()
        if resolved in seen:
            refused.append((path, EraseRefusal.NAMED_TWICE))
        else:
            seen.add(resolved)
    return refused


class EraseFailed(Exception):
    def __init__(self, path: Path, erased: list[Path]) -> None:
        super().__init__(f"could not erase {path}")
        self.path = path
        self.erased = erased


def erase(paths: Sequence[Path]) -> list[Path]:
    """Unlink each path in order; the paths erased so far travel on ``EraseFailed``."""
    erased: list[Path] = []
    for path in paths:
        try:
            os.unlink(path)
        except OSError as exc:
            raise EraseFailed(path, erased) from exc
        erased.append(path)
    return erased


# The one records folder docs/SETUP.md names: $HOME/ad-mcp-records.
RECORDS_FOLDER_NAME = "ad-mcp-records"


def records_folder() -> Path:
    """The records folder, with the home folder read at call time."""
    return Path.home() / RECORDS_FOLDER_NAME


def _newest_time(events: list[dict]) -> datetime | None:
    """The newest ``ts`` among ``events``, or None when there is none, or when any ``ts`` is
    not a string, does not parse or carries no UTC offset."""
    times: list[datetime] = []
    for event in events:
        ts = event.get("ts")
        if not isinstance(ts, str):
            return None
        try:
            parsed = datetime.fromisoformat(ts)
        except ValueError:
            return None
        if parsed.utcoffset() is None:
            return None
        times.append(parsed)
    return max(times, default=None)


def select_past_retention(
    folder: Path, days: int, now: datetime
) -> tuple[list[Path], list[tuple[Path, EraseRefusal]]]:
    """The record files under ``folder`` whose newest event is older than ``days`` days before
    ``now``, and every other file with the reason it is kept. Reads only; directory symlinks
    are not followed."""
    root = folder.resolve()
    try:
        cutoff = now - timedelta(days=days)
    except OverflowError:
        cutoff = None
    selected: list[Path] = []
    kept: list[tuple[Path, EraseRefusal]] = []
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            reason = check(path)
            if reason is not None:
                kept.append((path, reason))
                continue
            if not path.resolve().is_relative_to(root):
                kept.append((path, EraseRefusal.OUTSIDE_FOLDER))
                continue
            try:
                events = record.read(path)
            except OSError:
                kept.append((path, EraseRefusal.UNREADABLE))
                continue
            except (ValueError, RecursionError):
                kept.append((path, EraseRefusal.NOT_A_RECORD))
                continue
            newest = _newest_time(events)
            if newest is None:
                kept.append((path, EraseRefusal.TIME_UNREADABLE))
            elif cutoff is None or newest >= cutoff:
                kept.append((path, EraseRefusal.WITHIN_RETENTION))
            else:
                selected.append(path)
    return selected, kept
