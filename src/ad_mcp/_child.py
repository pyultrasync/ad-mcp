"""Trusted harness run inside the sandboxed child process.

This file is the only code that runs with the elevated trust of being part
of ``ad_mcp`` inside the child; everything it ``exec``'s afterwards (the
operation's own code) is developer-written, in v0 (see CONTRIBUTING.md hard rule
11), and never gets a credential or a tool object, only this module's
``Tools`` proxy, which writes a request line on the protocol channel and
blocks for the parent's reply.

The serving loop is ``_serve()``, reached only from the ``__main__`` guard
at the bottom of this file: the one path the executor's child process
actually runs. ``main()`` is a safety guard, not the loop, so that
importing this module and calling ``main()`` with nothing set up (the
lane-readiness start-up check, or anyone else probing the module as a
library) never reads stdin, never sets a process-wide resource limit on
the caller, and never hangs: it prints one line and raises
``SystemExit(2)``.
"""

from __future__ import annotations

import json
import os
import sys

try:
    import resource
except ImportError:  # resource is POSIX-only; the parent only runs this on POSIX
    resource = None  # type: ignore[assignment]

_ONE_GIB = 1 * 1024 * 1024 * 1024
_CPU_SECONDS = 5


class ToolRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ToolExecutionError(Exception):
    """The tool itself raised, something other than a ``Refused`` decision.

    Carries the parent's own exception type name as ``error_type``, so an
    operation that does not catch this sees the same shape of information
    the parent recorded in the ``tool_call`` event.
    """

    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(message)
        self.error_type = error_type


class Tools:
    """The proxy the executed code uses to request a tool call.

    By design this is the only route from here to a tool: ``call`` never
    holds a tool object or a credential, only this pipe. Enforced only
    against code that does not try to bypass it (see AUTHZ.md boundary 0);
    this milestone's executor runs developer-written code only, never
    model-written code, which is why that is enough here.
    """

    def __init__(self, protocol_out) -> None:
        self._protocol_out = protocol_out

    def call(self, name: str, args: dict) -> dict:
        _write({"type": "tool_call", "name": name, "args": args}, self._protocol_out)
        reply = _read_one()
        if reply["type"] == "tool_refused":
            raise ToolRefused(reply["reason"])
        if reply["type"] == "tool_error":
            raise ToolExecutionError(reply["error_type"], reply["message"])
        return reply["result"]


def _write(message: dict, stream) -> None:
    stream.write(json.dumps(message) + "\n")
    stream.flush()


def _read_one() -> dict:
    line = sys.stdin.readline()
    if not line:
        raise EOFError("parent closed the pipe")
    return json.loads(line)


def _set_resource_limits() -> None:
    """Linux only: cap address space and CPU time before user code runs.

    macOS (``sys.platform == "darwin"``) accepts the ``RLIMIT_AS`` call but
    does not enforce it, so this is not a memory ceiling there; see
    ``executor.py`` for the containment statement this backs.
    """
    if resource is None or sys.platform != "linux":
        return
    resource.setrlimit(resource.RLIMIT_AS, (_ONE_GIB, _ONE_GIB))
    resource.setrlimit(resource.RLIMIT_CPU, (_CPU_SECONDS, _CPU_SECONDS))


def _protect_protocol_channel():
    """Give the protocol its own channel, away from the user code's stdout.

    Duplicates the real stdout file descriptor (the one the parent reads
    the JSON protocol lines from) to a fresh fd, then points fd 1 back at
    fd 2 (stderr), so a ``print()`` from the operation's own code lands on
    stderr instead of corrupting the protocol stream the parent is parsing
    line by line. Returns a text file object open on the duplicated fd for
    ``_write`` to use for every protocol message from here on, including
    the ``tool_call`` messages ``Tools.call`` sends while the operation's
    code is still running.
    """
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    return os.fdopen(protocol_fd, "w", buffering=1)


def _run_entrypoint(request: dict, protocol_out) -> dict:
    namespace: dict = {}
    # this process exists only to exec developer-written operation code under containment
    exec(compile(request["code"], "<operation>", "exec"), namespace)  # noqa: S102
    entrypoint = namespace[request["entrypoint"]]
    value = entrypoint(Tools(protocol_out), request["args"])
    return {"type": "final_result", "value": value}


def _serve() -> None:
    """Read one request, run it under containment, and report the result.

    Resource limits are set only after the first (and only) request is
    read, never at import time or before: a module that sets a
    process-wide limit as a side effect of being imported is exactly what
    the start-up check in ``lane-readiness.py`` exists to catch.
    """
    request = _read_one()
    _set_resource_limits()
    protocol_out = _protect_protocol_channel()
    try:
        final = _run_entrypoint(request, protocol_out)
    except Exception as error:  # noqa: BLE001 the child must always report, never crash silently
        final = {"type": "final_error", "error_type": type(error).__name__, "message": str(error)}
    _write(final, protocol_out)


def main() -> None:
    """Guard against this module being run as a library entrypoint.

    This is deliberately NOT the serving loop (that is ``_serve()``,
    reached only from the ``__main__`` guard below): calling ``main()``
    directly, for example the readiness check that imports every module
    and calls its ``main()`` with nothing set up, must never read stdin,
    set a resource limit, or hang waiting for a request that will never
    arrive. It prints one line and exits.
    """
    print(
        "ad_mcp._child: run only as the executor's child process, not as a library entrypoint",
        file=sys.stderr,
    )
    raise SystemExit(2)


if __name__ == "__main__":
    _serve()
