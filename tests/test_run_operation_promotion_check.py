"""``ad-mcp run-operation`` refuses a promoted_reviewed operation with no matching promotion
event on every run; the retired ``AD_MCP_RUN_OPERATION_CHECKS_PROMOTION_EVENTS`` has no effect.

Hermetic: ``http_transport.open_session`` is faked, so no session, socket or ASGI app is used.
Synthetic values only.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

import pytest
from dotenv import dotenv_values
from reviewed_signing import promote_reviewed

from ad_mcp import external_config, http_transport, pin_entries, record, runner, store
from ad_mcp.cli import main

_REPO = Path(__file__).resolve().parents[1]
_EXAMPLE = _REPO / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
_TEMPLATE = _REPO / ".env.example"
_TOKEN_ENV = "SYN_PROMO_TOKEN"
_KEY = "AD_MCP_RUN_OPERATION_CHECKS_PROMOTION_EVENTS"
_ARG = '--arg=customer_id="c-001"'
_VALUE = {"customer_id": "c-001", "open_amount_cents": 134999}


def _configure(monkeypatch, tmp_path: Path) -> Path:
    config = {
        "endpoint": "http://127.0.0.1:8000/mcp",
        "tools": {"lookup": {"read_only": True}},
        "error_marker": "SYNTHETIC_ERROR",
        "credential": {"env": _TOKEN_ENV},
    }
    config_path = tmp_path / "external-server.json"
    config_path.write_text(json.dumps(config))
    monkeypatch.setenv(external_config.CONFIG_ENV, str(config_path))
    monkeypatch.setenv(_TOKEN_ENV, "synthetic-promo-token")
    monkeypatch.setattr(pin_entries, "_default_transport", lambda: object())
    return config_path


class _ListsNothing:
    def list_tools(self) -> tuple:
        return ()

    def call(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no external tool call is expected")


def _fake_session(monkeypatch) -> None:
    @contextlib.contextmanager
    def open_session(*args: Any, **kwargs: Any):
        yield _ListsNothing()

    monkeypatch.setattr(http_transport, "open_session", open_session)


def _reviewed() -> dict[str, Any]:
    operation = json.loads(_EXAMPLE.read_text())
    operation["trust_tier"] = "promoted_reviewed"
    return operation


def _set_switch(monkeypatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv(_KEY, raising=False)
    else:
        monkeypatch.setenv(_KEY, value)


def _write_op(tmp_path: Path, operation: dict[str, Any]) -> Path:
    path = tmp_path / "op.json"
    path.write_text(json.dumps(operation))
    return path


def _run_op_argv(op_path: Path, record_path: Path) -> list[str]:
    return ["run-operation", str(op_path), "--record", str(record_path), _ARG]


def _promote(tmp_path: Path, record_path: Path) -> dict[str, Any]:
    operation = json.loads(_EXAMPLE.read_text())
    promote_reviewed(tmp_path / "store", record_path, operation, key_dir=tmp_path)
    return operation


def _result_outcomes(record_path: Path) -> list[str]:
    return [e["outcome"] for e in record.read(record_path) if e["kind"] == "result"]


@pytest.mark.parametrize("value", [None, "0", "1", "true"])
def test_refuses_promoted_reviewed_without_promotion_event_whatever_the_variable(
    monkeypatch, tmp_path, capsys, value
):
    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch)
    _set_switch(monkeypatch, value)
    ran: list[str] = []

    def run_task(*args: Any, **kwargs: Any) -> Any:
        ran.append("run_task")
        raise AssertionError("run_task must not be reached")

    monkeypatch.setattr(runner, "run_task", run_task)
    record_path = tmp_path / "record.jsonl"
    op_path = _write_op(tmp_path, _reviewed())
    with pytest.raises(SystemExit) as exc_info:
        main(_run_op_argv(op_path, record_path))
    captured = capsys.readouterr()
    assert exc_info.value.code == 2
    assert captured.out == ""
    assert captured.err == (
        "ad-mcp: run-operation: contract_invalid: PROMOTED_REVIEWED_REQUIRES_PROMOTION_EVENT\n"
    )
    events = record.read(record_path)
    assert len(events) == 1
    (event,) = events
    assert (event["kind"], event["outcome"], event["error_type"]) == (
        "result",
        "error",
        "contract_invalid",
    )
    assert event["detail"] == {"code": "PROMOTED_REVIEWED_REQUIRES_PROMOTION_EVENT"}
    assert [e for e in events if e["kind"] in ("attempt", "tool_call")] == []
    assert ran == []


@pytest.mark.parametrize("value", [None, "1"])
def test_promote_without_event_succeeds_whatever_the_setting(monkeypatch, tmp_path, value):
    _set_switch(monkeypatch, value)
    record_path = tmp_path / "record.jsonl"
    operation = _promote(tmp_path, record_path)
    events = record.read(record_path)
    assert len(events) == 1
    (event,) = events
    assert event["kind"] == "promotion"
    assert event["detail"]["to_trust_tier"] == "promoted_reviewed"
    assert event["operation"] == {
        "name": operation["name"],
        "version": operation["version"],
        "code_sha256": operation["code_sha256"],
    }


def test_accepts_promoted_operation_with_matching_event(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    operation = _promote(tmp_path, record_path)
    capsys.readouterr()
    promoted = store.get(tmp_path / "store", operation["name"], operation["version"], "s1")
    op_path = _write_op(tmp_path, promoted)
    assert main(_run_op_argv(op_path, record_path)) is None
    assert json.loads(capsys.readouterr().out) == _VALUE
    assert _result_outcomes(record_path) == ["ok"]


def test_template_no_longer_carries_the_switch():
    assert _KEY not in _TEMPLATE.read_text()
    assert _KEY not in dotenv_values(_TEMPLATE)
