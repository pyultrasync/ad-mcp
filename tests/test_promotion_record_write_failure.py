"""A failed promotion-event write leaves the stored file byte-identical and fails cleanly."""

import json
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, promotion, record, store

EXAMPLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)


def _put_example(root: Path) -> dict:
    operation = json.loads(EXAMPLE_PATH.read_text())
    operation["visibility"] = "session:s1"
    store.put(root, operation)
    return operation


def _failing_append(path, event):
    raise OSError("injected record write failure")


def _argv(root: Path, record_path: Path, op: dict) -> list[str]:
    return [
        "promote-operation",
        "--store",
        str(root),
        "--record",
        str(record_path),
        "--session",
        "s1",
        "--name",
        op["name"],
        "--version",
        op["version"],
        "--owner",
        "team-ledger",
    ]


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in root.iterdir()}


def test_cli_failed_event_write_restores_store_then_retry_succeeds(tmp_path, monkeypatch, capsys):
    """Fails if a failed event write leaves the store promoted or escapes as a traceback."""
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    root = tmp_path / "store"
    record_path = tmp_path / "record.jsonl"
    op = _put_example(root)
    before = _snapshot(root)
    argv = _argv(root, record_path, op)

    with monkeypatch.context() as m:
        m.setattr(record, "append", _failing_append)
        with pytest.raises(SystemExit) as excinfo:
            cli.main(argv)
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert _snapshot(root) == before
    lines = err.strip().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("ad-mcp: promotion refused: RECORD_WRITE_FAILED")
    assert "Traceback" not in err
    assert not record_path.exists()

    cli.main(argv)
    assert json.loads(capsys.readouterr().out)["kind"] == "promotion"
    assert store.get(root, op["name"], op["version"], "other")["visibility"] == "promoted"
    events = record.read(record_path)
    assert len(events) == 1
    (event,) = events
    assert event["kind"] == "promotion"
    assert event["operation"]["name"] == op["name"]
    assert event["operation"]["version"] == op["version"]


def test_promote_failed_event_write_raises_typed_refusal(tmp_path, monkeypatch):
    """Fails if a failed event write stops raising RECORD_WRITE_FAILED or changes the store."""
    root = tmp_path / "store"
    record_path = tmp_path / "record.jsonl"
    op = _put_example(root)
    before = _snapshot(root)
    monkeypatch.setattr(record, "append", _failing_append)

    with pytest.raises(promotion.PromotionRefused) as info:
        promotion.promote(
            root,
            record_path,
            op["name"],
            op["version"],
            session_id="s1",
            owner="team-ledger",
            catalog=catalog.build_catalog(),
        )
    assert info.value.code == "RECORD_WRITE_FAILED"
    assert isinstance(info.value.__cause__, OSError)
    assert _snapshot(root) == before
