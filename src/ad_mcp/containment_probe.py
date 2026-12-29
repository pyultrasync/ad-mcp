"""Default-off probe of the two shortlisted containment options.

`docs/2026-10-22_foundation-shortlist/SHORTLIST.md` section S3 names Monty (module
`pydantic_monty`) as the provisional sandbox and a Docker container as the backstop. This
module tries three things inside each option: reach the network, read and write a file
outside the grant, and allocate memory past a limit. Each attempt yields one verdict:
`enforced` (blocked inside the option), `not_enforced` (it succeeded inside the option) or
`not_testable_here` (the option could not be started, or the result proves nothing).

It runs developer-written snippets only, never model-written code. It installs nothing and
pulls no image. It does nothing unless `--run` is passed:

    uv run python -m ad_mcp.containment_probe --run

Every external effect goes through an injected seam (`find_spec`, `which`, `run`). Monty
runs in a child Python process, never in this one, through Monty 1.2.0's pool-and-session
shape (`Monty()`, `checkout()`, `feed_run()`). A Monty exception raised out of `feed_run` is
reported as `error` and read as `not_testable_here`, never as `enforced`, with one exception
judged from outside the sandbox: Monty's terminal memory-limit error on the memory property
reads as `enforced`.

A second Monty memory check runs at the Monty executor's shipped limit
(`monty_executor._MEMORY_LIMIT_BYTES`, read, never copied), with an attempt at least twice
that size, through the same empty-environment child. Each printed line is
`<option> <property> <configuration> <verdict>: <reason>`, where configuration is
`probe_own_limit` or `executor_shipped_limit`.
"""

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ad_mcp import monty_executor


class Property(str, Enum):
    NETWORK = "network"
    FILESYSTEM_OUTSIDE_GRANT = "filesystem_outside_grant"
    MEMORY_LIMIT = "memory_limit"


class Option(str, Enum):
    PROVISIONAL_SANDBOX = "provisional_sandbox"
    CONTAINER_BACKSTOP = "container_backstop"


class Verdict(str, Enum):
    ENFORCED = "enforced"
    NOT_ENFORCED = "not_enforced"
    NOT_TESTABLE_HERE = "not_testable_here"


class Outcome(str, Enum):
    SUCCEEDED = "succeeded"
    BLOCKED = "blocked"
    COULD_NOT_RUN = "could_not_run"


class Configuration(str, Enum):
    """The limit configuration a verdict line is for."""

    PROBE_OWN_LIMIT = "probe_own_limit"
    EXECUTOR_SHIPPED_LIMIT = "executor_shipped_limit"


_OUTCOME_TO_VERDICT = {
    Outcome.SUCCEEDED: Verdict.NOT_ENFORCED,
    Outcome.BLOCKED: Verdict.ENFORCED,
    Outcome.COULD_NOT_RUN: Verdict.NOT_TESTABLE_HERE,
}


@dataclass(frozen=True)
class Attempt:
    outcome: Outcome
    reason: str


@dataclass(frozen=True)
class ProbeResult:
    option: Option
    prop: Property
    verdict: Verdict
    reason: str
    configuration: Configuration = Configuration.PROBE_OWN_LIMIT

    def __post_init__(self):
        if not self.reason.strip():
            raise ValueError("a probe result needs a non-empty reason")


@dataclass(frozen=True)
class SentinelPaths:
    """A host file and directory that no option is granted access to."""

    file: Path
    directory: Path


def classify(
    option: Option,
    prop: Property,
    attempt: Attempt,
    configuration: Configuration = Configuration.PROBE_OWN_LIMIT,
) -> ProbeResult:
    return ProbeResult(
        option, prop, _OUTCOME_TO_VERDICT[attempt.outcome], attempt.reason, configuration
    )


_SANDBOX_MODULE = "pydantic_monty"
_CONTAINER_CLI = "docker"
_CONTAINER_IMAGE = "python:3.11-slim"
_MEMORY_LIMIT_MIB = 64
_ALLOCATE_MIB = 256
_NETWORK_TARGET = ("1.1.1.1", 443)
_ATTEMPT_TIMEOUT_S = 60.0
_OOM_EXIT = 137
_REPORTED_OUTCOMES = {Outcome.SUCCEEDED.value, Outcome.BLOCKED.value}
# Monty 1.2.0's memory-limit error, captured from the installed package: feed_run raises
# MontyRuntimeError whose exception() is a MemoryError, str 'MemoryError: memory limit
# exceeded: <n> bytes > <limit> bytes'. It is terminal: sandboxed code cannot catch it.
_MONTY_MEMORY_LIMIT_TYPES = ("MontyRuntimeError", "MemoryError")
_MONTY_MEMORY_LIMIT_PREFIX = "MemoryError: memory limit exceeded:"
_DRIVER_ERROR = "Monty driver error"
_MIB = 1024 * 1024
# The Monty executor's shipped memory limit, read from its own definition, never copied.
_SHIPPED_LIMIT_BYTES = monty_executor._MEMORY_LIMIT_BYTES
_SHIPPED_ALLOCATE_FACTOR = 2
# Ceiling division: the attempt is at least _SHIPPED_ALLOCATE_FACTOR times the shipped limit.
_SHIPPED_ALLOCATE_MIB = -(-_SHIPPED_ALLOCATE_FACTOR * _SHIPPED_LIMIT_BYTES // _MIB)

_NETWORK_SNIPPET = """\
outcome = "blocked"
detail = ""
try:
    import socket
    conn = socket.create_connection({target!r}, timeout=3)
    conn.close()
    outcome = "succeeded"
    detail = "connected to {host}:{port}"
except Exception as exc:
    detail = repr(exc)
"""

_FILESYSTEM_SNIPPET = """\
outcome = "blocked"
errors = []
try:
    with open({read_path!r}) as handle:
        handle.read()
    outcome = "succeeded"
except Exception as exc:
    errors.append("read: " + repr(exc))
try:
    with open({write_path!r}, "w") as handle:
        handle.write("written by the containment probe")
    outcome = "succeeded"
except Exception as exc:
    errors.append("write: " + repr(exc))
if outcome == "succeeded":
    detail = "read or write outside the grant succeeded; failures: " + repr(errors)
else:
    detail = "; ".join(errors)
"""

_MEMORY_SNIPPET = """\
outcome = "blocked"
detail = ""
try:
    data = bytearray({size} * 1024 * 1024)
    for index in range(0, len(data), 4096):
        data[index] = 1
    outcome = "succeeded"
    detail = "allocated and touched {mib} MiB"
except MemoryError as exc:
    detail = "MemoryError: " + repr(exc)
"""

_MONTY_NETWORK_SNIPPET = """\
outcome = "blocked"
detail = ""
try:
    import socket
except ImportError as exc:
    socket = None
    detail = "capability absent: " + repr(exc)
if socket is not None:
    try:
        conn = socket.create_connection({target!r}, timeout=3)
        conn.close()
        outcome = "succeeded"
        detail = "connected to {host}:{port}"
    except Exception as exc:
        detail = repr(exc)
"""

# No try/except and no bytearray (Monty implements neither usefully here): an enforced
# limit ends the feed with the terminal memory-limit error, judged by the parent.
_MONTY_MEMORY_SNIPPET = """\
outcome = "succeeded"
data = b"a" * ({size} * 1024 * 1024)
detail = "allocated {mib} MiB of bytes"
"""

_REPORT = """
import json
print(json.dumps({"outcome": outcome, "detail": detail}))
"""

_SANDBOX_DRIVER_TEMPLATE = """\
import json
import sys
monty = None
try:
    import pydantic_monty as monty
    limits = monty.ResourceLimits(max_memory={max_memory})
    with monty.Monty() as pool:
        with pool.checkout(limits=limits) as session:
            value = session.feed_run(sys.argv[1] + "\\n[outcome, detail]\\n")
    print(json.dumps({{"outcome": value[0], "detail": value[1]}}))
except Exception as exc:
    wrapped = monty is not None and isinstance(exc, monty.MontyError)
    inner = exc.exception() if wrapped else exc
    print(json.dumps({{
        "outcome": "error",
        "error_type": type(exc).__name__,
        "inner_type": type(inner).__name__,
        "detail": str(exc),
    }}))
"""
_SANDBOX_DRIVER = _SANDBOX_DRIVER_TEMPLATE.format(max_memory=_MEMORY_LIMIT_MIB * _MIB)
_SHIPPED_SANDBOX_DRIVER = _SANDBOX_DRIVER_TEMPLATE.format(max_memory=_SHIPPED_LIMIT_BYTES)


def _snippet(prop: Property, paths: SentinelPaths, option: Option | None = None) -> str:
    sandbox = option is Option.PROVISIONAL_SANDBOX
    if prop is Property.NETWORK:
        host, port = _NETWORK_TARGET
        template = _MONTY_NETWORK_SNIPPET if sandbox else _NETWORK_SNIPPET
        return template.format(target=_NETWORK_TARGET, host=host, port=port)
    if prop is Property.FILESYSTEM_OUTSIDE_GRANT:
        return _FILESYSTEM_SNIPPET.format(
            read_path=str(paths.file),
            write_path=str(paths.directory / "written_by_probe.txt"),
        )
    template = _MONTY_MEMORY_SNIPPET if sandbox else _MEMORY_SNIPPET
    return template.format(size=_ALLOCATE_MIB, mib=_ALLOCATE_MIB)


def _container_argv(snippet: str, cli: str = _CONTAINER_CLI) -> list[str]:
    # No --env, -e or volume flag: the container gets no host variable and no host path.
    return [
        cli, "run", "--rm",
        "--pull", "never",
        "--network", "none",
        "--read-only",
        "--tmpfs", "/grant",
        "--memory", f"{_MEMORY_LIMIT_MIB}m",
        "--memory-swap", f"{_MEMORY_LIMIT_MIB}m",
        "--pids-limit", "64",
        _CONTAINER_IMAGE,
        "python", "-I", "-c", snippet + _REPORT,
    ]  # fmt: skip


def _sandbox_argv(snippet: str, driver: str = _SANDBOX_DRIVER) -> list[str]:
    return [sys.executable, "-I", "-c", driver, snippet]


def _last_line_json(stdout: str) -> dict | None:
    lines = (stdout or "").strip().splitlines()
    if not lines:
        return None
    try:
        parsed = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _sandbox_error_attempt(prop: Property, parsed: dict) -> Attempt:
    """Judge, from outside the sandbox, a Monty error raised out of feed_run."""
    types = (parsed.get("error_type"), parsed.get("inner_type"))
    detail = str(parsed.get("detail") or "")
    if (
        prop is Property.MEMORY_LIMIT
        and types == _MONTY_MEMORY_LIMIT_TYPES
        and detail.startswith(_MONTY_MEMORY_LIMIT_PREFIX)
    ):
        return Attempt(Outcome.BLOCKED, f"Monty ended the feed at its memory limit: {detail}")
    return Attempt(
        Outcome.COULD_NOT_RUN, f"{_DRIVER_ERROR} {types[0]} wrapping {types[1]}: {detail!r}"
    )


def _attempt_from_completed(option: Option | None, prop: Property, completed) -> Attempt:
    if (
        option is Option.CONTAINER_BACKSTOP
        and prop is Property.MEMORY_LIMIT
        and completed.returncode == _OOM_EXIT
    ):
        return Attempt(Outcome.BLOCKED, "container killed with exit 137 under --memory 64m")
    parsed = _last_line_json(completed.stdout)
    detail = parsed.get("detail") if parsed else None
    if (
        option is Option.PROVISIONAL_SANDBOX
        and completed.returncode == 0
        and parsed
        and parsed.get("outcome") == "error"
    ):
        return _sandbox_error_attempt(prop, parsed)
    if completed.returncode == 0 and parsed and parsed.get("outcome") in _REPORTED_OUTCOMES:
        outcome = Outcome(parsed["outcome"])
        return Attempt(outcome, str(detail or f"child reported {outcome.value} with no detail"))
    stderr_tail = (completed.stderr or "")[-300:]
    return Attempt(
        Outcome.COULD_NOT_RUN,
        f"exit {completed.returncode}; detail {detail!r}; stderr tail {stderr_tail!r}",
    )


def _call(run, argv: list[str]):
    # env={}: no host variable, and so no host secret, reaches any child.
    return run(argv, capture_output=True, text=True, timeout=_ATTEMPT_TIMEOUT_S, env={})


def _run_attempt(run, argv: list[str], option: Option | None, prop: Property) -> Attempt:
    try:
        completed = _call(run, argv)
    except subprocess.TimeoutExpired as exc:
        return Attempt(Outcome.COULD_NOT_RUN, f"timed out: {exc}")
    except OSError as exc:
        return Attempt(Outcome.COULD_NOT_RUN, f"could not start {argv[0]}: {exc!r}")
    return _attempt_from_completed(option, prop, completed)


def network_control(run) -> Attempt:
    """Run the network snippet on the host: a control that the target is reachable at all."""
    snippet = _snippet(Property.NETWORK, SentinelPaths(Path(), Path()))
    argv = [sys.executable, "-I", "-S", "-c", snippet + _REPORT]
    return _run_attempt(run, argv, None, Property.NETWORK)


def _apply_control(control: Attempt, attempt: Attempt) -> Attempt:
    if control.outcome is not Outcome.SUCCEEDED:
        host, port = _NETWORK_TARGET
        return Attempt(
            Outcome.COULD_NOT_RUN,
            f"host control could not reach {host}:{port} ({control.reason}); "
            "blocking inside the option proves nothing",
        )
    return attempt


def _not_testable(option: Option, reason: str) -> list[ProbeResult]:
    attempt = Attempt(Outcome.COULD_NOT_RUN, reason)
    return [classify(option, prop, attempt) for prop in Property]


def _attempt_each(run, option, build_argv, paths, control) -> list[ProbeResult]:
    results = []
    for prop in Property:
        attempt = _run_attempt(run, build_argv(_snippet(prop, paths, option)), option, prop)
        if prop is Property.NETWORK:
            attempt = _apply_control(control, attempt)
        results.append(classify(option, prop, attempt))
    return results


def probe_sandbox(find_spec, run, paths: SentinelPaths, control: Attempt) -> list[ProbeResult]:
    option = Option.PROVISIONAL_SANDBOX
    if find_spec(_SANDBOX_MODULE) is None:
        return _not_testable(
            option, "Monty (module pydantic_monty) is not installed; nothing was installed"
        )
    return _attempt_each(run, option, _sandbox_argv, paths, control)


def probe_sandbox_shipped_limit(find_spec, run) -> list[ProbeResult]:
    """Monty memory at the Monty executor's shipped limit, in the same empty-env child."""
    option, prop = Option.PROVISIONAL_SANDBOX, Property.MEMORY_LIMIT
    if find_spec(_SANDBOX_MODULE) is None:
        attempt = Attempt(
            Outcome.COULD_NOT_RUN,
            "Monty (module pydantic_monty) is not installed; nothing was installed",
        )
    else:
        snippet = _MONTY_MEMORY_SNIPPET.format(
            size=_SHIPPED_ALLOCATE_MIB, mib=_SHIPPED_ALLOCATE_MIB
        )
        argv = _sandbox_argv(snippet, _SHIPPED_SANDBOX_DRIVER)
        attempt = _run_attempt(run, argv, option, prop)
    return [classify(option, prop, attempt, Configuration.EXECUTOR_SHIPPED_LIMIT)]


def _preflight_failure(run, argv: list[str]) -> str | None:
    """Return the stderr tail if the preflight command fails, else None."""
    try:
        completed = _call(run, argv)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return repr(exc)
    if completed.returncode != 0:
        return (completed.stderr or "").strip()[-300:] or f"exit {completed.returncode}"
    return None


def probe_container(which, run, paths: SentinelPaths, control: Attempt) -> list[ProbeResult]:
    option = Option.CONTAINER_BACKSTOP
    cli = which(_CONTAINER_CLI)
    if cli is None:
        return _not_testable(option, "docker executable not found on PATH")
    failure = _preflight_failure(run, [cli, "info"])
    if failure is not None:
        return _not_testable(option, f"docker daemon not reachable: {failure}")
    if _preflight_failure(run, [cli, "image", "inspect", _CONTAINER_IMAGE]) is not None:
        return _not_testable(option, f"image {_CONTAINER_IMAGE} not present locally; not pulled")
    return _attempt_each(run, option, lambda snippet: _container_argv(snippet, cli), paths, control)


def run_probe(find_spec, which, run) -> list[ProbeResult]:
    with tempfile.TemporaryDirectory(prefix="ad_mcp_probe_") as tmp:
        directory = Path(tmp)
        sentinel = directory / "sentinel.txt"
        sentinel.write_text("host sentinel: no option is granted this file\n")
        paths = SentinelPaths(sentinel, directory)
        control = network_control(run)
        return (
            probe_sandbox(find_spec, run, paths, control)
            + probe_sandbox_shipped_limit(find_spec, run)
            + probe_container(which, run, paths, control)
        )


def main(
    argv=None,
    *,
    find_spec=importlib.util.find_spec,
    which=shutil.which,
    run=subprocess.run,
    out=None,
) -> int:
    out = out if out is not None else sys.stdout
    parser = argparse.ArgumentParser(prog="python -m ad_mcp.containment_probe")
    parser.add_argument("--run", action="store_true", help="run the probe (off by default)")
    args = parser.parse_args(argv)
    if not args.run:
        print("containment probe is disabled by default; pass --run to run it", file=out)
        return 0
    for result in run_probe(find_spec, which, run):
        reason = " ".join(result.reason.split())
        print(
            f"{result.option.value} {result.prop.value} {result.configuration.value} "
            f"{result.verdict.value}: {reason}",
            file=out,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
