"""Validate an instance against a JSON Schema, bounding the check in time.

Given a ``CheckProcess`` owner, every check runs in that owner's one long-lived ``--loop`` child
(``sys.executable -I _validation_worker.py --loop``), whether or not its schema holds a
``pattern`` or ``patternProperties`` key. The child starts on the owner's first check and is
reused; after any timeout or unexpected answer it is killed and replaced. A check that has not
answered within ``ARGS_CHECK_TIME_LIMIT_S`` is TIMED_OUT, so neither a backtracking pattern nor
a slow non-regex path such as ``uniqueItems`` over many objects can hold the caller past that
limit. ``gateway.Gateway`` passes its own owner on every argument check, so every check on the
``serve-stdio`` and ``run-operation`` paths is bounded this way. A call with no owner, which no
command makes, checks a regex-holding schema in a fresh child killed after the same limit and
any other schema in the caller's process. The limit is a fixed constant, read from no setting.
The child's stderr is discarded, and no verdict carries argument values, pattern text or
validator text. A mismatch carries an ``args_detail.ArgsDetail`` derived by the same
``args_detail.derive`` on every path, and a child's detail is re-checked by
``args_detail.from_wire``. Any malformed child output is UNRESOLVABLE.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import threading
import time
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import _validation_worker, args_detail

ARGS_CHECK_TIME_LIMIT_S = 3.0

_WORKER = Path(_validation_worker.__file__)
_CHILD_ENV = {"PATH": "/usr/bin:/bin"}
_REGEX_KEYWORDS = ("pattern", "patternProperties")


class Verdict(str, Enum):
    VALID = "valid"
    MISMATCH = "mismatch"
    UNRESOLVABLE = "unresolvable"
    TIMED_OUT = "timed_out"


_FINISHED = {
    "valid": Verdict.VALID,
    "mismatch": Verdict.MISMATCH,
    "unresolvable": Verdict.UNRESOLVABLE,
}


def uses_regex(schema: Any) -> bool:
    """Whether any dict in schema has a ``pattern`` or ``patternProperties`` key."""
    stack: list[Any] = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if any(key in node for key in _REGEX_KEYWORDS):
                return True
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return False


def validate(schema: dict, instance: Any, checks: CheckProcess | None = None) -> Verdict:
    """The verdict; a check in a child that overruns the limit is killed and TIMED_OUT."""
    return validate_detailed(schema, instance, checks)[0]


def _verdict_from_output(out: str, schema: dict) -> tuple[Verdict, args_detail.ArgsDetail | None]:
    """The verdict a finished child's output names; any malformed output is UNRESOLVABLE."""
    if out in ("valid", "unresolvable"):
        return _FINISHED[out], None
    head, sep, body = out.partition("\n")
    detail = args_detail.from_wire(body, schema) if head == "mismatch" and sep == "\n" else None
    if detail is None:
        return Verdict.UNRESOLVABLE, None
    return Verdict.MISMATCH, detail


def validate_detailed(
    schema: dict, instance: Any, checks: CheckProcess | None = None
) -> tuple[Verdict, args_detail.ArgsDetail | None]:
    """The verdict and, for a mismatch, its detail; every other verdict carries None.

    checks, when given, runs every check, whatever the schema holds, in its long-lived child.
    """
    if checks is not None:
        return checks.check(schema, instance)
    if not uses_regex(schema):
        word, errors = _validation_worker.bounded_errors(schema, instance, args_detail.MAX_ERRORS)
        if word == "mismatch":
            return Verdict.MISMATCH, args_detail.derive(errors, schema)
        return _FINISHED[word], None
    try:
        payload = json.dumps({"schema": schema, "instance": instance}).encode("utf-8")
    except (TypeError, ValueError):
        return Verdict.MISMATCH, None
    try:
        done = subprocess.run(
            [sys.executable, "-I", str(_WORKER)],
            input=payload,
            capture_output=True,
            timeout=ARGS_CHECK_TIME_LIMIT_S,
            env=_CHILD_ENV,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Verdict.TIMED_OUT, None
    if done.returncode != 0:
        return Verdict.UNRESOLVABLE, None
    return _verdict_from_output(done.stdout.decode("ascii", "replace"), schema)


_MAX_FRAME_BYTES = 4096


class CheckProcess:
    """One long-lived ``--loop`` check child, started on the first check and reused.

    Checks are serialized by a lock. Each answer must be one cleanly framed line carrying the
    request's own id; anything else (a timeout, EOF, a write error, an oversize or malformed
    frame, a malformed detail, or an exception) kills and reaps the child before returning, and
    the next check starts a fresh one. Request ids increase strictly and never reset.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._next_id = 0

    @property
    def pid(self) -> int | None:
        """The live child's pid, or None when none is running."""
        proc = self._proc
        return None if proc is None else proc.pid

    def check(self, schema: dict, instance: Any) -> tuple[Verdict, args_detail.ArgsDetail | None]:
        """The verdict and, for a mismatch, its detail, from the long-lived child."""
        with self._lock:
            self._next_id += 1
            n = self._next_id
            try:
                line = (
                    json.dumps({"id": n, "schema": schema, "instance": instance}).encode("ascii")
                    + b"\n"
                )
            except (TypeError, ValueError):
                return Verdict.MISMATCH, None
            try:
                return self._exchange(n, line, schema)
            except BaseException:
                self._discard()
                raise

    def _exchange(
        self, n: int, line: bytes, schema: dict
    ) -> tuple[Verdict, args_detail.ArgsDetail | None]:
        if self._proc is None:
            proc = subprocess.Popen(
                [sys.executable, "-I", str(_WORKER), "--loop"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=_CHILD_ENV,
            )
            self._proc = proc
            os.set_blocking(proc.stdin.fileno(), False)
        proc = self._proc
        deadline = time.monotonic() + ARGS_CHECK_TIME_LIMIT_S
        stdin_fd = proc.stdin.fileno()
        stdout_fd = proc.stdout.fileno()
        view = memoryview(line)
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [stdin_fd], [], remaining)[1]:
                self._discard()
                return Verdict.TIMED_OUT, None
            try:
                written = os.write(stdin_fd, view)
            except BlockingIOError:
                continue
            except OSError:
                self._discard()
                return Verdict.UNRESOLVABLE, None
            view = view[written:]
        buffer = b""
        while b"\n" not in buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([stdout_fd], [], [], remaining)[0]:
                self._discard()
                return Verdict.TIMED_OUT, None
            chunk = os.read(stdout_fd, 65536)
            if chunk == b"":
                self._discard()
                return Verdict.UNRESOLVABLE, None
            buffer += chunk
            if len(buffer) > _MAX_FRAME_BYTES:
                self._discard()
                return Verdict.UNRESOLVABLE, None
        if buffer.index(b"\n") != len(buffer) - 1:
            self._discard()
            return Verdict.UNRESOLVABLE, None
        try:
            frame = json.loads(buffer.decode("ascii"))
        except ValueError:  # UnicodeDecodeError is a ValueError
            self._discard()
            return Verdict.UNRESOLVABLE, None
        if (
            type(frame) is not dict
            or set(frame) != {"id", "out"}
            or type(frame["id"]) is not int
            or frame["id"] != n
            or type(frame["out"]) is not str
        ):
            self._discard()
            return Verdict.UNRESOLVABLE, None
        out = frame["out"]
        result = _verdict_from_output(out, schema)
        if result[0] is Verdict.UNRESOLVABLE and out != "unresolvable":
            self._discard()
        return result

    def _discard(self) -> None:
        proc = self._proc
        if proc is None:
            return
        self._proc = None
        proc.kill()
        proc.wait()
        for stream in (proc.stdin, proc.stdout):
            try:
                stream.close()
            except OSError:
                pass

    def close(self) -> None:
        """Kill and reap the child, if one is running; idempotent."""
        with self._lock:
            self._discard()
