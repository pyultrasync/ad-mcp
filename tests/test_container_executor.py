"""The opt-in container executor, against one shared fake runtime.

The fake stands in for the docker client: it records every argv, answers the
preflight commands from its flags, and for ``run`` starts the local interpreter
with the exact arguments the container's python would get (``-I -S -c harness``),
so the real ``_child.py`` harness serves the real wire protocol. No real
container runtime is called anywhere in this file.
"""

from __future__ import annotations

import itertools
import json
import subprocess
import sys
import threading
import time
import uuid

import pytest

from ad_mcp import catalog, cli, container_executor, contract, executor, record, runner
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway
from ad_mcp.settings import load_settings

_FAKE_CLI = "/fake/bin/docker"

_NOOP_CODE = "def run(tools, args):\n    return {'ok': True}\n"

_NOOP_OPERATION = {
    "name": "fixtures.noop",
    "version": "1.0.0",
    "entrypoint": "run",
    "code": _NOOP_CODE,
    "code_sha256": contract.code_sha256(_NOOP_CODE),
    "inputs": {"type": "object"},
    "outputs": {"type": "object"},
}

_SLEEP_CODE = "import time\n\ndef run(tools, args):\n    time.sleep(30)\n    return {}\n"


class _FakeRuntime:
    def __init__(self, cli_present=True, daemon_up=True, image_present=True):
        self.cli_present = cli_present
        self.daemon_up = daemon_up
        self.image_present = image_present
        self.calls: list[list[str]] = []
        self.popen_calls: list[tuple[list[str], dict]] = []
        self.handles: list[subprocess.Popen] = []

    def which(self, name):
        return _FAKE_CLI if self.cli_present else None

    def run_cli(self, argv, **kwargs):
        self.calls.append(list(argv))
        ok = True
        if argv[1] == "version":
            ok = self.daemon_up
        elif argv[1:3] == ["image", "inspect"]:
            ok = self.image_present
        return subprocess.CompletedProcess(argv, 0 if ok else 1, "", "")

    def popen(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.popen_calls.append((list(argv), kwargs))
        i = argv.index(container_executor._IMAGE)
        assert argv[i + 1 : i + 4] == ["env", "-i", container_executor._CONTAINER_PYTHON]
        handle = subprocess.Popen([sys.executable, *argv[i + 4 :]], **kwargs)
        self.handles.append(handle)
        return handle


@pytest.fixture
def fake_runtime(monkeypatch):
    def _install(**flags):
        fake = _FakeRuntime(**flags)
        monkeypatch.setattr(container_executor, "_which", fake.which)
        monkeypatch.setattr(container_executor, "_run_cli", fake.run_cli)
        monkeypatch.setattr(container_executor, "_popen", fake.popen)
        return fake

    return _install


_CONFINED_PAIRS = [
    ("--network", "none"),
    ("--memory", container_executor._MEMORY_LIMIT),
    ("--memory-swap", container_executor._MEMORY_LIMIT),
    ("--cpus", container_executor._CPUS),
    ("--pids-limit", container_executor._PIDS_LIMIT),
    ("--pull", "never"),
]
_FORBIDDEN_FLAGS = ("-e", "--env", "--env-file", "-v", "--volume", "--mount", "--tmpfs")


def _assert_confined(argv, popen_kwargs):
    # The pairs and --read-only must sit among the docker options, before the image.
    options = argv[: argv.index(container_executor._IMAGE)]
    pairs = list(itertools.pairwise(options))
    for pair in _CONFINED_PAIRS:
        assert pair in pairs, f"missing confinement pair {pair}"
    assert "--read-only" in options
    for token in argv:
        assert not token.startswith(_FORBIDDEN_FLAGS), token
    assert popen_kwargs["env"] == {}


def _capability() -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


def _run_task(tmp_path, operation, **kwargs):
    record_path = tmp_path / "record.jsonl"
    gateway = Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local")
    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": operation["name"], "parameters": {}},
        operation=operation,
        args={},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gateway,
        capability=_capability(),
        timeout_s=5.0,
        **kwargs,
    )
    return result, record_path


def _raise(*args, **kwargs):
    raise AssertionError("this executor must not be called")


def test_setting_defaults_off():
    """Fails if the setting turns on for anything other than exactly "1"."""
    assert load_settings({}).container_executor is False
    assert load_settings({"AD_MCP_CONTAINER_EXECUTOR": "1"}).container_executor is True
    for value in ("true", "0", ""):
        assert load_settings({"AD_MCP_CONTAINER_EXECUTOR": value}).container_executor is False


def test_default_runs_the_process_executor(tmp_path, monkeypatch):
    """Fails if run_task without the flag stops using the process executor."""
    monkeypatch.setattr(container_executor, "run", _raise)
    result, _ = _run_task(tmp_path, _NOOP_OPERATION)
    assert result == runner.RunnerResult(ok=True, value={"ok": True}, attempts=1)


def test_flag_on_selects_container_executor(tmp_path, monkeypatch):
    """Fails if use_container_executor=True stops routing to container_executor.run."""
    monkeypatch.setattr(executor, "run", _raise)
    monkeypatch.setattr(
        container_executor, "run", lambda **kwargs: ExecutionResult("ok", value={"ok": True})
    )
    result, _ = _run_task(tmp_path, _NOOP_OPERATION, use_container_executor=True)
    assert result.ok
    assert result.value == {"ok": True}


def test_cli_selects_container_executor_from_setting(tmp_path, monkeypatch, capsys):
    """Fails if cli stops passing AD_MCP_CONTAINER_EXECUTOR=1 through to run_task."""
    value = {"customer_id": "c-001", "open_amount_cents": 134999}
    monkeypatch.setenv("AD_MCP_CONTAINER_EXECUTOR", "1")
    monkeypatch.setattr(executor, "run", _raise)
    monkeypatch.setattr(
        container_executor, "run", lambda **kwargs: ExecutionResult("ok", value=value)
    )
    cli.main(["run-example", "--record", str(tmp_path / "record.jsonl")])
    assert json.loads(capsys.readouterr().out) == value


def test_model_written_code_is_refused(tmp_path, monkeypatch):
    """Fails if a generated_unreviewed operation reaches the container executor."""
    monkeypatch.setattr(container_executor, "run", _raise)
    operation = {**_NOOP_OPERATION, "trust_tier": "generated_unreviewed"}
    result, record_path = _run_task(tmp_path, operation, use_container_executor=True)
    assert not result.ok
    assert result.error_type == "model_written_code"
    refusals = [event for event in record.read(record_path) if event["kind"] == "refusal"]
    assert [event["error_type"] for event in refusals] == ["model_written_code"]


def test_every_start_is_confined(fake_runtime):
    """Fails if a round trip stops working through the harness, or the start
    command loses a confinement flag or gains an env or mount flag."""
    fake = fake_runtime()
    code = "def run(tools, args):\n    return tools.call('ledger/list_invoices', {})\n"
    result = container_executor.run(
        code, "run", {}, lambda name, call_args: {"invoices": [name]}, timeout_s=10.0
    )
    assert result.outcome == "ok", result
    assert result.value == {"invoices": ["ledger/list_invoices"]}
    [(argv, kwargs)] = fake.popen_calls
    _assert_confined(argv, kwargs)


@pytest.mark.parametrize(
    "flag", [pair[0] for pair in _CONFINED_PAIRS] + ["--read-only"], ids=lambda flag: flag
)
def test_confinement_check_fails_when_any_flag_is_removed(flag):
    """Fails if _assert_confined stops catching the removal of any one confinement flag."""
    argv = container_executor._container_argv(_FAKE_CLI, "name", "harness")
    i = argv.index(flag)
    stripped = argv[:i] + argv[i + (1 if flag == "--read-only" else 2) :]
    with pytest.raises(AssertionError):
        _assert_confined(stripped, {"env": {}})


def test_harness_travels_in_the_start_command(fake_runtime):
    """Fails if the harness stops being sent as the -c argument, or a host path leaks in."""
    fake = fake_runtime()
    container_executor.run(_NOOP_OPERATION["code"], "run", {}, _raise, timeout_s=10.0)
    [(argv, _)] = fake.popen_calls
    assert argv[argv.index("-c") + 1] == executor._CHILD_MODULE.read_text()
    assert not any(str(executor._CHILD_MODULE.parent) in token for token in argv)


def _assert_removed(fake):
    [(argv, _)] = fake.popen_calls
    name = argv[argv.index("--name") + 1]
    assert name.startswith(container_executor._NAME_PREFIX)
    assert [_FAKE_CLI, "rm", "--force", name] in fake.calls
    assert fake.handles[0].poll() is not None


def test_timeout_removes_the_named_container(fake_runtime):
    """Fails if a timed-out run stops removing its container by name or killing the client."""
    fake = fake_runtime()
    result = container_executor.run(_SLEEP_CODE, "run", {}, _raise, timeout_s=0.5)
    assert result.outcome == "timeout"
    _assert_removed(fake)


def test_cancel_removes_the_named_container(fake_runtime):
    """Fails if a cancelled run stops removing its container by name or killing the client."""
    fake = fake_runtime()
    cancel_event = threading.Event()
    timer = threading.Timer(0.3, cancel_event.set)
    timer.start()
    try:
        result = container_executor.run(
            _SLEEP_CODE, "run", {}, _raise, timeout_s=10.0, cancel_event=cancel_event
        )
    finally:
        timer.cancel()
    assert result.outcome == "cancelled"
    _assert_removed(fake)


@pytest.fixture
def no_process_executor(monkeypatch):
    monkeypatch.setattr(executor, "run", _raise)
    monkeypatch.setattr(executor, "_start_child", _raise)


def test_missing_runtime_never_falls_back(fake_runtime, no_process_executor):
    """Fails if a missing docker binary stops being a typed error, or falls back."""
    fake = fake_runtime(cli_present=False)
    result = container_executor.run(_NOOP_OPERATION["code"], "run", {}, _raise, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "container_runtime_missing"
    assert fake.popen_calls == []


def test_missing_image_never_falls_back(fake_runtime, no_process_executor):
    """Fails if a missing image stops being a typed error, or falls back."""
    fake = fake_runtime(image_present=False)
    result = container_executor.run(_NOOP_OPERATION["code"], "run", {}, _raise, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "container_image_missing"
    assert fake.popen_calls == []


def test_runtime_unavailable_is_typed(fake_runtime, no_process_executor):
    """Fails if a daemon that does not answer stops being container_runtime_unavailable."""
    fake = fake_runtime(daemon_up=False)
    result = container_executor.run(_NOOP_OPERATION["code"], "run", {}, _raise, timeout_s=5.0)
    assert result.outcome == "error"
    assert result.error_type == "container_runtime_unavailable"
    assert not any(argv[1:3] == ["image", "inspect"] for argv in fake.calls)
    assert fake.popen_calls == []
