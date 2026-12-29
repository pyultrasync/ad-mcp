"""Runs developer-written operation code in a separate, credential-free process.

The v0 executor runs only developer-written code, never model-written
code (docs/2026-10-22_architecture/ARCHITECTURE.md, "Deferred"). The child
process gets ``sys.executable -I -S`` (isolated mode, plus ``-S`` so the
``site`` module never runs): no user site directory, no ``PYTHONPATH``
customisation, and no site-packages directory added to ``sys.path``
either, so neither the project package nor anything else installed in the
venv is importable from code run here. The child also gets an environment
that holds nothing the parent process's own secrets could leak through,
its own process group (``start_new_session=True``) so one kill reaches
every descendant that stays in that group (including one the operation's
own code spawned, see ``test_executor_containment.py``), and a fresh
temporary working directory that is removed when the run ends. This
module forwards each tool request line from the child to the gateway (see
``_child.py``); the child never holds a tool object, a credential, or the
parent's environment.

By design, tools are reached only through the gateway. ``-I -S``, the
scrubbed environment and the gateway's own checks stop only code that
does not try to bypass them, never code written to defeat them; that is
why this milestone restricts the executor to developer-written code and
does not run model-written code through it.

Containment in this module: a wall-clock limit and ``cancel()`` both kill
the whole process group, and every path out of ``run()`` (ok, error,
timeout, cancelled) kills the process group in a ``finally``, not only the
failure paths.
``run()`` returns within ``timeout_s`` plus a small, bounded grace only
while no tool call is in flight: the deadline and ``cancel_event`` are
checked between child messages, and each tool call runs synchronously in
this process (``_reply_to_tool_call``), so a slow call to a synthetic tool
(in process, or over ``run-example --stdio-transport``) can run past the
deadline and ``run()`` returns only after that call does. An upstream call
(``external/`` or a discovered upstream, over stdio or HTTP) is bounded by
the capability's time left (``gateway._call_within_deadline``) and ends as
``transport_timeout`` once the deadline arrives. Outside a
tool call, ``run()`` returns on time even if a descendant has placed
itself outside the child's own process group (for example by starting its
own session) and kept the child's pipes open: closing a stream a
background reader thread is still blocked reading would block this
function for as long as that read never returns, so a reader still
blocked after a short grace period is abandoned instead and its stream is
left open (see ``_close_pipes``). That reader thread and its pipe
descriptor are not reclaimed: the run keeps them until the escaped
descendant exits (or otherwise closes its copy of the pipe).
The kill itself still only reaches the child's own
process group: a descendant outside it is not killed by this module and
can keep running past the limit, as ``test_executor_containment.py``'s
double-fork test shows; that gap is accepted, never claimed as closed. On
Linux the child also sets ``RLIMIT_AS`` and ``RLIMIT_CPU`` on itself
before running user code (``_child.py``). On macOS, ``RLIMIT_AS`` is
accepted by the kernel call but not enforced, so a macOS run has no
memory ceiling from this module.

Three further resilience properties:

- Any exception the tool call itself raises, not only a ``Refused``
  decision, is turned into a ``tool_error`` reply to the child rather than
  escaping unhandled here: ``run()`` never lets a tool's own exception
  crash the parent process.
- A child protocol line this process cannot parse as JSON, one that
  parses to something other than a JSON object (for example, because the
  child's own ``print()`` landed somewhere it should not have), one with
  no ``type`` or an unknown ``type``, or a ``final_result`` or
  ``final_error`` missing a required field (``_FINAL_MESSAGE_FIELDS``), is
  reported as outcome ``error`` with ``error_type`` ``protocol_violation``
  and the process group killed, rather than raising out of ``run()``.
- The child's stderr is drained on a background thread into a bounded
  buffer so a child that writes a lot there (a traceback, or the large
  amount of output in ``test_executor_containment.py``'s stderr test)
  never deadlocks this process on a full pipe.

NOT enforced anywhere in this module, stated plainly: network confinement,
filesystem confinement, the memory limit on macOS, killing a descendant
that has escaped the child's own process group, releasing the reader
threads and pipe descriptors such a descendant keeps open, and the
deadline while a synthetic tool call is in flight (an upstream call is
bounded by the capability's time left in the gateway). User code in
the child can still open a socket or read and write files its OS user can
reach; nothing here stops it. The confinement gaps are a
foundation-shortlist item, never claimed as closed.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ad_mcp.gateway import Refused

_CHILD_MODULE = Path(__file__).parent / "_child.py"
_POLL_SECONDS = 0.2
_KILL_WAIT_SECONDS = 5
_STDERR_KEEP_BYTES = 64 * 1024
_STDERR_CHUNK_CHARS = 4096
# The fields each final child message must carry; a final message missing one
# is a protocol violation, not a KeyError out of run().
_FINAL_MESSAGE_FIELDS = {"final_result": ("value",), "final_error": ("error_type", "message")}


@dataclass(frozen=True)
class ExecutionResult:
    outcome: str  # "ok" | "error" | "timeout" | "cancelled"
    value: Any = None
    error_type: str | None = None
    error_message: str | None = None
    pid: int | None = None
    workdir: str | None = None
    tool_refusal_reason: str | None = None
    """Set when some tool call during this run was refused, whatever the
    child ultimately returned: the runner reads this to force the
    attempt's outcome to ``refused`` rather than trusting an ``ok`` the
    operation's own code produced after swallowing the refusal."""
    error_line: int | None = None
    """The 1-based line of the program's own text where it failed, set only by the Monty
    executor and only when the sandbox names one."""
    error_shape: str | None = None
    """ad-mcp's own sentence naming the built-in kinds of the values in a failure the interpreter
    itself raised, set only by the Monty executor; for the retry prompt only."""


def run(
    code: str,
    entrypoint: str,
    args: dict[str, Any],
    tool_caller: Callable[[str, dict[str, Any]], dict[str, Any]],
    timeout_s: float,
    cancel_event: threading.Event | None = None,
) -> ExecutionResult:
    """Run ``code`` in a child process and serve its tool requests.

    ``tool_caller(name, args)`` runs in THIS process for every tool request
    the child makes. It is expected to raise ``gateway.Refused`` on
    refusal; that becomes a ``tool_refused`` reply to the child rather than
    propagating here. Any other exception from ``tool_caller`` becomes a
    ``tool_error`` reply instead of escaping this function. ``cancel_event``,
    when given, can be set from another thread to stop the run early,
    reported as outcome ``cancelled``.

    This never lets a broken pipe (the child died mid-exchange) escape as an
    unhandled exception: that case is reported as outcome ``error`` with
    the child's process group killed and reaped first, same as a timeout.
    The process group is killed on every path out of this function,
    including a plain ``ok``: an operation that started a background
    process of its own must not leave it running. The child's stdin is
    always closed; its stdout and stderr are closed too unless a
    descendant that escaped the process group still holds them open, in
    which case their reader threads and pipe descriptors stay held until
    that descendant exits (see ``_close_pipes``). ``timeout_s`` is checked
    only between tool calls: a slow ``tool_caller`` call can run past it.
    """
    workdir = Path(tempfile.mkdtemp(prefix="ad_mcp_exec_"))
    try:
        proc = _start_child(workdir)
        stderr_drain = _StderrDrain(proc)
        messages: queue.Queue[tuple[str, str | None]] = queue.Queue()
        reader_thread = _start_reader(proc, messages)
        refusal = _RefusalTracker()
        try:
            result = _drive_child(
                proc, messages, code, entrypoint, args, tool_caller, timeout_s, cancel_event, refusal
            )
            result = _with_stderr_context(result, stderr_drain)
        finally:
            _kill_process_group(proc)
            _close_pipes(proc, reader_thread, stderr_drain)
        return _with_paths(result, proc.pid, workdir, refusal.reason)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _with_paths(
    result: ExecutionResult, pid: int, workdir: Path, tool_refusal_reason: str | None
) -> ExecutionResult:
    return replace(result, pid=pid, workdir=str(workdir), tool_refusal_reason=tool_refusal_reason)


def _with_stderr_context(result: ExecutionResult, stderr_drain: _StderrDrain) -> ExecutionResult:
    """Attach the child's stderr tail to an error that otherwise carries no
    message of its own (the child died or spoke garbage, with no idea why)."""
    if result.outcome != "error" or result.error_message:
        return result
    tail = stderr_drain.tail()
    if not tail:
        return result
    return replace(result, error_message=f"{result.error_type}; child stderr tail: {tail!r}")


class _RefusalTracker:
    """Mutable holder for the first tool refusal reason seen during one run."""

    def __init__(self) -> None:
        self.reason: str | None = None

    def record(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason


class _StderrDrain:
    """Drains the child's stderr on a background thread into a bounded tail.

    Without this, a child that writes more to stderr than the pipe's OS
    buffer holds (for example because user ``print()`` is redirected there,
    see ``_child.py``) blocks on the write while this process is busy
    elsewhere, deadlocking the run.
    """

    def __init__(self, proc: subprocess.Popen) -> None:
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self.reader_thread = threading.Thread(target=self._drain, args=(proc,), daemon=True)
        self.reader_thread.start()

    def _drain(self, proc: subprocess.Popen) -> None:
        try:
            for chunk in iter(lambda: proc.stderr.read(_STDERR_CHUNK_CHARS), ""):
                with self._lock:
                    self._buffer.extend(chunk.encode("utf-8", errors="replace"))
                    overflow = len(self._buffer) - _STDERR_KEEP_BYTES
                    if overflow > 0:
                        del self._buffer[:overflow]
        except (ValueError, OSError):
            pass  # the pipe was closed from the other side while draining it

    def tail(self) -> str:
        with self._lock:
            return bytes(self._buffer).decode("utf-8", errors="replace")


def _start_child(workdir: Path) -> subprocess.Popen:
    env = {"PATH": "/usr/bin:/bin"}  # nothing the parent's own secrets could leak through
    return subprocess.Popen(
        [sys.executable, "-I", "-S", str(_CHILD_MODULE)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(workdir),
        env=env,
        start_new_session=True,
        text=True,
    )


def _kill_process_group(proc: subprocess.Popen) -> None:
    """Kill and reap the child's whole process group.

    Safe to call more than once on the same ``proc``: once the group is
    gone, ``os.killpg`` raises ``ProcessLookupError``, caught here, and
    ``proc.wait`` on an already-reaped process returns its cached
    ``returncode`` immediately rather than waiting again.

    Accepted residual: ``SIGKILL`` is not catchable and reaps almost
    immediately on POSIX, but a process stuck in an uninterruptible kernel
    wait could still make ``proc.wait`` exceed ``_KILL_WAIT_SECONDS`` and
    raise; that is not masked here, since silently giving up on a process
    we could not confirm dead would be worse than a loud failure.
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except ProcessLookupError:
        pass  # the group already exited between the check and the kill
    except PermissionError:
        # macOS answers this, not ProcessLookupError, when the group holds only an exited,
        # unreaped child. A child still alive makes the wait below raise TimeoutExpired.
        logging.getLogger(__name__).warning("killpg not permitted for child %s", proc.pid)
    proc.wait(timeout=_KILL_WAIT_SECONDS)


_CLOSE_GRACE_SECONDS = 0.3


def _close_pipes(
    proc: subprocess.Popen, reader_thread: threading.Thread, stderr_drain: _StderrDrain
) -> None:
    """Close the child's stdin, and stdout and stderr unless still being read.

    Never by calling ``close()`` on a stream a background reader thread is
    still blocked reading: an ``io`` object holds an internal lock for the
    whole duration of a blocking ``read()``, so closing that same object
    from this thread would itself block until the read returns -- and a
    descendant that escaped the child's own process group (for example by
    starting its own session) can keep that read blocked for as long as it
    keeps the pipe's write end open, well past this run's wall-clock limit.
    Each reader gets a brief grace period to notice the kill and finish on
    its own; one still blocked after that is abandoned (it is a daemon
    thread) and its stream is left open rather than risking the same hang
    here.
    """
    _close_stream(proc.stdin, None)
    _close_stream(proc.stdout, reader_thread)
    _close_stream(proc.stderr, stderr_drain.reader_thread)


def _close_stream(stream, reader_thread: threading.Thread | None) -> None:
    if stream is None:
        return
    if reader_thread is not None:
        reader_thread.join(timeout=_CLOSE_GRACE_SECONDS)
        if reader_thread.is_alive():
            return  # still blocked in a read the kill did not unblock; leave the fd open
    try:
        stream.close()
    except (OSError, ValueError):
        pass  # already closed, for example by a failed _send


def _send(proc: subprocess.Popen, message: dict[str, Any]) -> bool:
    """Write one JSON line to the child's stdin; False if its pipe is gone."""
    try:
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        return True
    except OSError:
        return False  # the child died between its last message and this write


def _start_reader(
    proc: subprocess.Popen, messages: queue.Queue[tuple[str, str | None]]
) -> threading.Thread:
    def _read() -> None:
        try:
            for line in proc.stdout:
                messages.put(("line", line))
        except (ValueError, OSError):
            pass  # _close_pipes closed this stream out from under the read
        messages.put(("eof", None))

    thread = threading.Thread(target=_read, daemon=True)
    thread.start()
    return thread


def _drive_child(
    proc: subprocess.Popen,
    messages: queue.Queue[tuple[str, str | None]],
    code: str,
    entrypoint: str,
    args: dict[str, Any],
    tool_caller: Callable[[str, dict[str, Any]], dict[str, Any]],
    timeout_s: float,
    cancel_event: threading.Event | None,
    refusal: _RefusalTracker,
) -> ExecutionResult:
    deadline = time.monotonic() + timeout_s
    cancel_event = cancel_event or threading.Event()
    if not _send(proc, {"code": code, "entrypoint": entrypoint, "args": args}):
        return _fail_pipe_closed(proc, "the child's stdin closed before the request was sent")
    return _pump_messages(proc, messages, deadline, cancel_event, tool_caller, refusal)


def _fail_pipe_closed(proc: subprocess.Popen, message: str) -> ExecutionResult:
    return ExecutionResult(outcome="error", error_type="pipe_closed", error_message=message)


def _pump_messages(proc, messages, deadline, cancel_event, tool_caller, refusal) -> ExecutionResult:
    while True:
        if cancel_event.is_set():
            return ExecutionResult(outcome="cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return ExecutionResult(outcome="timeout")
        try:
            kind, payload = messages.get(timeout=min(_POLL_SECONDS, remaining))
        except queue.Empty:
            continue
        if kind == "eof":
            return ExecutionResult(
                outcome="error", error_type="child_exited", error_message="no final message"
            )
        try:
            message = json.loads(payload)
        except json.JSONDecodeError:
            # A line on the protocol channel that is not JSON: user print()
            # is redirected off this channel (see _child.py), so this means
            # the protocol itself is broken, not merely noisy user output.
            return ExecutionResult(
                outcome="error",
                error_type="protocol_violation",
                error_message=f"unparseable protocol line: {payload!r}",
            )
        if not isinstance(message, dict):
            # Valid JSON, but not the object every protocol message is.
            return ExecutionResult(
                outcome="error",
                error_type="protocol_violation",
                error_message=f"protocol line was not a JSON object: {payload!r}",
            )
        result = _handle_child_message(proc, message, tool_caller, refusal)
        if result is not None:
            return result


def _handle_child_message(proc, message, tool_caller, refusal) -> ExecutionResult | None:
    kind = message.get("type")
    if kind == "tool_call":
        return _reply_to_tool_call(proc, message, tool_caller, refusal)
    if not isinstance(kind, str) or kind not in _FINAL_MESSAGE_FIELDS:
        return ExecutionResult(
            outcome="error",
            error_type="protocol_violation",
            error_message=f"missing or unknown child message type: {kind!r}",
        )
    missing = [field for field in _FINAL_MESSAGE_FIELDS[kind] if field not in message]
    if missing:
        return ExecutionResult(
            outcome="error",
            error_type="protocol_violation",
            error_message=f"{kind} message missing field(s): {missing}",
        )
    if kind == "final_result":
        return ExecutionResult(outcome="ok", value=message["value"])
    return ExecutionResult(
        outcome="error", error_type=message["error_type"], error_message=message["message"]
    )


def _reply_to_tool_call(proc, message, tool_caller, refusal) -> ExecutionResult | None:
    try:
        result = tool_caller(message["name"], message["args"])
        reply = {"type": "tool_result", "result": result}
    except Refused as refused:
        refusal.record(refused.reason)
        reply = {"type": "tool_refused", "reason": refused.reason}
    except Exception as error:  # noqa: BLE001 a tool's own failure must reach the child as
        # data, never crash this process
        reply = {"type": "tool_error", "error_type": type(error).__name__, "message": str(error)}
    if not _send(proc, reply):
        return _fail_pipe_closed(proc, "the child's stdin closed before its tool reply was sent")
    return None
