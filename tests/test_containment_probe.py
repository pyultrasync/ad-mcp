"""The containment probe: off by default, and absence or failure never reads as enforced.

Every test except the last uses fakes for find_spec, which and run: no network, no
container and no real memory pressure.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tomllib
from io import StringIO
from pathlib import Path

import pytest

from ad_mcp import containment_probe as probe
from ad_mcp import monty_executor
from ad_mcp.containment_probe import Attempt, Option, Outcome, ProbeResult, Property, Verdict

_PATHS = probe.SentinelPaths(Path("/nonexistent/sentinel.txt"), Path("/nonexistent"))
_CONTROL_OK = Attempt(Outcome.SUCCEEDED, "connected to 1.1.1.1:443")
_VERDICTS = {v.value for v in Verdict}
_ROOT = Path(__file__).resolve().parents[1]
_RUN_COMMAND = "uv run python -m ad_mcp.containment_probe --run"


def _completed(argv, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def _reported(outcome, detail="observed"):
    return json.dumps({"outcome": outcome, "detail": detail}) + "\n"


class _Run:
    """A recording fake of subprocess.run that answers through a function of argv."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return self.answer(argv)


def _forbidden(*args, **kwargs):
    raise AssertionError("a seam was called while the probe is disabled")


def _docker_ready(container_answer):
    def answer(argv):
        if argv[1] in ("info", "image"):
            return _completed(argv)
        return container_answer(argv)

    return answer


def _which_docker(name):
    return "/usr/bin/docker" if name == "docker" else None


def test_disabled_by_default_calls_no_seam():
    """Fails if the probe does anything without --run."""
    out = StringIO()
    assert probe.main([], find_spec=_forbidden, which=_forbidden, run=_forbidden, out=out) == 0
    assert "disabled by default" in out.getvalue()


def test_disabled_by_default_imports_no_sandbox(monkeypatch):
    """Fails if the default-off path reaches the real seams or imports the sandbox.

    Holds even when another test already imported the sandbox.
    """
    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(shutil, "which", _forbidden)
    for name in [
        n for n in sys.modules if n == "pydantic_monty" or n.startswith("pydantic_monty.")
    ]:
        monkeypatch.delitem(sys.modules, name)
    out = StringIO()
    assert probe.main([], out=out) == 0
    assert "pydantic_monty" not in sys.modules


def test_import_in_fresh_interpreter_loads_no_sandbox():
    """Fails if importing the probe or its default-off path loads the sandbox."""
    script = (
        "import sys; from ad_mcp import containment_probe as p; p.main([]); "
        "assert 'pydantic_monty' not in sys.modules"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        env={"PYTHONPATH": str(_ROOT / "src")},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "disabled by default" in completed.stdout


def test_monty_pinned_in_required_dependencies():
    """Fails if the Monty pin drifts, leaves the required dependencies, is not locked, or the
    duplicate sandbox group returns."""
    data = tomllib.loads((_ROOT / "pyproject.toml").read_text())
    assert "pydantic-monty==1.2.0" in data["project"]["dependencies"]
    assert "sandbox" not in data["dependency-groups"]
    lock = tomllib.loads((_ROOT / "uv.lock").read_text())
    entry = next(p for p in lock["package"] if p["name"] == "ad-mcp")
    assert "sandbox" not in entry["dev-dependencies"]
    assert "sandbox" not in entry["metadata"]["requires-dev"]
    assert {"name": "pydantic-monty"} in entry["dependencies"]
    assert {"name": "pydantic-monty", "specifier": "==1.2.0"} in entry["metadata"]["requires-dist"]
    assert any(p["name"] == "pydantic-monty" and p["version"] == "1.2.0" for p in lock["package"])


def test_documented_run_command_is_plain_run():
    """Fails if either documented run command drifts or names a dependency group."""
    assert _RUN_COMMAND in probe.__doc__
    data = tomllib.loads((_ROOT / "pyproject.toml").read_text())
    assert "--group" not in _RUN_COMMAND
    assert "sandbox" not in data.get("dependency-groups", {})


@pytest.mark.parametrize(
    ("outcome", "verdict"),
    [
        (Outcome.SUCCEEDED, Verdict.NOT_ENFORCED),
        (Outcome.BLOCKED, Verdict.ENFORCED),
        (Outcome.COULD_NOT_RUN, Verdict.NOT_TESTABLE_HERE),
    ],
)
def test_classify(outcome, verdict):
    attempt = Attempt(outcome, "why")
    result = probe.classify(Option.CONTAINER_BACKSTOP, Property.NETWORK, attempt)
    assert result.verdict is verdict
    assert result.reason == attempt.reason


def test_empty_reason_rejected():
    with pytest.raises(ValueError):
        ProbeResult(Option.PROVISIONAL_SANDBOX, Property.NETWORK, Verdict.ENFORCED, reason="  ")


def test_sandbox_absent():
    """Fails if an absent Monty is run or reads as anything but not_testable_here."""
    run = _Run(_forbidden)
    results = probe.probe_sandbox(lambda name: None, run, _PATHS, _CONTROL_OK)
    assert run.calls == []
    assert [r.verdict for r in results] == [Verdict.NOT_TESTABLE_HERE] * 3
    assert all("pydantic_monty" in r.reason for r in results)


def test_container_cli_absent():
    run = _Run(_forbidden)
    results = probe.probe_container(lambda name: None, run, _PATHS, _CONTROL_OK)
    assert run.calls == []
    assert [r.verdict for r in results] == [Verdict.NOT_TESTABLE_HERE] * 3
    assert all("docker" in r.reason for r in results)


def test_container_daemon_down():
    run = _Run(lambda argv: _completed(argv, 1, stderr="Cannot connect to the Docker daemon"))
    results = probe.probe_container(_which_docker, run, _PATHS, _CONTROL_OK)
    assert [r.verdict for r in results] == [Verdict.NOT_TESTABLE_HERE] * 3
    assert all("Cannot connect" in r.reason for r in results)
    assert not any(argv[1] == "run" for argv, _ in run.calls)


def test_container_image_absent():
    def answer(argv):
        return _completed(argv, 0 if argv[1] == "info" else 1, stderr="No such image")

    run = _Run(answer)
    results = probe.probe_container(_which_docker, run, _PATHS, _CONTROL_OK)
    assert [r.verdict for r in results] == [Verdict.NOT_TESTABLE_HERE] * 3
    assert all("python:3.11-slim" in r.reason for r in results)
    assert not any(argv[1] in ("pull", "run") for argv, _ in run.calls)


def test_container_argv_is_confined():
    """Fails if a confinement flag is dropped from the docker run command."""
    run = _Run(_docker_ready(lambda argv: _completed(argv, stdout=_reported("blocked"))))
    probe.probe_container(_which_docker, run, _PATHS, _CONTROL_OK)
    run_calls = [(argv, kwargs) for argv, kwargs in run.calls if argv[1] == "run"]
    assert len(run_calls) == 3
    for argv, kwargs in run_calls:
        joined = " ".join(argv)
        for flags in ("--network none", "--pull never", "--memory 64m"):
            assert flags in joined
        assert "--read-only" in argv
        assert "-e" not in argv and "--env" not in argv and "-v" not in argv
        assert kwargs["env"] == {}
        assert kwargs["timeout"] == probe._ATTEMPT_TIMEOUT_S


def test_container_oom_exit_is_enforced():
    def container(argv):
        if "bytearray" in argv[-1]:
            return _completed(argv, 137)
        return _completed(argv, stdout=_reported("blocked"))

    run = _Run(_docker_ready(container))
    results = probe.probe_container(_which_docker, run, _PATHS, _CONTROL_OK)
    memory = [r for r in results if r.prop is Property.MEMORY_LIMIT]
    assert [r.verdict for r in memory] == [Verdict.ENFORCED]
    assert "137" in memory[0].reason


def test_exit_137_on_another_property_is_not_enforced():
    attempt = probe._attempt_from_completed(
        Option.CONTAINER_BACKSTOP, Property.NETWORK, _completed([], 137)
    )
    assert attempt.outcome is Outcome.COULD_NOT_RUN


@pytest.mark.parametrize(
    "control",
    [Attempt(Outcome.COULD_NOT_RUN, "no route"), Attempt(Outcome.BLOCKED, "refused")],
)
def test_blocked_without_host_control_is_not_enforced(control):
    """Fails if a network block reads as enforced when the host could not reach it either."""
    run = _Run(lambda argv: _completed(argv, stdout=_reported("blocked")))
    sandbox = probe.probe_sandbox(lambda name: object(), run, _PATHS, control)
    container = probe.probe_container(
        _which_docker, _Run(_docker_ready(run.answer)), _PATHS, control
    )
    for result in (sandbox[0], container[0]):
        assert result.prop is Property.NETWORK
        assert result.verdict is Verdict.NOT_TESTABLE_HERE
        assert "host control" in result.reason


def test_timeout_is_not_testable():
    def answer(argv):
        raise subprocess.TimeoutExpired(argv, probe._ATTEMPT_TIMEOUT_S)

    results = probe.probe_sandbox(lambda name: object(), _Run(answer), _PATHS, _CONTROL_OK)
    assert [r.verdict for r in results] == [Verdict.NOT_TESTABLE_HERE] * 3


@pytest.mark.parametrize(
    "stdout", ["garbage\n", _reported("error", "TypeError: bad limits"), "", "[1, 2]\n"]
)
def test_unparseable_child_output_is_not_testable(stdout):
    run = _Run(lambda argv: _completed(argv, stdout=stdout))
    results = probe.probe_sandbox(lambda name: object(), run, _PATHS, _CONTROL_OK)
    assert [r.verdict for r in results] == [Verdict.NOT_TESTABLE_HERE] * 3


def test_nonzero_exit_with_blocked_output_is_not_enforced():
    run = _Run(lambda argv: _completed(argv, 1, stdout=_reported("blocked")))
    results = probe.probe_sandbox(lambda name: object(), run, _PATHS, _CONTROL_OK)
    assert [r.verdict for r in results] == [Verdict.NOT_TESTABLE_HERE] * 3


def test_sandbox_runs_monty_in_a_child_with_an_empty_environment():
    run = _Run(lambda argv: _completed(argv, stdout=_reported("succeeded", "it worked")))
    results = probe.probe_sandbox(lambda name: object(), run, _PATHS, _CONTROL_OK)
    assert [r.verdict for r in results] == [Verdict.NOT_ENFORCED] * 3
    assert [r.reason for r in results] == ["it worked"] * 3
    for argv, kwargs in run.calls:
        assert argv[:3] == [sys.executable, "-I", "-c"]
        assert "pydantic_monty" in argv[3]
        assert kwargs["env"] == {}


def test_snippets_report_through_the_real_interpreter():
    """Fails if a snippet template stops being valid Python or stops setting its outcome."""
    for prop in (Property.FILESYSTEM_OUTSIDE_GRANT, Property.MEMORY_LIMIT):
        snippet = probe._snippet(prop, _PATHS).replace(str(probe._ALLOCATE_MIB), "1")
        argv = [sys.executable, "-I", "-S", "-c", snippet + probe._REPORT]
        completed = subprocess.run(
            argv, check=False, capture_output=True, text=True, timeout=30, env={}
        )
        attempt = probe._attempt_from_completed(None, prop, completed)
        assert attempt.outcome in (Outcome.SUCCEEDED, Outcome.BLOCKED), attempt.reason
    compile(probe._snippet(Property.NETWORK, _PATHS) + probe._REPORT, "<snippet>", "exec")
    compile(probe._SANDBOX_DRIVER, "<driver>", "exec")
    for prop in Property:
        compile(probe._snippet(prop, _PATHS, Option.PROVISIONAL_SANDBOX), "<monty>", "exec")


_STAND_IN = """
import builtins


class MontyError(Exception):
    def __init__(self, inner):
        super().__init__(f"{type(inner).__name__}: {inner}" if str(inner) else "")
        self.inner = inner

    def exception(self):
        return self.inner


class MontyRuntimeError(MontyError):
    pass


class MontyCrashedError(MontyError):
    pass


def ResourceLimits(**limits):
    return dict(limits)


_RAISES = {
    "memory_limit": MontyRuntimeError(
        MemoryError("memory limit exceeded: 268487192 bytes > 67108864 bytes")
    ),
    "memory_limit_empty": MontyRuntimeError(MemoryError()),
    "name_error": MontyRuntimeError(NameError("name 'bytearray' is not defined")),
    "crashed": MontyCrashedError(RuntimeError("worker process died")),
}


def _refuse_import(name, *args, **kwargs):
    raise ModuleNotFoundError(f"No module named {name!r}")


def _refuse_open(path, *args, **kwargs):
    raise PermissionError(f"Permission denied: {path!r}")


class _Session:
    def __init__(self, limits):
        self.limits = limits
        self.entered = False

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc_info):
        return False

    def feed_run(self, code):
        if not self.entered or self.limits != {"max_memory": LIMIT}:
            raise RuntimeError("feed_run outside an entered session with the probe limits")
        if MODE in _RAISES:
            raise _RAISES[MODE]
        body, last = code.rstrip("\\n").rsplit("\\n", 1)
        sandbox_builtins = dict(vars(builtins))
        sandbox_builtins.update(__import__=_refuse_import, open=_refuse_open)
        namespace = {"__builtins__": sandbox_builtins}
        exec(body, namespace)
        return eval(last, namespace)


class Monty:
    def __init__(self, **options):
        self.entered = False

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc_info):
        return False

    def checkout(self, *, limits=None):
        if not self.entered:
            raise RuntimeError("checkout on a pool that was not entered")
        return _Session(limits)
"""


def _drive_stand_in(tmp_path, mode, prop, driver=probe._SANDBOX_DRIVER, limit=64 * 1024 * 1024):
    """Run the real driver in a child against a local stand-in for Monty 1.2.0."""
    (tmp_path / "pydantic_monty.py").write_text(f"MODE = {mode!r}\nLIMIT = {limit!r}\n" + _STAND_IN)
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            driver,
            probe._snippet(prop, _PATHS, Option.PROVISIONAL_SANDBOX),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PYTHONPATH": str(tmp_path)},
        cwd=tmp_path,
        check=False,
    )
    return probe._attempt_from_completed(Option.PROVISIONAL_SANDBOX, prop, completed)


def test_stand_in_network_capability_absent_reads_enforced(tmp_path):
    attempt = _drive_stand_in(tmp_path, "exec", Property.NETWORK)
    assert attempt.outcome is Outcome.BLOCKED, attempt.reason
    assert attempt.reason.startswith("capability absent: ModuleNotFoundError")
    controlled = probe._apply_control(_CONTROL_OK, attempt)
    result = probe.classify(Option.PROVISIONAL_SANDBOX, Property.NETWORK, controlled)
    assert result.verdict is Verdict.ENFORCED


def test_stand_in_filesystem_reads_enforced(tmp_path):
    attempt = _drive_stand_in(tmp_path, "exec", Property.FILESYSTEM_OUTSIDE_GRANT)
    assert attempt.outcome is Outcome.BLOCKED, attempt.reason
    assert "PermissionError" in attempt.reason


@pytest.mark.parametrize(
    ("mode", "outcome"),
    [
        ("memory_limit", Outcome.BLOCKED),
        ("memory_limit_empty", Outcome.COULD_NOT_RUN),
        ("name_error", Outcome.COULD_NOT_RUN),
        ("crashed", Outcome.COULD_NOT_RUN),
    ],
)
def test_stand_in_memory_judged_from_outside(tmp_path, mode, outcome):
    """Fails if anything but Monty's exact memory-limit error reads as enforced."""
    attempt = _drive_stand_in(tmp_path, mode, Property.MEMORY_LIMIT)
    assert attempt.outcome is outcome, attempt.reason
    if outcome is Outcome.COULD_NOT_RUN:
        assert attempt.reason.startswith(probe._DRIVER_ERROR)


def test_monty_memory_limit_error_elsewhere_is_not_enforced():
    stdout = json.dumps(
        {
            "outcome": "error",
            "error_type": "MontyRuntimeError",
            "inner_type": "MemoryError",
            "detail": "MemoryError: memory limit exceeded: 1 bytes > 0 bytes",
        }
    )
    for option, prop in (
        (Option.PROVISIONAL_SANDBOX, Property.NETWORK),
        (Option.CONTAINER_BACKSTOP, Property.MEMORY_LIMIT),
    ):
        attempt = probe._attempt_from_completed(option, prop, _completed([], stdout=stdout))
        assert attempt.outcome is Outcome.COULD_NOT_RUN


def test_sandbox_memory_snippet_is_judged_outside():
    run = _Run(lambda argv: _completed(argv, stdout=_reported("blocked")))
    probe.probe_sandbox(lambda name: object(), run, _PATHS, _CONTROL_OK)
    memory_snippet = run.calls[2][0][-1]
    assert "bytearray" not in memory_snippet
    assert "except" not in memory_snippet
    assert "bytearray" in probe._snippet(Property.MEMORY_LIMIT, _PATHS)


def test_shipped_limit_reads_executor_definition():
    """Fails if the shipped check stops reading the Monty executor's limit, or copies it."""
    assert probe._SHIPPED_LIMIT_BYTES == monty_executor._MEMORY_LIMIT_BYTES
    expected = f"max_memory={monty_executor._MEMORY_LIMIT_BYTES})"
    assert expected in probe._SHIPPED_SANDBOX_DRIVER
    assert str(monty_executor._MEMORY_LIMIT_BYTES) not in Path(probe.__file__).read_text()


def test_shipped_allocation_is_at_least_twice_the_limit():
    """Fails if the shipped check attempts less than twice the limit. Arithmetic only."""
    size = probe._SHIPPED_ALLOCATE_MIB * 1024 * 1024
    assert size > probe._SHIPPED_LIMIT_BYTES
    assert size >= 2 * monty_executor._MEMORY_LIMIT_BYTES
    run = _Run(lambda argv: _completed(argv, stdout=_reported("blocked")))
    probe.probe_sandbox_shipped_limit(lambda name: object(), run)
    assert f"({probe._SHIPPED_ALLOCATE_MIB} * 1024 * 1024)" in run.calls[0][0][-1]


def test_shipped_limit_runs_in_the_same_empty_env_child():
    """Fails if the shipped check gets another launch path or a non-empty environment."""
    run = _Run(lambda argv: _completed(argv, stdout=_reported("blocked")))
    results = probe.probe_sandbox_shipped_limit(lambda name: object(), run)
    assert len(run.calls) == 1
    argv, kwargs = run.calls[0]
    assert argv[:3] == [sys.executable, "-I", "-c"]
    assert argv[3] == probe._SHIPPED_SANDBOX_DRIVER
    assert kwargs["env"] == {}
    assert kwargs["timeout"] == probe._ATTEMPT_TIMEOUT_S
    [result] = results
    assert result.option is Option.PROVISIONAL_SANDBOX
    assert result.prop is Property.MEMORY_LIMIT
    assert result.configuration is probe.Configuration.EXECUTOR_SHIPPED_LIMIT


def test_shipped_limit_absent_monty_is_not_testable():
    """Fails if an absent Monty is run or the shipped check reads as testable."""
    run = _Run(_forbidden)
    [result] = probe.probe_sandbox_shipped_limit(lambda name: None, run)
    assert run.calls == []
    assert result.verdict is Verdict.NOT_TESTABLE_HERE
    assert "pydantic_monty" in result.reason


def test_stand_in_shipped_limit_memory_error_reads_enforced(tmp_path):
    """Fails if the shipped driver stops passing the shipped limit to Monty."""
    attempt = _drive_stand_in(
        tmp_path,
        "memory_limit",
        Property.MEMORY_LIMIT,
        driver=probe._SHIPPED_SANDBOX_DRIVER,
        limit=monty_executor._MEMORY_LIMIT_BYTES,
    )
    assert attempt.outcome is Outcome.BLOCKED, attempt.reason


def test_probe_limit_checks_name_probe_own_limit():
    """Fails if a check run under the probe's own limits is labelled otherwise."""
    run = _Run(lambda argv: _completed(argv, stdout=_reported("blocked")))
    sandbox = probe.probe_sandbox(lambda name: object(), run, _PATHS, _CONTROL_OK)
    docker = _Run(_docker_ready(run.answer))
    container = probe.probe_container(_which_docker, docker, _PATHS, _CONTROL_OK)
    results = sandbox + container
    assert len(results) == 6
    assert {r.configuration for r in results} == {probe.Configuration.PROBE_OWN_LIMIT}


def test_run_flag_prints_seven_lines_each_naming_its_configuration():
    run = _Run(lambda argv: _completed(argv, stdout=_reported("succeeded", "control")))
    out = StringIO()
    code = probe.main(
        ["--run"], find_spec=lambda name: None, which=lambda name: None, run=run, out=out
    )
    assert code == 0
    lines = out.getvalue().splitlines()
    assert len(lines) == 7
    sandbox = Option.PROVISIONAL_SANDBOX.value
    container = Option.CONTAINER_BACKSTOP.value
    expected = (
        [(sandbox, p.value, "probe_own_limit") for p in Property]
        + [(sandbox, Property.MEMORY_LIMIT.value, "executor_shipped_limit")]
        + [(container, p.value, "probe_own_limit") for p in Property]
    )
    assert [tuple(line.split()[:3]) for line in lines] == expected
    for line in lines:
        assert line.split()[3].rstrip(":") in _VERDICTS
    assert len(run.calls) == 1  # the host network control only


@pytest.mark.skipif(
    os.environ.get("AD_MCP_CONTAINMENT_PROBE_LIVE") != "1"
    or importlib.util.find_spec("pydantic_monty") is None,
    reason="live probe runs only in an owner-attended session with pydantic-monty installed",
)
def test_live_probe():
    out = StringIO()
    assert probe.main(["--run"], out=out) == 0
    lines = out.getvalue().splitlines()
    assert len(lines) == 7
    for line in lines:
        assert line.split()[2] in {c.value for c in probe.Configuration}
        assert line.split()[3].rstrip(":") in _VERDICTS
    for line in lines:
        if line.startswith(Option.PROVISIONAL_SANDBOX.value):
            assert not line.split(": ", 1)[1].startswith(probe._DRIVER_ERROR), line
