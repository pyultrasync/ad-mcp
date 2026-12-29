"""A retired setting name set when the gateway reads settings refuses the tool call, typed.

Hermetic: no network. The submitted-run tests use the real Monty executor against the
in-process synthetic tools; the gateway tests use a spy backend. Each run refuses with
``retired_setting``, records exactly one refusal event per execution and never forwards
the call, even when the operation code catches the refusal and retries.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, contract, gateway, record, settings
from ad_mcp.account_scope import ResponseRefusal
from ad_mcp.gateway import Gateway, Refused, capability_for

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
_ARGS = {"customer_id": "c-001"}
_TOOL = "ledger/list_invoices"
_TOOL_ARGS = {"customer_id": "c-001", "status": "open"}
_BACKEND_RESULT = {"invoices": []}
_REASON = gateway.SettingsRefusal.RETIRED_SETTING.value

_SWALLOWING_CODE = (
    "def run(tools, args):\n"
    "    customer_id = args[\"customer_id\"]\n"
    "    request = {\"customer_id\": customer_id, \"status\": \"open\"}\n"
    "    try:\n"
    "        tools.call(\"ledger/list_invoices\", request)\n"
    "    except Exception:\n"
    "        try:\n"
    "            tools.call(\"ledger/list_invoices\", request)\n"
    "        except Exception:\n"
    "            pass\n"
    "    return {\"customer_id\": customer_id, \"open_amount_cents\": 0}\n"
)


def _operation(code: str | None = None) -> dict:
    operation = json.loads(EXAMPLE.read_text())
    operation["trust_tier"] = "primitive"
    operation["visibility"] = "session:s1"
    operation["provenance"]["session_id"] = "s1"
    if code is not None:
        operation["code"] = code
    operation["code_sha256"] = contract.code_sha256(operation["code"])
    return operation


def _of_kind(events, kind):
    return [event for event in events if event["kind"] == kind]


def _gateway(path: Path, calls: list) -> Gateway:
    def _backend(name, args):
        calls.append((name, args))
        return dict(_BACKEND_RESULT)

    return Gateway(catalog.build_catalog(), path, "s1", "t1", "local", tool_backend=_backend)


@pytest.mark.parametrize("name", settings.RETIRED_SETTINGS)
def test_a_retired_name_refuses_the_submitted_run(tmp_path, monkeypatch, name):
    """Fails if a retired name set during a submitted run does not refuse its tool call with
    one typed retired_setting refusal event, or if the call is forwarded."""
    monkeypatch.setenv(name, "1")
    record_path = tmp_path / "r.jsonl"
    outcome = cli.run_submitted_operation(
        _operation(),
        dict(_ARGS),
        record_path=record_path,
        monty_runs_generated_unreviewed=True,
    )
    assert outcome.kind == "failed"
    assert outcome.reason == _REASON
    events = record.read(record_path)
    refusals = _of_kind(events, "refusal")
    assert len(refusals) == 1
    assert refusals[0]["error_type"] == _REASON
    assert refusals[0]["detail"]["setting"] == name
    assert _of_kind(events, "tool_call") == []
    assert _of_kind(events, "result")[-1]["error_type"] == _REASON


def test_operation_code_cannot_swallow_the_refusal(tmp_path, monkeypatch):
    """Fails if operation code that catches the refusal and retries completes the run, or if
    the retry records a second refusal event or forwards a call."""
    monkeypatch.setenv(settings.RETIRED_SETTINGS[0], "1")
    record_path = tmp_path / "r.jsonl"
    outcome = cli.run_submitted_operation(
        _operation(_SWALLOWING_CODE),
        dict(_ARGS),
        record_path=record_path,
        monty_runs_generated_unreviewed=True,
    )
    assert outcome.kind != "completed"
    assert outcome.reason == _REASON
    events = record.read(record_path)
    assert len(_of_kind(events, "refusal")) == 1
    assert _of_kind(events, "tool_call") == []


def test_gateway_records_one_refusal_per_execution(tmp_path, monkeypatch):
    """Fails if a retired name does not refuse every call with an unchained typed Refused, if
    the backend is reached, or if more than one refusal event is recorded per execution."""
    monkeypatch.setenv(settings.RETIRED_SETTINGS[0], "1")
    path = tmp_path / "r.jsonl"
    calls: list = []
    gate = _gateway(path, calls)
    operation = _operation()
    capability = capability_for(operation, 30)
    for _ in range(2):
        try:
            gate.call(capability, _TOOL, dict(_TOOL_ARGS))
        except Refused as refused:
            assert refused.reason == _REASON
            assert not isinstance(refused, ValueError)
            assert not isinstance(refused, settings.RetiredSettingError)
            assert refused.__cause__ is None
        else:
            raise AssertionError("the call was not refused")
    assert calls == []
    assert len(_of_kind(record.read(path), "refusal")) == 1
    second = capability_for(operation, 30)
    assert second.execution_id != capability.execution_id
    try:
        gate.call(second, _TOOL, dict(_TOOL_ARGS))
    except Refused as refused:
        assert refused.reason == _REASON
    else:
        raise AssertionError("the call was not refused")
    assert calls == []
    assert len(_of_kind(record.read(path), "refusal")) == 2


def test_unset_retired_names_leave_the_call_unchanged(tmp_path, monkeypatch):
    """Fails if, with no retired name set, the call is refused or does not return the
    backend's result."""
    for name in settings.RETIRED_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "r.jsonl"
    calls: list = []
    gate = _gateway(path, calls)
    result = gate.call(capability_for(_operation(), 30), _TOOL, dict(_TOOL_ARGS))
    assert result == _BACKEND_RESULT
    assert len(calls) == 1
    assert _of_kind(record.read(path), "refusal") == []


def test_the_new_reason_is_not_a_response_refusal():
    """Fails if the retired-setting reason was added to ResponseRefusal."""
    assert len(ResponseRefusal) == 2
    assert _REASON not in {member.value for member in ResponseRefusal}
