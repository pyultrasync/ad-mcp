"""A run's account binding reaches the gateway only from the caller: the in-process entry's
``account_binding`` keyword or the ``--account-binding`` argument of the four running commands.

Hermetic: no network. Executors that must not run are replaced at their ``run`` attribute;
runs that must execute use the real Monty executor against the in-process synthetic tools.
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ad_mcp import (
    cli,
    container_executor,
    contract,
    demo,
    executor,
    gateway,
    monty_executor,
    record,
    runner,
)
from ad_mcp.account_scope import BindingRefusal

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
_ARG = 'customer_id="c-001"'
_EXPECTED = {"customer_id": "c-001", "open_amount_cents": 134999}
_RUNNING = ("run-example", "run-operation", "run-submitted-code", "demo")


def _operation(code: str | None = None) -> dict:
    """The example operation as a session-private primitive, mirroring
    tests/test_run_submitted_code.py::_write_submission."""
    operation = json.loads(EXAMPLE.read_text())
    operation["trust_tier"] = "primitive"
    operation["visibility"] = "session:s1"
    operation["provenance"]["session_id"] = "s1"
    if code is not None:
        operation["code"] = code
    operation["code_sha256"] = contract.code_sha256(operation["code"])
    return operation


def _write_submission(tmp_path: Path, code: str | None = None) -> Path:
    path = tmp_path / "submission.json"
    path.write_text(json.dumps(_operation(code)))
    return path


def _code(call_args: str, tool: str = "ledger/list_invoices", prelude: str = "") -> str:
    return (
        "def run(tools, args):\n"
        f"{prelude}"
        f"    result = tools.call({tool!r}, {call_args})\n"
        "    total = sum(invoice['amount_cents'] for invoice in result['invoices'])\n"
        "    return {'customer_id': args['customer_id'], 'open_amount_cents': total}\n"
    )


def _raise(*args, **kw):
    raise AssertionError("this must not run")


def _patch_non_monty_raise(monkeypatch) -> None:
    for module in (executor, container_executor):
        monkeypatch.setattr(module, "run", _raise)


@pytest.fixture
def spied(monkeypatch) -> list:
    """Every Gateway the CLI module builds, in construction order."""
    built: list = []

    class SpyGateway(gateway.Gateway):
        def __init__(self, *args, **kw) -> None:
            super().__init__(*args, **kw)
            built.append(self)

    monkeypatch.setattr(cli, "Gateway", SpyGateway)
    return built


def _of_kind(events, kind):
    return [event for event in events if event["kind"] == kind]


def _refusal_types(record_path: Path) -> list:
    return [event["error_type"] for event in _of_kind(record.read(record_path), "refusal")]


def _submit(tmp_path, operation, args, binding=None, **kw):
    if binding is not None:
        kw["account_binding"] = binding
    return cli.run_submitted_operation(
        operation,
        args,
        record_path=tmp_path / "record.jsonl",
        monty_runs_generated_unreviewed=True,
        **kw,
    )


def test_entry_binding_keyword_only_default_unbound():
    """Fails if run_submitted_operation loses the account_binding keyword, takes it
    positionally, or defaults it to anything but None (unbound)."""
    parameter = inspect.signature(cli.run_submitted_operation).parameters["account_binding"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is None


def test_entry_bound_mismatch_is_typed_refusal(tmp_path, monkeypatch, spied):
    """Fails if the entry stops passing the binding to its Gateway, or a call for another
    account is forwarded instead of refused with the typed account_mismatch reason."""
    _patch_non_monty_raise(monkeypatch)
    outcome = _submit(tmp_path, _operation(), {"customer_id": "c-001"}, "c-002")
    assert outcome.kind == "failed"
    assert outcome.reason == BindingRefusal.ACCOUNT_MISMATCH.value
    record_path = tmp_path / "record.jsonl"
    assert _refusal_types(record_path) == [BindingRefusal.ACCOUNT_MISMATCH.value]
    assert _of_kind(record.read(record_path), "tool_call") == []
    assert [g.account_binding for g in spied] == ["c-002"]


def _assert_one_empty_binding_refusal(record_path: Path) -> None:
    events = record.read(record_path)
    assert len(events) == 1
    (event,) = events
    record.validate_event(event)
    assert event["kind"] == "refusal"
    assert event["outcome"] == "refused"
    assert event["error_type"] == BindingRefusal.EMPTY_BINDING.value


def test_entry_empty_binding_refused_before_code(tmp_path, monkeypatch):
    """Fails if an empty binding reaches the runner or an executor, is refused untyped (the
    Gateway's ValueError), or writes anything to the record but one schema-valid refusal event
    of type account_binding_empty."""
    monkeypatch.setattr(runner, "run_task", _raise)
    for module in (executor, container_executor, monty_executor):
        monkeypatch.setattr(module, "run", _raise)
    outcome = _submit(tmp_path, _operation(), {"customer_id": "c-001"}, "")
    assert outcome.kind == "refused"
    assert outcome.reason == BindingRefusal.EMPTY_BINDING.value
    assert outcome.decided_before_runner is True
    _assert_one_empty_binding_refusal(tmp_path / "record.jsonl")


def test_entry_unbound_unchanged(tmp_path, monkeypatch, spied):
    """Fails if an unbound run stops completing as before, its Gateway is given a binding,
    or a binding to the run's own account changes the value."""
    _patch_non_monty_raise(monkeypatch)
    outcome = _submit(tmp_path, _operation(), {"customer_id": "c-001"})
    assert outcome.kind == "completed"
    assert outcome.value == _EXPECTED
    assert spied[-1].account_binding is None
    bound = _submit(tmp_path, _operation(), {"customer_id": "c-001"}, "c-001")
    assert bound.kind == "completed"
    assert bound.value == _EXPECTED
    assert spied[-1].account_binding == "c-001"


def test_entry_binding_not_set_by_file_inputs_or_tool_args(tmp_path, monkeypatch, spied):
    """Fails if operation code, the operation's inputs or a tool call's arguments can set,
    replace or widen the run's binding."""
    _patch_non_monty_raise(monkeypatch)
    # (a) a local variable named account_binding in the code changes nothing.
    code = _code(
        "{'customer_id': 'c-001', 'status': 'open'}", prelude="    account_binding = 'c-002'\n"
    )
    outcome = _submit(tmp_path, _operation(code), {"customer_id": "c-001"}, "c-001")
    assert outcome.kind == "completed"
    assert outcome.value == _EXPECTED
    # (b) an input named account_binding changes nothing.
    args = {"customer_id": "c-001", "account_binding": "c-002"}
    outcome = _submit(tmp_path, _operation(), args, "c-001")
    assert outcome.kind == "completed"
    assert outcome.value == _EXPECTED
    assert all(g.account_binding == "c-001" for g in spied)
    # (c) a tool argument named account_binding does not widen the binding.
    code = _code("{'customer_id': 'c-002', 'account_binding': 'c-002'}")
    outcome = _submit(tmp_path, _operation(code), {"customer_id": "c-001"}, "c-001")
    assert outcome.kind == "failed"
    assert outcome.reason == BindingRefusal.ACCOUNT_MISMATCH.value
    # (d) no tool sets the binding.
    code = _code("{'account': 'c-002'}", tool="gateway/set_account_binding")
    outcome = _submit(tmp_path, _operation(code), {"customer_id": "c-001"}, "c-001")
    assert outcome.kind == "failed"
    assert outcome.reason == BindingRefusal.TOOL_UNDECLARED.value
    assert spied
    assert all(g.account_binding == "c-001" for g in spied)


def test_binding_never_read_from_environment(tmp_path, monkeypatch, spied, capsys):
    """Fails if the binding is read from any environment variable instead of only from the
    caller's keyword or --account-binding."""
    _patch_non_monty_raise(monkeypatch)
    monkeypatch.setenv("AD_MCP_ACCOUNT_BINDING", "c-002")
    monkeypatch.setenv("ACCOUNT_BINDING", "c-002")
    monkeypatch.setenv(SWITCH, "1")
    outcome = _submit(tmp_path, _operation(), {"customer_id": "c-001"})
    assert outcome.kind == "completed"
    assert spied[-1].account_binding is None
    path = _write_submission(tmp_path)
    record_path = str(tmp_path / "cli.jsonl")
    cli.main(["run-submitted-code", str(path), "--record", record_path, "--arg", _ARG])
    assert json.loads(capsys.readouterr().out) == _EXPECTED
    assert spied[-1].account_binding is None
    cli.main(
        [
            "run-submitted-code",
            str(path),
            "--record",
            record_path,
            "--arg",
            _ARG,
            "--account-binding",
            "c-001",
        ]
    )
    assert json.loads(capsys.readouterr().out) == _EXPECTED
    assert spied[-1].account_binding == "c-001"


def test_binding_argument_on_exactly_the_running_commands():
    """Fails if --account-binding is added to a serving or non-running command, or dropped
    from one of the four commands that run operation code."""
    parser = cli._build_parser()
    (sub,) = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    with_binding = {
        name
        for name, subparser in sub.choices.items()
        if "--account-binding" in subparser._option_string_actions
    }
    assert with_binding == set(_RUNNING) == cli._BINDING_COMMANDS
    for name in ("serve-stdio", "serve-a2a"):
        assert "--account-binding" not in sub.choices[name]._option_string_actions


def test_cli_bound_mismatch_refused(tmp_path, monkeypatch, capsys):
    """Fails if --account-binding stops reaching the Gateway of run-submitted-code or
    run-example, or a mismatch stops exiting 1 with a typed account_mismatch refusal."""
    _patch_non_monty_raise(monkeypatch)
    monkeypatch.setenv(SWITCH, "1")
    path = _write_submission(tmp_path)
    record_path = tmp_path / "sub.jsonl"
    argv = ["run-submitted-code", str(path), "--record", str(record_path), "--arg", _ARG]
    with pytest.raises(SystemExit) as exc:
        cli.main([*argv, "--account-binding", "c-002"])
    assert exc.value.code == 1
    assert BindingRefusal.ACCOUNT_MISMATCH.value in capsys.readouterr().err
    assert _refusal_types(record_path) == [BindingRefusal.ACCOUNT_MISMATCH.value]

    monkeypatch.undo()
    example_record = tmp_path / "example.jsonl"
    with pytest.raises(SystemExit) as exc:
        cli.main(["run-example", "--record", str(example_record), "--account-binding", "c-002"])
    assert exc.value.code == 1
    assert _refusal_types(example_record) == [BindingRefusal.ACCOUNT_MISMATCH.value]


@pytest.mark.parametrize("command", _RUNNING)
def test_cli_empty_binding_refused_before_any_run(tmp_path, monkeypatch, capsys, command):
    """Fails if an empty --account-binding reaches a command's handler, exits other than 2,
    changes its stderr line, or leaves the record without exactly one account_binding_empty
    refusal event."""
    for name in ("_run_example", "_run_operation", "_run_submitted_code", "_demo"):
        monkeypatch.setattr(cli, name, _raise)
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    record_path = tmp_path / "record.jsonl"
    argv = {
        "run-example": ["run-example"],
        "run-operation": ["run-operation", str(tmp_path / "op.json")],
        "run-submitted-code": ["run-submitted-code", str(tmp_path / "op.json")],
        "demo": ["demo", "--store", str(tmp_path / "store")],
    }[command]
    with pytest.raises(SystemExit) as exc:
        cli.main([*argv, "--record", str(record_path), "--account-binding", ""])
    assert exc.value.code == 2
    assert capsys.readouterr().err == f"ad-mcp: {command}: {BindingRefusal.EMPTY_BINDING.value}\n"
    _assert_one_empty_binding_refusal(record_path)


def test_cli_empty_binding_run_example_uses_env_record(tmp_path, monkeypatch, capsys):
    """Fails if run-example's empty-binding refusal ignores AD_MCP_RECORD_PATH."""
    for name in ("_run_example", "_run_operation", "_run_submitted_code", "_demo"):
        monkeypatch.setattr(cli, name, _raise)
    record_path = tmp_path / "env.jsonl"
    monkeypatch.setenv("AD_MCP_RECORD_PATH", str(record_path))
    with pytest.raises(SystemExit) as exc:
        cli.main(["run-example", "--account-binding", ""])
    assert exc.value.code == 2
    expected = f"ad-mcp: run-example: {BindingRefusal.EMPTY_BINDING.value}\n"
    assert capsys.readouterr().err == expected
    _assert_one_empty_binding_refusal(record_path)


def test_cli_empty_binding_no_record_path_writes_nothing(tmp_path, monkeypatch, capsys):
    """Fails if an empty binding with no --record and no AD_MCP_RECORD_PATH writes a record."""
    for name in ("_run_example", "_run_operation", "_run_submitted_code", "_demo"):
        monkeypatch.setattr(cli, name, _raise)
    monkeypatch.setattr(record, "append", _raise)
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.main(["run-example", "--account-binding", ""])
    assert exc.value.code == 2
    expected = f"ad-mcp: run-example: {BindingRefusal.EMPTY_BINDING.value}\n"
    assert capsys.readouterr().err == expected
    assert list(tmp_path.iterdir()) == []


def test_cli_pass_through(tmp_path, monkeypatch, capsys):
    """Fails if demo or run-operation stop passing --account-binding through to the run, or
    pass anything but None when it is omitted."""
    captured: list = []

    def fake_run_demo(*args, **kw):
        captured.append(kw.get("account_binding"))
        return {}

    monkeypatch.setattr(demo, "run_demo", fake_run_demo)
    demo_argv = ["demo", "--store", str(tmp_path / "s"), "--record", str(tmp_path / "r.jsonl")]
    cli.main([*demo_argv, "--account-binding", "c-001"])
    cli.main(demo_argv)
    assert captured == ["c-001", None]

    from ad_mcp import external_config, http_transport, pin_entries

    config = SimpleNamespace(
        endpoint="http://synthetic.invalid",
        credential=SimpleNamespace(reveal=lambda: None),
        tools=(),
    )
    monkeypatch.setattr(external_config, "load", lambda: config)
    monkeypatch.setattr(
        http_transport, "open_session", lambda *a, **kw: contextlib.nullcontext(object())
    )
    monkeypatch.setattr(pin_entries, "_default_transport", lambda: None)
    passed: list = []

    def fake_run_external(*args, account_binding=None, **kw):
        passed.append(account_binding)
        return runner.RunnerResult(ok=True, value=1, attempts=1)

    monkeypatch.setattr(cli, "_run_external", fake_run_external)
    op_path = tmp_path / "op.json"
    op_path.write_text(json.dumps(_operation()))
    op_argv = ["run-operation", str(op_path), "--record", str(tmp_path / "o.jsonl")]
    cli.main([*op_argv, "--arg", _ARG, "--account-binding", "c-001"])
    cli.main([*op_argv, "--arg", _ARG])
    assert passed == ["c-001", None]
    capsys.readouterr()


def test_cli_unbound_unchanged(tmp_path, monkeypatch, spied, capsys):
    """Fails if run-submitted-code without --account-binding stops printing the expected
    value or builds a bound Gateway."""
    _patch_non_monty_raise(monkeypatch)
    monkeypatch.setenv(SWITCH, "1")
    path = _write_submission(tmp_path)
    cli.main(
        ["run-submitted-code", str(path), "--record", str(tmp_path / "r.jsonl"), "--arg", _ARG]
    )
    assert json.loads(capsys.readouterr().out) == _EXPECTED
    assert [g.account_binding for g in spied] == [None]
