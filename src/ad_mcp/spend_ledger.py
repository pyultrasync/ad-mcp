"""The fixed-place cross-run ledger of model-written calls forwarded to a configured upstream.

One JSON line per event, appended under an exclusive ``fcntl.flock`` with mode 0600, a torn
tail fixed by a leading newline. Its location is fixed (``ledger_path``): it is never derived
from a run's ``--record``, and no setting or per-run argument moves it. It sits outside
``$HOME/ad-mcp-records``, so ``erase-records --past-retention`` never walks it, and its lines
are not event-schema records, so ``erase_records.check`` refuses it as
``not_an_execution_record``. Nothing is ever deleted or rewritten: an operator reset is one
more appended line, written only by ``ad-mcp reset-code-call-count``. There is no time window;
``ts`` is written for the reader and never read here.
"""

from __future__ import annotations

import dataclasses
import fcntl
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

# The cross-run bound on model-written calls to one upstream when its config names none.
DEFAULT_BOUND = 500
REFUSAL_REASON = "code_call_bound_reached"


@dataclass(frozen=True)
class CountedCall:
    """One model-written call admitted to ``upstream``, written before it is sent."""

    KIND: ClassVar[str] = "call"
    upstream: str


@dataclass(frozen=True)
class BoundRefusal:
    """One call refused because ``upstream`` already holds ``count`` calls, at ``bound``."""

    KIND: ClassVar[str] = "refusal"
    upstream: str
    bound: int
    count: int


@dataclass(frozen=True)
class OperatorReset:
    """The operator's reset of one upstream's count; ``upstream`` None resets every upstream."""

    KIND: ClassVar[str] = "reset"
    upstream: str | None


def ledger_path() -> Path:
    """The one ledger location, with the home folder read at call time."""
    return Path.home() / "ad-mcp-spend" / "ledger.jsonl"


def append(event: CountedCall | BoundRefusal | OperatorReset, held_fd: int | None = None) -> None:
    """Append one event line. With ``held_fd`` the caller already holds the exclusive lock on
    it; otherwise the ledger is opened (created 0600) and locked here."""
    line = (
        json.dumps(
            {"kind": event.KIND, "ts": datetime.now(UTC).isoformat(), **dataclasses.asdict(event)},
            sort_keys=True,
        )
        + "\n"
    ).encode()
    fd = held_fd
    if fd is None:
        path = ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if held_fd is None:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        size = os.fstat(fd).st_size
        if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
            line = b"\n" + line  # a torn tail: this event starts on its own line
        view = memoryview(line)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("spend ledger write made no progress")
            view = view[written:]
    finally:
        if held_fd is None:
            os.close(fd)


def count(upstream: str, held_fd: int | None = None) -> int:
    """The calls counted against ``upstream`` since its last reset. A line that does not parse,
    is not an object or names an unknown kind counts as one call (fail toward refusal)."""
    fd = held_fd
    if fd is None:
        try:
            fd = os.open(ledger_path(), os.O_RDONLY)
        except FileNotFoundError:
            return 0
    try:
        if held_fd is None:
            fcntl.flock(fd, fcntl.LOCK_SH)
        chunks: list[bytes] = []
        offset = 0
        while True:
            chunk = os.pread(fd, 1 << 16, offset)
            if not chunk:
                break
            chunks.append(chunk)
            offset += len(chunk)
    finally:
        if held_fd is None:
            os.close(fd)
    n = 0
    for raw in b"".join(chunks).split(b"\n"):
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except (ValueError, RecursionError):
            n += 1
            continue
        damaged = not isinstance(entry, dict) or entry.get("kind") not in {
            "call",
            "refusal",
            "reset",
        }
        if damaged or (entry["kind"] == "call" and entry.get("upstream") == upstream):
            n += 1
        elif entry["kind"] == "reset" and (
            entry.get("upstream") is None or entry.get("upstream") == upstream
        ):
            n = 0
    return n


def admit(upstream: str, bound: int) -> CountedCall | BoundRefusal:
    """Count, compare and append under one exclusive lock, before the call is sent: a
    ``CountedCall`` when ``upstream`` holds fewer than ``bound`` calls, else a ``BoundRefusal``."""
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        n = count(upstream, held_fd=fd)
        entry: CountedCall | BoundRefusal = (
            BoundRefusal(upstream, bound, n) if n >= bound else CountedCall(upstream)
        )
        append(entry, held_fd=fd)
        return entry
    finally:
        os.close(fd)
