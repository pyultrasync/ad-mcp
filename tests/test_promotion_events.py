"""``promotion_events``: the one place a promotion event is looked up, the promotion ledger.

Hermetic: tests/conftest.py puts the ledger under ``tmp_path / "home"``, and
``http_transport.open_session`` is faked, so no session, socket or ASGI app is used.
Synthetic values only.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

import pytest
from reviewed_signing import promote_reviewed, signed_approval

from ad_mcp import (
    catalog,
    external_config,
    http_transport,
    pin_entries,
    promotion,
    promotion_events,
    record,
    store,
)
from ad_mcp.cli import main

_REPO = Path(__file__).resolve().parents[1]
_EXAMPLE = _REPO / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
_TOKEN_ENV = "SYN_PROMO_EVENTS_TOKEN"
_ARG = '--arg=customer_id="c-001"'
_VALUE = {"customer_id": "c-001", "open_amount_cents": 134999}
_REASON = "PROMOTED_REVIEWED_REQUIRES_PROMOTION_EVENT"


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
    monkeypatch.setenv(_TOKEN_ENV, "synthetic-promo-events-token")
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


def _event(op: dict[str, Any], **override: str) -> dict[str, Any]:
    identity = {k: op[k] for k in ("name", "version", "code_sha256")}
    identity.update(override)
    return record.make_event(
        kind="promotion",
        session_id="s1",
        task_id=f"promote:{op['name']}@{op['version']}",
        caller="local",
        provenance_ref=op["provenance"]["author_ref"],
        operation=identity,
        outcome="ok",
        detail={
            "from_visibility": "session:s1",
            "to_visibility": "promoted",
            "owner": "team-ledger",
            "previous_owner": op["owner"],
            "from_trust_tier": "primitive",
            "to_trust_tier": "promoted_reviewed",
        },
    )


def _promotions(path: Path) -> list[dict[str, Any]]:
    return [e for e in record.read(path) if e["kind"] == "promotion"]


def test_ledger_path_is_the_stated_location(tmp_path):
    expected = tmp_path / "home" / "ad-mcp-records" / "promotions" / "record.jsonl"
    assert promotion_events.ledger_path() == expected
    assert "ad-mcp-records/promotions/record.jsonl" in promotion_events.__doc__


def test_reviewed_without_event_gets_existing_reason():
    assert promotion_events.lookup(_reviewed()) == (_REASON, 0)
    assert promotion_events.REFUSAL_REASON == _REASON


def test_event_naming_other_code_hash_is_refused():
    op = _reviewed()
    promotion_events.append(_event(op, code_sha256="f" * 64))
    assert promotion_events.lookup(op) == (_REASON, 0)


def test_event_naming_exact_hash_is_accepted():
    op = _reviewed()
    promotion_events.append(_event(op))
    assert promotion_events.lookup(op) == (None, 0)


def test_run_named_record_is_ignored(monkeypatch, tmp_path, capsys):
    op = _reviewed()
    record.append(tmp_path / "run.jsonl", _event(op))
    assert promotion_events.lookup(op) == (_REASON, 0)

    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch)
    promotion_events.append(_event(op))
    op_path = _write_op(tmp_path, op)
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    for record_path in (empty, tmp_path / "absent.jsonl"):
        assert main(_run_op_argv(op_path, record_path)) is None
        assert json.loads(capsys.readouterr().out) == _VALUE


@pytest.mark.parametrize("tier", ["primitive", "generated_unreviewed"])
def test_below_reviewed_tier_not_refused(tier):
    op = {**_reviewed(), "trust_tier": tier}
    assert promotion_events.lookup(op) == (None, 0)


def test_pending_event_counts():
    op = _reviewed()
    assert promotion_events.lookup(op, pending=[_event(op)]) == (None, 0)


@pytest.mark.parametrize("to_tier", [None, "primitive", "generated_unreviewed"])
def test_event_without_reviewed_to_tier_is_refused(to_tier):
    op = _reviewed()
    event = _event(op)
    if to_tier is None:
        del event["detail"]["to_trust_tier"]
    else:
        event["detail"]["to_trust_tier"] = to_tier
    promotion_events.append(event)
    assert promotion_events.lookup(op) == (_REASON, 0)


@pytest.mark.parametrize("tier", ["primitive", "generated_unreviewed"])
def test_below_reviewed_tier_unchanged_by_primitive_event(tier):
    op = {**_reviewed(), "trust_tier": tier}
    event = _event(op)
    del event["detail"]["to_trust_tier"]
    promotion_events.append(event)
    assert promotion_events.lookup(op) == (None, 0)


def _promote_direct(store_root: Path, record_path: Path) -> dict[str, Any]:
    return promote_reviewed(
        store_root, record_path, json.loads(_EXAMPLE.read_text()), key_dir=store_root.parent
    )


def test_promote_writes_ledger_and_record_once_each(tmp_path):
    ledger = promotion_events.ledger_path()
    record_path = tmp_path / "record.jsonl"
    _promote_direct(tmp_path / "store-a", record_path)
    assert len(_promotions(ledger)) == 1
    assert len(_promotions(record_path)) == 1

    ledger.write_text("")
    _promote_direct(tmp_path / "store-b", ledger)
    assert len(_promotions(ledger)) == 1


def test_ledger_write_failure_restores_store(monkeypatch, tmp_path):
    def fail(event: dict[str, Any]) -> None:
        raise OSError("synthetic ledger failure")

    monkeypatch.setattr(promotion_events, "append", fail)
    op = {**json.loads(_EXAMPLE.read_text()), "visibility": "session:s1"}
    store_root = tmp_path / "store"
    store.put(store_root, op)
    approval, public_key = signed_approval(op, tmp_path)
    before = store.read_stored_bytes(store_root, op["name"], op["version"])
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(promotion.PromotionRefused) as exc_info:
        promotion.promote(
            store_root,
            record_path,
            op["name"],
            op["version"],
            session_id="s1",
            owner="team-ledger",
            catalog=catalog.build_catalog(),
            approval=approval,
            public_key=public_key,
        )
    assert exc_info.value.code == "RECORD_WRITE_FAILED"
    assert store.read_stored_bytes(store_root, op["name"], op["version"]) == before
    assert not record_path.exists()


def test_promote_then_run_operation_accepted(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch)
    operation = _promote(tmp_path, tmp_path / "record-a.jsonl")
    capsys.readouterr()
    promoted = store.get(tmp_path / "store", operation["name"], operation["version"], "s1")
    op_path = _write_op(tmp_path, promoted)
    assert main(_run_op_argv(op_path, tmp_path / "record-b.jsonl")) is None
    assert json.loads(capsys.readouterr().out) == _VALUE


def test_primitive_promotion_rewritten_to_reviewed_is_refused(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    _fake_session(monkeypatch)
    op = {**json.loads(_EXAMPLE.read_text()), "visibility": "session:s1"}
    store_root = tmp_path / "store"
    store.put(store_root, op)
    event = promotion.promote(
        store_root,
        tmp_path / "record-a.jsonl",
        op["name"],
        op["version"],
        session_id="s1",
        owner="team-ledger",
        catalog=catalog.build_catalog(),
    )
    assert "to_trust_tier" not in event["detail"]
    promoted = store.get(store_root, op["name"], op["version"], "s1")
    assert promoted["trust_tier"] == "primitive"
    rewritten = {**promoted, "trust_tier": "promoted_reviewed"}
    op_path = _write_op(tmp_path, rewritten)
    capsys.readouterr()
    record_path = tmp_path / "record-b.jsonl"
    with pytest.raises(SystemExit) as exc_info:
        main(_run_op_argv(op_path, record_path))
    captured = capsys.readouterr()
    assert exc_info.value.code == 2
    assert captured.out == ""
    assert captured.err == f"ad-mcp: run-operation: contract_invalid: {_REASON}\n"
    (result,) = [e for e in record.read(record_path) if e["kind"] == "result"]
    assert result["detail"] == {"code": _REASON}
    assert [e for e in record.read(record_path) if e["kind"] in ("attempt", "tool_call")] == []


def test_signed_helper_promotes_to_reviewed_with_tier_in_event(tmp_path):
    event = _promote_direct(tmp_path / "store", tmp_path / "record.jsonl")
    assert event["detail"]["to_trust_tier"] == "promoted_reviewed"
    op = json.loads(_EXAMPLE.read_text())
    stored = store.get(tmp_path / "store", op["name"], op["version"], "s1")
    assert stored["trust_tier"] == "promoted_reviewed"
    assert promotion_events.lookup(stored) == (None, 0)
    assert (tmp_path / "operator-key" / "approval.pub").is_file()
