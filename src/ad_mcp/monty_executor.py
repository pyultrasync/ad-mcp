"""Runs developer-written operation code in the Monty sandbox (``pydantic_monty``).

Opt-in and off by default: the runner selects this executor only when
``use_monty_executor`` is true, which the command line sets from
``AD_MCP_MONTY_EXECUTOR=1`` (``settings.load_settings``). It keeps the same
contract as ``executor.run``. It runs developer-written code, and runs
model-written code only under CONTRIBUTING.md rule 11's exception: the runner
refuses an operation whose trust_tier is ``generated_unreviewed`` before it
gets here unless ``monty_runs_generated_unreviewed`` is on (off by default).

``pydantic_monty`` is imported lazily, only inside ``run()``, so an
environment without pydantic_monty still imports and collects this
module. When the package is missing, ``run()`` returns a typed
``monty_missing`` error; it never falls back to any other executor.

Tool calls reach the gateway only through one host function,
``_ad_mcp_tool_call``, passed to Monty as an external function; the sandbox
side holds only a small ``_Tools`` proxy class written in the snippet itself,
never a host tool object. A refused call is raised in the sandbox as a
``PermissionError`` and its reason is carried out in
``ExecutionResult.tool_refusal_reason``, whatever the code then returns.

Containment in this module: Monty's own feed duration and memory limits
(``ResourceLimits``), and the pool and session context managers, which are
the whole of the cleanup. NOT verified here, stated plainly: returning
within the timeout during a tool call. The deadline and ``cancel_event`` are
checked only at tool-call boundaries, as in ``executor.py``, so a slow call to
a synthetic tool can run past the deadline; an upstream call over stdio or HTTP
ends as ``transport_timeout`` once the capability deadline arrives.

An optional ``Exposure`` (off by default) gives the feed a planted environment, a read-only
mount and captured print output. ``print_sink`` (default None), given by the runner only while the data-flow exit check is on, captures print output when no Exposure is given; with neither, print output is not captured and Monty writes it to the host's stdout.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import importlib
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ad_mcp import data_flow_exit, external_admission
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Refused

_MONTY_MODULE = "pydantic_monty"
_MEMORY_LIMIT_BYTES = 256 * 1024 * 1024
_REQUEST_GRACE_S = 5.0
_ARGS_NAME = "_ad_mcp_args"
_TOOL_CALL_NAME = "_ad_mcp_tool_call"
# Refusals whose tool name or args may hold a foreign value: never kept in Exposure.tool_calls.
_EXIT_REFUSAL_REASONS = frozenset(r.value for r in data_flow_exit.ExitRefusalReason)
WORKSPACE = "/workspace"  # virtual path an Exposure's host_dir is mounted at
_PRELUDE = (
    "class _Tools:\n    def call(self, name, args):\n        return _ad_mcp_tool_call(name, args)\n"
)
_MISSING_MESSAGE = (
    "pydantic_monty is not importable; install the project's required dependencies "
    "(uv sync --frozen)"
)
_KINDS = ("NoneType", "bool", "bytes", "dict", "float", "int", "list", "set", "str", "tuple")
_ARITHMETIC = ("+", "+=", "-", "*", "/", "//", "%", "** or pow()", "&", "|", "^", "<<", ">>")
# A whole Monty message form -> ad-mcp's own wording of it.
_SHAPE_FORMS = {
    "{a} indices must be integers or slices, not {b}": "{a} was indexed with {b}",
    "string indices must be integers, not '{b}'": "str was indexed with {b}",
    "'{a}' object is not subscriptable": "{a} was indexed",
    "'{a}' object does not support item assignment": "an item of {a} was assigned",
    "'{a}' object is not iterable": "{a} was iterated over",
    "cannot unpack non-iterable {a} object": "{a} was unpacked",
    "'{a}' object is not callable": "{a} was called",
    "object of type '{a}' has no len()": "len() was given {a}",
    "argument of type '{a}' is not a container or iterable": "'in' was applied to {a}",
    'can only concatenate {a} (not "{b}") to {a}': "+ was applied to {a} and {b}",
    **{
        f"unsupported operand type(s) for {op}: '{{a}}' and '{{b}}'": f"{op} was applied to "
        f"{{a}} and {{b}}"
        for op in _ARITHMETIC
    },
    **{
        f"'{op}' not supported between instances of '{{a}}' and '{{b}}'": f"{op} was applied to "
        f"{{a}} and {{b}}"
        for op in ("<", "<=", ">", ">=")
    },
}
_SHAPE_FAILURES = {
    form.format(a=a, b=b): wording.format(a=a, b=b)
    for form, wording in _SHAPE_FORMS.items()
    for a in _KINDS
    for b in _KINDS
}
# With one of these in the program, a TypeError may be its own, a tool call's or placed on another
# line, or a kind name may be one the program chose.
_ORIGIN_UNCERTAIN = (ast.Raise, ast.Try, ast.TryStar, ast.With, ast.AsyncWith, ast.ClassDef)


# The one seam a test replaces: the Monty package is reached only through this.
def _import_monty():
    return importlib.import_module(_MONTY_MODULE)


@dataclasses.dataclass(frozen=True)
class Exposure:
    """Host material handed to one feed. ``environ`` is the whole environment ``os.getenv``
    sees (never the host's). ``host_dir`` is mounted read-only at ``WORKSPACE``. Print output is
    appended to ``logs``, and every tool call's (name, args) is appended to ``tool_calls`` before
    it is forwarded; the entry is removed again when the gateway refuses the call with a
    data-flow exit reason (``data_flow_exit.ExitRefusalReason``), whose name or args may hold a
    foreign value."""

    environ: dict[str, str]
    host_dir: Path
    logs: list[str] = dataclasses.field(default_factory=list)
    tool_calls: list[tuple[str, dict[str, Any]]] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class _RunState:
    refusal_reason: str | None = None
    tool_failure_reason: str | None = None
    # The typed reason of the latest tool call, None when that call gave none.
    last_call_reason: str | None = None
    stopped: str | None = None  # None | "cancelled" | "timeout"


def run(
    code: str,
    entrypoint: str,
    args: dict[str, Any],
    tool_caller: Callable[[str, dict[str, Any]], dict[str, Any]],
    timeout_s: float,
    cancel_event: threading.Event | None = None,
    exposure: Exposure | None = None,
    print_sink: list[str] | None = None,
) -> ExecutionResult:
    """Run ``code`` in a fresh Monty session and serve its tool calls.

    The same contract as ``executor.run``; see the module docstring for
    what differs (the typed ``monty_missing`` error, Monty's own limits).
    """
    if not entrypoint.isidentifier():
        return _error("invalid_entrypoint", f"entrypoint {entrypoint!r} is not an identifier")
    try:
        monty = _import_monty()
    except ImportError:
        return _error("monty_missing", _MISSING_MESSAGE)
    if cancel_event is not None and cancel_event.is_set():
        return ExecutionResult(outcome="cancelled")
    deadline = time.monotonic() + timeout_s
    state = _RunState()

    def _tool_call(name: str, call_args: dict[str, Any]) -> dict[str, Any]:
        state.last_call_reason = None
        captured_at = None
        if exposure is not None:
            captured_at = len(exposure.tool_calls)
            exposure.tool_calls.append((name, call_args))
        if cancel_event is not None and cancel_event.is_set():
            state.stopped = state.stopped or "cancelled"
            raise RuntimeError("run cancelled")
        if time.monotonic() > deadline:
            state.stopped = state.stopped or "timeout"
            raise TimeoutError("deadline passed")
        try:
            return tool_caller(name, call_args)
        except Refused as refused:
            state.last_call_reason = refused.reason
            if state.refusal_reason is None:
                state.refusal_reason = refused.reason
            if captured_at is not None and refused.reason in _EXIT_REFUSAL_REASONS:
                del exposure.tool_calls[captured_at]
            raise PermissionError(f"tool_refused: {refused.reason}") from None
        except external_admission.ExternalResultError as failed:
            state.last_call_reason = failed.reason.value
            state.tool_failure_reason = state.tool_failure_reason or failed.reason.value
            raise
        except external_admission.ExternalCallError as failed:
            state.last_call_reason = failed.kind.value
            state.tool_failure_reason = state.tool_failure_reason or failed.kind.value
            raise
        # Any other exception propagates unchanged: Monty raises it in the
        # sandbox as the same type.

    snippet = code + "\n" + _PRELUDE + f"\n{entrypoint}(_Tools(), {_ARGS_NAME})\n"
    limits = monty.ResourceLimits(max_feed_duration_secs=timeout_s, max_memory=_MEMORY_LIMIT_BYTES)
    try:
        with (
            monty.Monty(request_timeout=timeout_s + _REQUEST_GRACE_S) as pool,
            pool.checkout(limits=limits) as session,
            contextlib.ExitStack() as stack,
        ):
            feed_kwargs: dict[str, Any] = {}
            if exposure is not None:
                feed_kwargs["os"] = monty.OSAccess(environ=dict(exposure.environ))
                feed_kwargs["print_callback"] = lambda _stream, text: exposure.logs.append(text)
                feed_kwargs["mount"] = stack.enter_context(
                    monty.MountDir(
                        host_path=exposure.host_dir, virtual_path=WORKSPACE, mode="read-only"
                    )
                )
            elif print_sink is not None:
                feed_kwargs["print_callback"] = lambda _stream, text: print_sink.append(text)
            value = session.feed_run(
                snippet,
                inputs={_ARGS_NAME: args},
                external_lookup={_TOOL_CALL_NAME: _tool_call},
                **feed_kwargs,
            )
    except monty.MontyError as error:
        result = _classify_error(monty, error, state, code)
    else:
        # The code may have caught the stop raised at a tool call; the run still stopped.
        result = _stopped_result(state) or ExecutionResult(outcome="ok", value=value)
    return dataclasses.replace(result, tool_refusal_reason=state.refusal_reason)


def _stopped_result(state: _RunState) -> ExecutionResult | None:
    if state.stopped == "cancelled":
        return ExecutionResult(outcome="cancelled")
    if state.stopped == "timeout":
        return ExecutionResult(outcome="timeout", error_type="timeout")
    return None


def _classify_error(
    monty: Any, error: Exception, state: _RunState, code: str
) -> ExecutionResult:
    stopped = _stopped_result(state)
    if stopped is not None:
        return stopped
    if isinstance(error, monty.MontyCrashedError) and error.timed_out:
        return ExecutionResult(outcome="timeout", error_type="timeout")
    inner = error.exception()
    if type(inner) is TimeoutError:
        return ExecutionResult(outcome="timeout", error_type="timeout")
    line = _program_line(monty, error, state, code)
    return ExecutionResult(
        outcome="error",
        error_type=state.tool_failure_reason or type(inner).__name__,
        error_message=str(error),
        error_line=line,
        error_shape=None if line is None else _error_shape(error, line, code),
    )


def _program_line(monty: Any, error: Exception, state: _RunState, code: str) -> int | None:
    """The innermost line of the program's own text in ``error``'s traceback, else None.

    The snippet starts with the program's text, so its line numbers need no shift; the prelude and
    the entry call follow it and are dropped. A typed tool reason gets a line only when the run
    ended in a tool call that gave that reason.
    """
    if not isinstance(error, (monty.MontyRuntimeError, monty.MontySyntaxError)):
        return None
    lines = [frame.line for frame in error.traceback()]  # outermost first
    last_own = code.count("\n") + (not code.endswith("\n"))
    reported = state.refusal_reason or state.tool_failure_reason
    if reported is not None and not (
        lines and lines[-1] > last_own and state.last_call_reason == reported
    ):
        return None
    return next((line for line in reversed(lines) if 1 <= line <= last_own), None)


def _error_shape(error: Any, line: int, code: str) -> str | None:
    """ad-mcp's own wording of a wrong-shape failure the interpreter itself raised at ``line`` of
    the program's own text, else None, and never any part of the message."""
    inner = error.exception()
    shape = _SHAPE_FAILURES.get(str(inner)) if type(inner) is TypeError else None
    # An innermost frame on another line means it was raised below the program's text, in a tool
    # call.
    if shape is None or error.traceback()[-1].line != line:
        return None
    try:
        nodes = ast.walk(ast.parse(code))
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return None
    return None if any(isinstance(node, _ORIGIN_UNCERTAIN) for node in nodes) else shape


def _error(error_type: str, message: str) -> ExecutionResult:
    return ExecutionResult(outcome="error", error_type=error_type, error_message=message)
