"""The demo command's runs carry the one data-flow switch ``AD_MCP_DATA_FLOW_CHECK``.

``ad-mcp demo`` reads the setting once and hands it unchanged to every ``runner.run_task``
call of the demo; with it on, a foreign distinctive value admitted under an account
binding is refused at an exit, and with it off the same response is withheld as before.

Hermetic: every value here is invented, no network is used and nothing sleeps. The stdio
session, the gateway's attributions and the executors are replaced by monkeypatch, except
in the last test, which runs the real synthetic stdio server as a child process.
"""

from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

import pytest

from ad_mcp import (
    account_scope,
    cli,
    container_executor,
    demo,
    gateway,
    monty_executor,
    record,
    runner,
    stdio_transport,
)
from ad_mcp.account_scope import FieldClass, ResponseAttribution
from ad_mcp.executor import ExecutionResult

_KEY = "AD_MCP_DATA_FLOW_CHECK"
_REASON = "data_flow_exit_foreign_value"
_MARKER = "Foreign Harbor Traders Ltd"
_TASK_IDS = {"demo-run-c-001", "demo-run-c-002", "demo-refusal"}


def _argv(tmp_path, binding):
    argv = ["demo", "--store", str(tmp_path / "store"), "--record", str(tmp_path / "record.jsonl")]
    if binding is not None:
        argv += ["--account-binding", binding]
    return argv


def _no_tool_call(name, args):
    raise AssertionError("no tool call is expected here")


def _refusal_types(events) -> list:
    return [e["error_type"] for e in events if e["kind"] == "refusal"]


@pytest.mark.parametrize(
    ("env_value", "binding", "expected"),
    [
        ("1", "c-001", True),
        ("1", None, True),
        ("true", "c-001", False),
        (None, "c-001", False),
    ],
)
def test_setting_reaches_every_demo_run(
    tmp_path, monkeypatch, capsys, env_value, binding, expected
):
    monkeypatch.setattr(
        stdio_transport,
        "open_session",
        lambda pins, server_record: contextlib.nullcontext(SimpleNamespace(call=_no_tool_call)),
    )
    calls: list[dict] = []

    def spy(**kwargs):
        calls.append(kwargs)
        if kwargs["task_id"] == "demo-refusal":
            return runner.RunnerResult(ok=False, error_type="tool_not_in_capability")
        return runner.RunnerResult(ok=True, value={})

    monkeypatch.setattr(runner, "run_task", spy)
    if env_value is None:
        monkeypatch.delenv(_KEY, raising=False)
    else:
        monkeypatch.setenv(_KEY, env_value)
    case_dir = tmp_path / "case"
    case_dir.mkdir()

    cli.main(_argv(case_dir, binding))

    expected_ids = _TASK_IDS if binding is None else {f"demo-run-{binding}", "demo-refusal"}
    assert len(calls) == len(expected_ids)
    assert {kw["task_id"] for kw in calls} == expected_ids
    if binding is not None:
        assert all(kw["args"] == {"customer_id": binding} for kw in calls)
    for kw in calls:
        assert kw["data_flow_check"] is expected
        assert kw["gateway"].account_binding == binding
    capsys.readouterr()


class _DeclaredGateway(gateway.Gateway):
    """Declares the customer row's ``name`` distinctive, so the row is fully declared."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs["response_attributions"] = {
            "ledger/get_customer": ResponseAttribution(
                "customer",
                False,
                "customer_id",
                field_classes=(("name", FieldClass.DISTINCTIVE),),
            ),
            "ledger/list_invoices": account_scope.RESPONSE_ATTRIBUTIONS["ledger/list_invoices"],
        }
        super().__init__(*args, **kwargs)


def _forbidden_executor(**_kwargs):
    raise AssertionError("the demo never runs on the container executor")


def _fake_monty(**kw):
    try:
        resp = kw["tool_caller"]("ledger/get_customer", {"customer_id": "c-001"})
        reason = None
    except gateway.Refused as r:
        resp = None
        reason = r.reason
    return ExecutionResult(
        "ok",
        value={
            "customer_id": "c-001",
            "name": resp["customer"]["name"] if resp else None,
            "open_amount_cents": 0,
        },
        tool_refusal_reason=reason,
    )


def _foreign_setup(monkeypatch) -> None:
    foreign = {"customer": {"customer_id": "c-999", "name": _MARKER}}
    monkeypatch.setattr(
        stdio_transport,
        "open_session",
        lambda pins, server_record: contextlib.nullcontext(
            SimpleNamespace(call=lambda name, args: foreign)
        ),
    )
    monkeypatch.setattr(demo, "Gateway", _DeclaredGateway)
    # executor.run stays real: run_demo's contract.validate checks the operation's
    # examples with it, before any run; the demo's runs themselves go to Monty.
    monkeypatch.setattr(container_executor, "run", _forbidden_executor)
    monkeypatch.setattr(monty_executor, "run", _fake_monty)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)


def _run_foreign(tmp_path, data_flow_check):
    rec = tmp_path / "rec.jsonl"
    with pytest.raises(demo.DemoFailed) as exc:
        demo.run_demo(
            tmp_path / "store",
            rec,
            tmp_path / "server_rec.jsonl",
            account_binding="c-001",
            data_flow_check=data_flow_check,
        )
    return exc, record.read(rec)


def test_foreign_distinctive_value_refused_at_an_exit(tmp_path, monkeypatch):
    assert len(_MARKER) >= account_scope.MIN_DISTINCTIVE_CHARS
    _foreign_setup(monkeypatch)

    exc, events = _run_foreign(tmp_path, True)

    assert exc.value.task_id == "demo-run-c-001"
    assert exc.value.error_type == _REASON
    assert _REASON in _refusal_types(events)
    assert _MARKER not in json.dumps(events)
    for event in events:
        record.validate_event(event)


def test_check_off_foreign_value_never_reaches_the_exit_check(tmp_path, monkeypatch):
    _foreign_setup(monkeypatch)

    exc, events = _run_foreign(tmp_path / "off", False)

    assert exc.value.task_id == "demo-run-c-001"
    assert exc.value.error_type == gateway.WITHHELD_REASON
    assert gateway.WITHHELD_REASON == "response_withheld"
    assert _REASON not in _refusal_types(events)
    assert _MARKER not in json.dumps(events)


def test_unbound_setting_on_demo_unchanged_over_stdio(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(_KEY, "1")

    cli.main(_argv(tmp_path, None))

    out = json.loads(capsys.readouterr().out)
    assert out["runs"] == [
        {
            "task_id": "demo-run-c-001",
            "value": {
                "customer_id": "c-001",
                "name": "Blue Harbor Traders",
                "open_amount_cents": 134999,
            },
        },
        {
            "task_id": "demo-run-c-002",
            "value": {
                "customer_id": "c-002",
                "name": "Northfield Supply Co",
                "open_amount_cents": 250000,
            },
        },
    ]
    assert out["refusal"] == {"task_id": "demo-refusal", "reason": "tool_not_in_capability"}
    refusals = _refusal_types(record.read(tmp_path / "record.jsonl"))
    assert refusals == ["tool_not_in_capability"]
    assert not [r for r in refusals if r.startswith("data_flow")]
