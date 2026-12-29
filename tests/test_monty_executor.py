"""The opt-in Monty executor, against one shared stand-in for the pydantic_monty package.

The stand-in mimics only the Monty 1.2.0 surface the executor uses: ``Monty()`` as a
context manager, ``checkout(limits=)``, ``feed_run(code, inputs=, external_lookup=)``,
``ResourceLimits`` and the ``MontyError`` family. ``feed_run`` runs the snippet with this
interpreter, so the executor's own snippet, prelude and host tool function are exercised
as written. The executor itself is never faked, and no real Monty is called in this file.
"""

from __future__ import annotations

import ast
import json
import threading
import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    cli,
    container_executor,
    contract,
    executor,
    monty_executor,
    record,
    runner,
)
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway, Refused
from ad_mcp.settings import load_settings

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

_TOOL_CODE = "def run(tools, args):\n    return tools.call('ledger/list_invoices', {})\n"


class _FakeMonty:
    """One stand-in for the pydantic_monty module, with its call counters."""

    class MontyError(Exception):
        def __init__(self, inner: BaseException) -> None:
            super().__init__(f"{type(inner).__name__}: {inner}")
            self._inner = inner

        def exception(self) -> BaseException:
            return self._inner

    class MontyRuntimeError(MontyError):
        def traceback(self) -> list:
            return []

    class MontySyntaxError(MontyError):
        def traceback(self) -> list:
            return []

    class MontyCrashedError(MontyError):
        def __init__(self, inner: BaseException, timed_out: bool = False) -> None:
            super().__init__(inner)
            self.timed_out = timed_out

    ResourceLimits = dict

    def __init__(self) -> None:
        self.feed_times_out = False
        self.monty_kwargs: list[dict] = []
        self.checkout_kwargs: list[dict] = []
        self.pool_enter = self.pool_exit = 0
        self.session_enter = self.session_exit = 0

    def Monty(self, **kwargs):  # mirrors the real class name
        self.monty_kwargs.append(kwargs)
        return _Pool(self)


class _Pool:
    def __init__(self, fake: _FakeMonty) -> None:
        self.fake = fake

    def __enter__(self):
        self.fake.pool_enter += 1
        return self

    def __exit__(self, *exc_info):
        self.fake.pool_exit += 1
        return False

    def checkout(self, **kwargs):
        self.fake.checkout_kwargs.append(kwargs)
        return _Session(self.fake)


class _Session:
    def __init__(self, fake: _FakeMonty) -> None:
        self.fake = fake

    def __enter__(self):
        self.fake.session_enter += 1
        return self

    def __exit__(self, *exc_info):
        self.fake.session_exit += 1
        return False

    def feed_run(self, code, *, inputs=None, external_lookup=None):
        fake = self.fake
        if fake.feed_times_out:
            raise fake.MontyRuntimeError(TimeoutError("feed time limit exceeded"))
        tree = ast.parse(code)
        *body, last = tree.body
        namespace = {**(external_lookup or {}), **(inputs or {})}
        try:
            module = ast.Module(body=body, type_ignores=[])
            exec(compile(module, "<monty>", "exec"), namespace)  # noqa: S102 test code only
            return eval(compile(ast.Expression(body=last.value), "<monty>", "eval"), namespace)
        except Exception as error:  # noqa: BLE001 Monty wraps any error of the code
            raise fake.MontyRuntimeError(error) from None


@pytest.fixture
def fake_monty(monkeypatch):
    fake = _FakeMonty()
    monkeypatch.setattr(monty_executor, "_import_monty", lambda: fake)
    return fake


@pytest.fixture
def missing_monty(monkeypatch):
    def _missing():
        raise ImportError("No module named 'pydantic_monty'", name="pydantic_monty")

    monkeypatch.setattr(monty_executor, "_import_monty", _missing)


def _capability(allowed_tools=None) -> Capability:
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools=allowed_tools or {},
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
    assert load_settings({}).monty_executor is False
    assert load_settings({"AD_MCP_MONTY_EXECUTOR": "1"}).monty_executor is True
    for value in ("true", "0", ""):
        assert load_settings({"AD_MCP_MONTY_EXECUTOR": value}).monty_executor is False


def test_setting_off_selection_is_unchanged(tmp_path, monkeypatch):
    """Fails if run_task without the Monty flag stops choosing the executor it chose before."""
    monkeypatch.setattr(monty_executor, "run", _raise)
    result, _ = _run_task(tmp_path, _NOOP_OPERATION)
    assert result == runner.RunnerResult(ok=True, value={"ok": True}, attempts=1)
    monkeypatch.setattr(
        container_executor, "run", lambda **kwargs: ExecutionResult("ok", value={"c": True})
    )
    result, _ = _run_task(tmp_path, _NOOP_OPERATION, use_container_executor=True)
    assert result.value == {"c": True}


def test_flag_on_selects_monty_executor(tmp_path, monkeypatch, fake_monty):
    """Fails if use_monty_executor=True stops routing to monty_executor.run."""
    monkeypatch.setattr(executor, "run", _raise)
    monkeypatch.setattr(container_executor, "run", _raise)
    result, _ = _run_task(tmp_path, _NOOP_OPERATION, use_monty_executor=True)
    assert result == runner.RunnerResult(ok=True, value={"ok": True}, attempts=1)
    assert fake_monty.session_enter == 1


def test_cli_runs_worked_example_through_monty(tmp_path, monkeypatch, capsys, fake_monty):
    """Fails if cli stops passing AD_MCP_MONTY_EXECUTOR=1 through, or the tool call stops
    reaching the real gateway through the sandbox-side proxy."""
    monkeypatch.setenv("AD_MCP_MONTY_EXECUTOR", "1")
    monkeypatch.delenv("AD_MCP_CONTAINER_EXECUTOR", raising=False)
    monkeypatch.setattr(executor, "run", _raise)
    monkeypatch.setattr(container_executor, "run", _raise)
    record_path = tmp_path / "record.jsonl"
    cli.main(["run-example", "--record", str(record_path)])
    assert json.loads(capsys.readouterr().out) == {
        "customer_id": "c-001",
        "open_amount_cents": 134999,
    }
    kinds = [event["kind"] for event in record.read(record_path)]
    assert "tool_call" in kinds


def test_refused_tool_call_is_surfaced(tmp_path, fake_monty):
    """Fails if a refusal the operation's code caught stops forcing the attempt to refused,
    or stops carrying Refused.reason out as tool_refusal_reason."""
    code = (
        "def run(tools, args):\n"
        "    try:\n"
        "        tools.call('ledger/list_invoices', {})\n"
        "    except PermissionError:\n"
        "        pass\n"
        "    return {}\n"
    )
    operation = {**_NOOP_OPERATION, "code": code, "code_sha256": contract.code_sha256(code)}
    result, record_path = _run_task(tmp_path, operation, use_monty_executor=True)
    assert not result.ok
    assert result.error_type == "tool_not_in_capability"
    refusals = [event for event in record.read(record_path) if event["kind"] == "refusal"]
    assert [event["error_type"] for event in refusals] == ["tool_not_in_capability"]

    def _refuse(name, call_args):
        raise Refused("r")

    direct = monty_executor.run(operation["code"], "run", {}, _refuse, timeout_s=5.0)
    assert direct.outcome == "ok"
    assert direct.tool_refusal_reason == "r"


def test_timeout_stops_and_cleans_up(fake_monty):
    """Fails if a feed timeout stops being outcome timeout, the pool or session stops being
    closed, or the feed duration limit stops being the run's timeout."""
    fake_monty.feed_times_out = True
    result = monty_executor.run(_NOOP_OPERATION["code"], "run", {}, _raise, timeout_s=3.0)
    assert result.outcome == "timeout"
    assert result.error_type == "timeout"
    assert (fake_monty.pool_enter, fake_monty.pool_exit) == (1, 1)
    assert (fake_monty.session_enter, fake_monty.session_exit) == (1, 1)
    [checkout] = fake_monty.checkout_kwargs
    assert checkout["limits"]["max_feed_duration_secs"] == 3.0
    assert checkout["limits"]["max_memory"] == monty_executor._MEMORY_LIMIT_BYTES


def test_deadline_at_tool_call_is_timeout(fake_monty):
    """Fails if a tool call past the deadline stops being refused as a timeout before the
    tool is reached."""
    result = monty_executor.run(_TOOL_CODE, "run", {}, _raise, timeout_s=0.0)
    assert result.outcome == "timeout"
    assert fake_monty.pool_enter == fake_monty.pool_exit == 1
    assert fake_monty.session_enter == fake_monty.session_exit == 1


def test_cancel_before_start(fake_monty):
    """Fails if a cancel_event set before the run stops short-circuiting it."""
    cancel_event = threading.Event()
    cancel_event.set()
    result = monty_executor.run(
        _NOOP_OPERATION["code"], "run", {}, _raise, timeout_s=5.0, cancel_event=cancel_event
    )
    assert result.outcome == "cancelled"
    assert fake_monty.monty_kwargs == []


def test_model_written_code_is_refused(tmp_path, monkeypatch):
    """Fails if a generated_unreviewed operation reaches the Monty executor."""
    monkeypatch.setattr(monty_executor, "run", _raise)
    operation = {**_NOOP_OPERATION, "trust_tier": "generated_unreviewed"}
    result, record_path = _run_task(tmp_path, operation, use_monty_executor=True)
    assert not result.ok
    assert result.error_type == "model_written_code"
    refusals = [event for event in record.read(record_path) if event["kind"] == "refusal"]
    assert [event["error_type"] for event in refusals] == ["model_written_code"]


def test_missing_monty_is_one_reason_and_no_fallback(tmp_path, monkeypatch, missing_monty):
    """Fails if a missing pydantic_monty stops being a typed monty_missing error, or falls
    back to another executor."""
    monkeypatch.setattr(executor, "run", _raise)
    monkeypatch.setattr(executor, "_start_child", _raise)
    monkeypatch.setattr(container_executor, "run", _raise)
    result, _ = _run_task(tmp_path, _NOOP_OPERATION, use_monty_executor=True)
    assert not result.ok
    assert result.error_type == "monty_missing"
    direct = monty_executor.run(_NOOP_OPERATION["code"], "run", {}, _raise, timeout_s=5.0)
    assert direct.outcome == "error"
    assert direct.error_type == "monty_missing"
    assert direct.error_message == monty_executor._MISSING_MESSAGE
    assert "pydantic_monty" in direct.error_message


def test_invalid_entrypoint_never_reaches_monty(fake_monty):
    """Fails if an entrypoint that is not an identifier is put into the snippet."""
    result = monty_executor.run(_NOOP_OPERATION["code"], "run()\nx", {}, _raise, timeout_s=5.0)
    assert result.error_type == "invalid_entrypoint"
    assert fake_monty.monty_kwargs == []


def test_both_settings_on_is_one_conflict_refusal(tmp_path, monkeypatch):
    """Fails if both executors on stops being one executor_conflict refusal with no attempt."""
    monkeypatch.setattr(executor, "run", _raise)
    monkeypatch.setattr(container_executor, "run", _raise)
    monkeypatch.setattr(monty_executor, "run", _raise)
    result, record_path = _run_task(
        tmp_path, _NOOP_OPERATION, use_container_executor=True, use_monty_executor=True
    )
    assert result == runner.RunnerResult(ok=False, error_type="executor_conflict", attempts=0)
    events = record.read(record_path)
    assert [event["kind"] for event in events] == ["demand", "refusal", "result"]
    [refusal] = [event for event in events if event["kind"] == "refusal"]
    assert refusal["error_type"] == "executor_conflict"
    assert "AD_MCP_CONTAINER_EXECUTOR" in refusal["detail"]["error"]
    assert "AD_MCP_MONTY_EXECUTOR" in refusal["detail"]["error"]


def test_cli_reports_conflict(tmp_path, monkeypatch, capsys):
    """Fails if cli stops reporting both settings on as executor_conflict."""
    monkeypatch.setenv("AD_MCP_CONTAINER_EXECUTOR", "1")
    monkeypatch.setenv("AD_MCP_MONTY_EXECUTOR", "1")
    monkeypatch.setattr(executor, "run", _raise)
    monkeypatch.setattr(container_executor, "run", _raise)
    monkeypatch.setattr(monty_executor, "run", _raise)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["run-example", "--record", str(tmp_path / "record.jsonl")])
    assert excinfo.value.code == 1
    assert "executor_conflict" in capsys.readouterr().err


def test_monty_import_is_lazy():
    """Fails if monty_executor imports pydantic_monty at module level, which would break
    collection in an environment without pydantic_monty."""
    source = Path(monty_executor.__file__).read_text()
    for node in ast.parse(source).body:
        if isinstance(node, ast.Import):
            assert not any(alias.name.startswith("pydantic_monty") for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("pydantic_monty")


_SWALLOWING_CODE = (
    "def run(tools, args):\n"
    "    try:\n"
    "        return tools.call('ledger/list_invoices', {})\n"
    "    except Exception:\n"
    "        return {'found': False}\n"
)


def test_deadline_caught_by_the_code_is_still_timeout(fake_monty):
    """Fails if code that catches the deadline stop at a tool call turns the run into ok."""
    result = monty_executor.run(_SWALLOWING_CODE, "run", {}, _raise, timeout_s=0.0)
    assert result.outcome == "timeout"
    assert result.error_type == "timeout"
    assert result.value is None


class _CancelAfterChecks(threading.Event):
    """A cancel event that reads clear for its first ``clear_checks`` checks, then set."""

    def __init__(self, clear_checks: int):
        super().__init__()
        self.clear_checks = clear_checks
        self.checks = 0

    def is_set(self) -> bool:
        self.checks += 1
        return self.checks > self.clear_checks


def test_cancel_caught_by_the_code_is_still_cancelled(fake_monty):
    """Fails if code that catches the cancel stop at a tool call turns the run into ok."""
    cancel_event = _CancelAfterChecks(1)
    result = monty_executor.run(
        _SWALLOWING_CODE, "run", {}, _raise, timeout_s=5.0, cancel_event=cancel_event
    )
    assert cancel_event.checks == 2
    assert result.outcome == "cancelled"
    assert result.value is None


def test_first_stop_observed_wins(fake_monty):
    """Fails if a later stop seen after the code caught the first one overwrites the outcome."""
    code = (
        "def run(tools, args):\n"
        "    for _ in range(2):\n"
        "        try:\n"
        "            tools.call('ledger/list_invoices', {})\n"
        "        except Exception:\n"
        "            pass\n"
        "    return {'found': False}\n"
    )
    # Clear at the pre-start check and the first tool call, set at the second tool call.
    cancel_event = _CancelAfterChecks(2)
    result = monty_executor.run(code, "run", {}, _raise, timeout_s=0.0, cancel_event=cancel_event)
    assert cancel_event.checks == 3
    assert result.outcome == "timeout"
    assert result.value is None
