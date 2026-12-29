"""Append-only JSON Lines event log: the execution record.

Every event is validated against ``schemas/event.schema.json`` before it is
written. The log is never rewritten: ``append`` only ever adds one line, and
``read`` only ever reads lines back in file order. Counts over the record
come only from these typed events, never from parsing any text field.
"""

from __future__ import annotations

import fcntl
import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema

_SCHEMA_PATH = Path(__file__).parent / "schemas" / "event.schema.json"
_EVENT_SCHEMA = json.loads(_SCHEMA_PATH.read_text())
_VALIDATOR = jsonschema.Draft202012Validator(_EVENT_SCHEMA)
# Owner read and write only: a record holds a run's inputs and outputs in clear.
_RECORD_MODE = 0o600


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte of ``data`` to ``fd``, finishing short writes; raise on no progress."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(f"record append wrote 0 of {len(view)} remaining bytes")
        view = view[written:]


class EventValidationError(ValueError):
    """Raised when an event does not match ``schemas/event.schema.json``."""


def make_event(
    *,
    kind: str,
    session_id: str,
    task_id: str,
    caller: str,
    provenance_ref: str,
    intent_key: dict[str, Any] | None = None,
    repeat_of: str | None = None,
    operation: dict[str, str] | None = None,
    attempt_no: int | None = None,
    attempt_kind: str | None = None,
    tool: str | None = None,
    outcome: str | None = None,
    error_type: str | None = None,
    latency_ms: float | None = None,
    detail: dict[str, Any] | None = None,
    executor: str | None = None,
    code_origin: str | None = None,
) -> dict[str, Any]:
    """Build one well-formed event dict. Does not write or validate it.

    ``intent_key`` ({family, parameters}) and ``repeat_of`` are set on
    ``demand`` events; ``attempt_no``, ``attempt_kind`` and ``executor`` on
    ``attempt`` events; ``code_origin`` on ``attempt`` events and on the
    ``tool_call`` events of a model-written run; ``tool`` on ``tool_call`` events.
    EXPERIMENT.md section 6 is the field list this mirrors.
    """
    return {
        "event_id": str(uuid.uuid4()),
        "ts": datetime.now(UTC).isoformat(),
        "kind": kind,
        "session_id": session_id,
        "task_id": task_id,
        "caller": caller,
        "intent_key": intent_key,
        "repeat_of": repeat_of,
        "operation": operation,
        "provenance_ref": provenance_ref,
        "attempt_no": attempt_no,
        "attempt_kind": attempt_kind,
        "tool": tool,
        "outcome": outcome,
        "error_type": error_type,
        "latency_ms": latency_ms,
        "executor": executor,
        "code_origin": code_origin,
        "detail": detail if detail is not None else {},
    }


def validate_event(event: dict[str, Any]) -> None:
    """Raise ``EventValidationError`` when ``event`` does not match the event schema."""
    errors = sorted(_VALIDATOR.iter_errors(event), key=str)
    if errors:
        raise EventValidationError("; ".join(str(error.message) for error in errors))


def append(path: Path, event: dict[str, Any]) -> None:
    """Validate ``event`` and append it as one line to the log at ``path``.

    Raises ``EventValidationError`` instead of writing anything when the
    event does not match the event schema, so a malformed event never
    reaches the record. The log file is created with mode 0600 and is set to
    0600 on every write, so a record that already exists with wider
    permissions is narrowed. Each event is encoded once and written as one
    whole line under an exclusive ``fcntl.flock`` held for the write, so
    concurrent appenders on a local filesystem never interleave lines. A log
    whose last byte is not a newline (a torn write) gets a newline before the
    new line, in the same write; the torn bytes are kept as they are.
    """
    validate_event(event)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(event, sort_keys=True) + "\n").encode("utf-8")
    # Created owner-only, never wider and narrowed later; fchmod narrows a record that
    # already exists wider, since os.open's mode applies only when it creates the file.
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, _RECORD_MODE)
    try:
        os.fchmod(fd, _RECORD_MODE)
        # One exclusive lock per line: O_APPEND keeps the offset, the lock keeps a large
        # line from interleaving with another process's line.
        fcntl.flock(fd, fcntl.LOCK_EX)
        # A torn last line has no newline: give it one, in the same write, so the new event sits on its own line.
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            line = b"\n" + line
        _write_all(fd, line)
    finally:
        os.close(fd)


def read(path: Path) -> list[dict[str, Any]]:
    """Read every event from the log at ``path``, in file order."""
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


# The parser's refusals of one line, probed at HEAD: a torn or cut-off line raises
# json.JSONDecodeError (a ValueError), an integer past the digit limit raises ValueError,
# nesting past the recursion limit raises RecursionError.
_DAMAGED_LINE_ERRORS = (ValueError, RecursionError)


def read_skipping_damaged(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Read every parseable event from the log at ``path``, in file order, and count the
    non-blank lines the parser refused. Only the promotion-event check
    (``promotion_events``) and ``ad-mcp show-kept-program``'s run count
    (``kept_program_view.count_runs``) read this way; ``read`` stays strict."""
    if not path.exists():
        return [], 0
    events: list[dict[str, Any]] = []
    damaged = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except _DAMAGED_LINE_ERRORS:
                damaged += 1
    return events, damaged
