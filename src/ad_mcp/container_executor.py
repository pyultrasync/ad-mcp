"""Runs developer-written operation code inside a Docker container.

Opt-in and off by default: the runner selects this module only when
``AD_MCP_CONTAINER_EXECUTOR=1`` (read by ``cli`` from ``settings``); the
process executor (``executor.run``) stays the default. ``run()`` keeps the
same contract as ``executor.run``: the same signature, the same wire
protocol with the ``_child.py`` harness, the same timeout and cancel
checks (``executor._drive_child`` is reused unchanged) and the same
``ExecutionResult`` error shape. Like the process executor it runs
developer-written code only, never model-written code (CONTRIBUTING.md rule 11).

Each container starts with these confinement flags:

- ``--network none``: no network interface beyond loopback.
- ``--read-only``: a read-only root filesystem.
- ``--memory`` and ``--memory-swap`` both ``_MEMORY_LIMIT``: a memory
  ceiling with no extra swap.
- ``--cpus`` ``_CPUS`` and ``--pids-limit`` ``_PIDS_LIMIT``.
- ``--pull never``: the image must already be local; nothing is pulled.
- no ``-e``, ``--env``, ``--env-file``, ``-v``, ``--volume``, ``--mount``
  or ``--tmpfs`` flag, and ``env -i`` before the container's python, so
  the harness sees no environment and no host path.

The harness source is sent as the ``-c`` argument, so no host directory is
mounted. The docker client itself runs with an empty environment (``{}``).
The container name (``_NAME_PREFIX`` plus a random hex id) is fixed before
start, so the container can be removed by name even while start is still
in progress. A missing runtime, a daemon that does not answer or a missing
image is a typed ``error`` result; there is no fallback to the process
executor. The preflight runs before ``timeout_s`` starts and is bounded by
``2 * _PREFLIGHT_TIMEOUT_S``. The container is removed with
``rm --force`` on every exit path (ok, error, timeout, cancelled), bounded
by ``_STOP_TIMEOUT_S``.

NOT verified, stated plainly: network confinement. Only filesystem and
memory confinement were observed, by a containment probe on the container
backstop.
"""

from __future__ import annotations

import queue
import shutil
import subprocess
import threading
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from ad_mcp import executor
from ad_mcp.executor import ExecutionResult

_CLI = "docker"
_IMAGE = "python:3.11-slim"
_CONTAINER_PYTHON = "/usr/local/bin/python"
_MEMORY_LIMIT = "256m"
_CPUS = "1"
_PIDS_LIMIT = "64"
_NAME_PREFIX = "ad-mcp-exec-"
_PREFLIGHT_TIMEOUT_S = 10.0
_STOP_TIMEOUT_S = 5.0

# The one seam a test replaces: every call to the container runtime goes through these.
_which = shutil.which
_run_cli = subprocess.run
_popen = subprocess.Popen


def run(
    code: str,
    entrypoint: str,
    args: dict[str, Any],
    tool_caller: Callable[[str, dict[str, Any]], dict[str, Any]],
    timeout_s: float,
    cancel_event: threading.Event | None = None,
) -> ExecutionResult:
    """Run ``code`` in a fresh container and serve its tool requests.

    The same contract as ``executor.run``; see the module docstring for
    what differs (the confinement flags, the typed runtime errors).
    """
    cli = _which(_CLI)
    if cli is None:
        return _error("container_runtime_missing", f"{_CLI} was not found on PATH")
    failure = _preflight(cli)
    if failure is not None:
        return failure
    name = _NAME_PREFIX + uuid.uuid4().hex
    try:
        proc = _start_container(cli, name)
    except OSError as error:
        return _error("container_runtime_missing", f"{_CLI} could not be started: {error}")
    stderr_drain = executor._StderrDrain(proc)
    messages: queue.Queue[tuple[str, str | None]] = queue.Queue()
    reader = executor._start_reader(proc, messages)
    refusal = executor._RefusalTracker()
    try:
        result = executor._drive_child(
            proc, messages, code, entrypoint, args, tool_caller, timeout_s, cancel_event, refusal
        )
        result = executor._with_stderr_context(result, stderr_drain)
    finally:
        executor._kill_process_group(proc)
        _remove_container(cli, name)
        executor._close_pipes(proc, reader, stderr_drain)
    return replace(result, pid=proc.pid, tool_refusal_reason=refusal.reason)


def _error(error_type: str, message: str) -> ExecutionResult:
    return ExecutionResult(outcome="error", error_type=error_type, error_message=message)


def _cli_call(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess | None:
    """Run one bounded runtime command with an empty environment; None if it
    timed out or could not be started."""
    try:
        return _run_cli(argv, capture_output=True, text=True, timeout=timeout_s, env={})
    except (subprocess.TimeoutExpired, OSError):
        return None


def _preflight(cli: str) -> ExecutionResult | None:
    version = _cli_call([cli, "version", "--format", "{{.Server.Version}}"], _PREFLIGHT_TIMEOUT_S)
    if version is None or version.returncode != 0:
        return _error("container_runtime_unavailable", f"{_CLI} daemon did not answer")
    image = _cli_call([cli, "image", "inspect", _IMAGE], _PREFLIGHT_TIMEOUT_S)
    if image is None or image.returncode != 0:
        return _error("container_image_missing", f"image {_IMAGE} is not present locally")
    return None


def _container_argv(cli: str, name: str, harness: str) -> list[str]:
    # No -e/--env/--env-file/-v/--volume/--mount/--tmpfs flag is present, by design.
    return [cli, "run", "--rm", "-i", "--name", name, "--pull", "never", "--network", "none", "--read-only", "--memory", _MEMORY_LIMIT, "--memory-swap", _MEMORY_LIMIT, "--cpus", _CPUS, "--pids-limit", _PIDS_LIMIT, _IMAGE, "env", "-i", _CONTAINER_PYTHON, "-I", "-S", "-c", harness]  # fmt: skip


def _start_container(cli: str, name: str) -> subprocess.Popen:
    return _popen(
        _container_argv(cli, name, executor._CHILD_MODULE.read_text()),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={},
        start_new_session=True,
        text=True,
    )


def _remove_container(cli: str, name: str) -> None:
    # The result is ignored: on the ok path --rm has already removed the container.
    _cli_call([cli, "rm", "--force", name], _STOP_TIMEOUT_S)
