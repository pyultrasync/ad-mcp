"""``ad-mcp run-operation`` records one value-free ``result`` event for each failure before
the runner starts, and none for a refusal before a session opens.

Hermetic: ``http_transport.open_session`` is faked, so no session, socket or ASGI app is used.
Synthetic values only.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

import pytest

from ad_mcp import contract, external_config, http_transport, pin_entries, record
from ad_mcp.cli import main

_REPO = Path(__file__).resolve().parents[1]
_EXAMPLE = _REPO / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
_TOKEN_ENV = "SYN_EARLY_TOKEN"
IN_SENTINEL = "in-sentinel-early-7a41"
OPEN_SENTINEL = "open-kind-sentinel-3c9a"
LIST_SENTINEL = "list-kind-sentinel-91fe"
_ARG = f'--arg=customer_id="{IN_SENTINEL}"'

_PINNED = {
    "contract": (2, "ad-mcp: run-operation: contract_invalid: SCHEMA_INVALID\n"),
    "open": (1, f"ad-mcp: run-operation: transport_failed: {OPEN_SENTINEL}\n"),
    "list": (1, f"ad-mcp: run-operation: transport_failed: {LIST_SENTINEL}\n"),
}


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
    monkeypatch.setenv(_TOKEN_ENV, "synthetic-early-token")
    monkeypatch.setattr(pin_entries, "_default_transport", lambda: object())
    return config_path


class _ListFails:
    def list_tools(self) -> Any:
        raise http_transport.HttpTransportError(LIST_SENTINEL)


class _ListsNothing:
    def list_tools(self) -> tuple:
        return ()


def _fake_session(monkeypatch, mode: str) -> list[str]:
    reached: list[str] = []

    @contextlib.contextmanager
    def open_session(*args: Any, **kwargs: Any):
        reached.append(mode)
        if mode == "open":
            raise http_transport.HttpTransportError(OPEN_SENTINEL)
        yield _ListFails() if mode == "list" else _ListsNothing()

    monkeypatch.setattr(http_transport, "open_session", open_session)
    return reached


def _example() -> dict[str, Any]:
    return json.loads(_EXAMPLE.read_text())


def _write_op(tmp_path: Path, operation: dict[str, Any]) -> Path:
    path = tmp_path / "op.json"
    path.write_text(json.dumps(operation))
    return path


def _run(capsys, argv: list[str]) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as exc_info:
        main(argv)
    captured = capsys.readouterr()
    return exc_info.value.code, captured.out, captured.err


def _argv(op_path: Path, record_path: Path, *args: str) -> list[str]:
    return ["run-operation", str(op_path), "--record", str(record_path), *args]


def _case_operation(case: str) -> dict[str, Any]:
    operation = _example()
    if case == "contract":
        del operation["provenance"]
    return operation


def _only_event(record_path: Path) -> dict[str, Any]:
    events = record.read(record_path)
    assert len(events) == 1
    raw = record_path.read_bytes()
    for sentinel in (IN_SENTINEL, OPEN_SENTINEL, LIST_SENTINEL):
        assert sentinel.encode() not in raw
    event = events[0]
    assert (event["kind"], event["outcome"]) == ("result", "error")
    assert (event["task_id"], event["caller"]) == ("cli-task", "local")
    return event


def test_contract_failure_without_provenance_records_unknown_refs(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch, "contract")
    record_path = tmp_path / "record.jsonl"
    op_path = _write_op(tmp_path, _case_operation("contract"))
    code, out, err = _run(capsys, _argv(op_path, record_path, _ARG))
    assert (code, err, out) == (2, "ad-mcp: run-operation: contract_invalid: SCHEMA_INVALID\n", "")
    event = _only_event(record_path)
    assert event["error_type"] == "contract_invalid"
    assert event["detail"] == {"code": "SCHEMA_INVALID"}
    assert event["session_id"] == event["provenance_ref"] == "unknown"
    assert event["intent_key"] is None
    assert event["operation"] is None


def test_contract_code_hash_mismatch_records_code_only(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch, "contract")
    record_path = tmp_path / "record.jsonl"
    operation = _example()
    operation["code_sha256"] = "0" * 64
    code, _, err = _run(capsys, _argv(_write_op(tmp_path, operation), record_path, _ARG))
    assert (code, err) == (2, "ad-mcp: run-operation: contract_invalid: CODE_HASH_MISMATCH\n")
    event = _only_event(record_path)
    assert event["error_type"] == "contract_invalid"
    assert event["detail"] == {"code": "CODE_HASH_MISMATCH"}
    assert event["session_id"] == operation["provenance"]["session_id"]
    assert event["provenance_ref"] == operation["provenance"]["author_ref"]
    assert contract.code_sha256(operation["code"]).encode() not in record_path.read_bytes()


@pytest.mark.parametrize(
    ("mode", "error_type"), [("open", "session_open_failed"), ("list", "tool_listing_failed")]
)
def test_transport_failure_records_one_value_free_event(
    monkeypatch, tmp_path, capsys, mode, error_type
):
    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch, mode)
    record_path = tmp_path / "record.jsonl"
    op_path = _write_op(tmp_path, _example())
    code, _, err = _run(capsys, _argv(op_path, record_path, _ARG))
    assert (code, err) == _PINNED[mode]
    event = _only_event(record_path)
    assert event["error_type"] == error_type
    assert event["detail"] == {}


@pytest.mark.parametrize("case", ["contract", "open", "list"])
def test_unwritable_record_adds_one_line_before_the_failure(monkeypatch, tmp_path, capsys, case):
    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch, case)
    record_dir = tmp_path / "record-dir"
    record_dir.mkdir()
    op_path = _write_op(tmp_path, _case_operation(case))
    code, _, err = _run(capsys, _argv(op_path, record_dir, _ARG))
    expected_code, failure_line = _PINNED[case]
    lines = err.splitlines()
    assert code == expected_code
    assert len(lines) == 2
    assert lines[0].startswith("ad-mcp: run-operation: record_write_failed: ")
    assert lines[1] == failure_line.rstrip("\n")
    assert list(record_dir.iterdir()) == []


def _model_written() -> dict[str, Any]:
    operation = _example()
    operation.update(trust_tier="generated_unreviewed", visibility="session:s1")
    operation["provenance"] = {**operation["provenance"], "session_id": "s1"}
    return operation


def _refusal_setup(case: str, monkeypatch, tmp_path: Path) -> tuple[Path, list[str]]:
    """Return the operation path and the extra argv for one zero-event refusal case."""
    config_path = _configure(monkeypatch, tmp_path)
    op_path = tmp_path / "op.json"
    args = [_ARG]
    if case == "not_configured":
        monkeypatch.delenv(external_config.CONFIG_ENV)
    elif case == "invalid_config":
        config_path.write_text("{not json")
    if case == "inside_repository":
        op_path = _EXAMPLE
    elif case == "unreadable":
        op_path = tmp_path / "absent.json"
    elif case == "not_json":
        op_path.write_text("{not json")
    elif case == "not_an_object":
        op_path.write_text("[1]")
    elif case == "model_written":
        _write_op(tmp_path, _model_written())
    elif case == "not_read_only":
        _write_op(tmp_path, {**_example(), "effect_class": "external_effect"})
    else:
        _write_op(tmp_path, _example())
    if case == "malformed_argument":
        args = ["--arg", "novalue"]
    elif case == "argument_not_json":
        args = ["--arg=k=notjson"]
    elif case == "duplicate_argument":
        args = ["--arg=k=1", "--arg=k=2"]
    return op_path, args


@pytest.mark.parametrize(
    "case",
    [
        "not_configured",
        "invalid_config",
        "inside_repository",
        "unreadable",
        "not_json",
        "not_an_object",
        "model_written",
        "not_read_only",
        "malformed_argument",
        "argument_not_json",
        "duplicate_argument",
    ],
)
def test_refusal_before_a_session_records_nothing(monkeypatch, tmp_path, capsys, case):
    op_path, args = _refusal_setup(case, monkeypatch, tmp_path)
    reached = _fake_session(monkeypatch, "open")
    record_path = tmp_path / "record.jsonl"
    code, _, err = _run(capsys, _argv(op_path, record_path, *args))
    assert code == 2
    assert not record_path.exists()
    assert reached == []
    assert err.startswith("ad-mcp: run-operation: ")
