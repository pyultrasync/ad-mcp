"""``ad-mcp run-operation``'s promotion-event check skips promotion ledger lines the parser refuses and
counts them on stderr; every other reader of the record stays strict.

Hermetic: ``http_transport.open_session`` is faked, so no session, socket or ASGI app is used.
Synthetic values only.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

import pytest
from reviewed_signing import promote_reviewed

from ad_mcp import external_config, http_transport, pin_entries, promotion_events, record, store
from ad_mcp.cli import main

_REPO = Path(__file__).resolve().parents[1]
_EXAMPLE = _REPO / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
_TOKEN_ENV = "SYN_DAMAGED_TOKEN"
_ARG = '--arg=customer_id="c-001"'
_VALUE = {"customer_id": "c-001", "open_amount_cents": 134999}
_FORMS = {"torn": ValueError, "big_int": ValueError, "deep_nesting": RecursionError}
_REFUSED_ERR = (
    "ad-mcp: run-operation: record_lines_damaged: 1\n"
    "ad-mcp: run-operation: contract_invalid: PROMOTED_REVIEWED_REQUIRES_PROMOTION_EVENT\n"
)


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
    monkeypatch.setenv(_TOKEN_ENV, "synthetic-damaged-token")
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


def _good_event() -> str:
    event = record.make_event(
        kind="demand",
        session_id="s-syn",
        task_id="t-syn",
        caller="local",
        provenance_ref="p-syn",
        intent_key={"family": "f", "parameters": {}},
    )
    return json.dumps(event, sort_keys=True)


def _damage(line: str, form: str) -> str:
    if form == "torn":
        return line[: len(line) // 2]
    if form == "big_int":
        return line[:-1] + ', "x": ' + "9" * 5000 + "}"
    if form == "deep_nesting":
        return line[:-1] + ', "x": ' + "[" * 100_000 + "]" * 100_000 + "}"
    raise AssertionError(f"unknown damage form: {form}")


def _append_raw(path: Path, text: str) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(text + "\n")


def _damaged_record(record_path: Path, form: str) -> None:
    record_path.parent.mkdir(parents=True, exist_ok=True)
    good = _good_event()
    for line in (good, _damage(good, form), good):
        _append_raw(record_path, line)


@pytest.mark.parametrize("form", list(_FORMS))
def test_damaged_line_between_good_events_is_counted_and_missing_event_refused(
    monkeypatch, tmp_path, capsys, form
):
    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    _damaged_record(promotion_events.ledger_path(), form)
    op_path = _write_op(tmp_path, _reviewed())
    with pytest.raises(SystemExit) as exc_info:
        main(_run_op_argv(op_path, record_path))
    captured = capsys.readouterr()
    assert exc_info.value.code == 2
    assert captured.out == ""
    assert captured.err == _REFUSED_ERR
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("form", list(_FORMS))
def test_promotion_event_only_on_damaged_line_is_refused_as_missing(
    monkeypatch, tmp_path, capsys, form
):
    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch)
    scratch_path = tmp_path / "scratch.jsonl"
    operation = _promote(tmp_path, scratch_path)
    capsys.readouterr()
    ledger = promotion_events.ledger_path()
    promotion_line = ledger.read_text().splitlines()[0]
    damaged_line = _damage(promotion_line, form)
    record_path = tmp_path / "record.jsonl"
    good = _good_event()
    ledger.write_text("")
    for line in (good, damaged_line, good):
        _append_raw(ledger, line)
    promoted = store.get(tmp_path / "store", operation["name"], operation["version"], "s1")
    op_path = _write_op(tmp_path, promoted)
    with pytest.raises(SystemExit) as exc_info:
        main(_run_op_argv(op_path, record_path))
    captured = capsys.readouterr()
    assert exc_info.value.code == 2
    assert captured.out == ""
    assert captured.err == _REFUSED_ERR
    assert "Traceback" not in captured.err
    assert damaged_line in ledger.read_text()


@pytest.mark.parametrize("form", list(_FORMS))
def test_promotion_event_on_good_line_is_not_refused(monkeypatch, tmp_path, capsys, form):
    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch)
    record_path = tmp_path / "record.jsonl"
    operation = _promote(tmp_path, record_path)
    capsys.readouterr()
    good = _good_event()
    _append_raw(promotion_events.ledger_path(), _damage(good, form))
    _append_raw(promotion_events.ledger_path(), good)
    promoted = store.get(tmp_path / "store", operation["name"], operation["version"], "s1")
    op_path = _write_op(tmp_path, promoted)
    assert main(_run_op_argv(op_path, record_path)) is None
    captured = capsys.readouterr()
    assert json.loads(captured.out) == _VALUE
    assert captured.err == "ad-mcp: run-operation: record_lines_damaged: 1\n"


@pytest.mark.parametrize("form", list(_FORMS))
def test_strict_reader_still_fails_on_damaged_record(tmp_path, form):
    record_path = tmp_path / "record.jsonl"
    _damaged_record(record_path, form)
    with pytest.raises(_FORMS[form]):
        record.read(record_path)
