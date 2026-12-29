"""Worker-reaping checks for the Monty executor against the real pydantic_monty package.

No stand-in and no skip marker is used here. pydantic-monty==1.2.0 is a required dependency
in pyproject.toml, so a missing package FAILS these checks through monty_executor's typed
monty_missing error instead of skipping. The measure is the set of direct child processes of
the test process (`pgrep -P <pid>`), because Monty's pool runs its worker as a child process
(pydantic_monty.Monty(min_processes=1, ...)) and monty_executor.run exposes no worker handle.
It cannot see a descendant that re-parents itself out of this process.
"""

from __future__ import annotations

import os
import subprocess
import threading

from ad_mcp import monty_executor
from ad_mcp.gateway import Refused


def _children() -> set[str]:
    return set(
        subprocess.run(
            ["pgrep", "-P", str(os.getpid())], check=False, capture_output=True, text=True
        ).stdout.split()
    )


def _recording(calls, seen, reply):
    def tool_caller(name, call_args):
        calls.append(name)
        seen.update(_children())  # positive control: the worker is alive during a tool call
        return reply(name)

    return tool_caller


def _assert_no_worker_left(before, seen):
    assert seen - before
    assert _children() - before == set()
    assert not (seen - before) & _children()


def test_success_leaves_no_worker():
    """Establishes: a run that returns a value leaves no worker child behind. Cannot
    establish: that a worker is reaped when the host process is killed mid-run."""
    before, calls, seen = _children(), [], set()
    code = "def run(tools, args):\n    return {'n': tools.call('ledger/a', {})['v']}\n"
    caller = _recording(calls, seen, lambda name: {"v": 1})
    result = monty_executor.run(code, "run", {}, caller, timeout_s=5.0)
    assert result.outcome == "ok"
    assert result.value == {"n": 1}
    _assert_no_worker_left(before, seen)


def test_refused_tool_call_leaves_no_worker():
    """Establishes: a run ended by an uncaught tool refusal leaves no worker child behind.
    Cannot establish: that a worker is reaped when the host process is killed mid-run."""

    def refuse(name):
        raise Refused("not_in_capability")

    before, calls, seen = _children(), [], set()
    code = "def run(tools, args):\n    tools.call('ledger/a', {})\n    return {}\n"
    result = monty_executor.run(code, "run", {}, _recording(calls, seen, refuse), timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "PermissionError"
    assert result.tool_refusal_reason == "not_in_capability"
    _assert_no_worker_left(before, seen)


def test_timeout_leaves_no_worker():
    """Establishes: a run stopped by its timeout leaves no worker child behind. Cannot
    establish: that the deadline is met while a tool call is in flight (the deadline is
    checked only between tool calls)."""
    before, calls, seen = _children(), [], set()
    code = "def run(tools, args):\n    tools.call('ledger/a', {})\n    while True:\n        pass\n"
    caller = _recording(calls, seen, lambda name: {})
    result = monty_executor.run(code, "run", {}, caller, timeout_s=1.0)
    assert result.outcome == "timeout"
    assert result.error_type == "timeout"
    _assert_no_worker_left(before, seen)


def test_cancellation_leaves_no_worker():
    """Establishes: a run cancelled at a tool-call boundary leaves no worker child behind.
    Cannot establish: a stop between boundaries, since cancellation is observed only at
    tool-call boundaries, so a run making no further tool call is not stopped by
    cancel_event and runs until its timeout."""
    cancel_event = threading.Event()

    def cancel_on_first(name):
        cancel_event.set()
        return {}

    before, calls, seen = _children(), [], set()
    code = (
        "def run(tools, args):\n"
        "    tools.call('ledger/a', {})\n"
        "    tools.call('ledger/b', {})\n"
        "    return {}\n"
    )
    caller = _recording(calls, seen, cancel_on_first)
    result = monty_executor.run(code, "run", {}, caller, timeout_s=5.0, cancel_event=cancel_event)
    assert result.outcome == "cancelled"
    assert calls == ["ledger/a"]  # the second call was stopped and never reached tool_caller
    _assert_no_worker_left(before, seen)
