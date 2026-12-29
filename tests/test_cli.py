"""The ad-mcp command line entry point."""

import json
from pathlib import Path

import pytest

from ad_mcp import cli, record, store

EXAMPLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)


def test_main_with_no_arguments_raises_systemexit_not_another_exception(monkeypatch, capsys):
    """Fails if a missing command stops exiting cleanly with status 2."""
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        cli.main([])
    assert excinfo.value.code == 2
    assert "ad-mcp" in capsys.readouterr().err


def test_run_example_with_no_record_setting_raises_systemexit_two(monkeypatch, capsys):
    """Fails if a missing AD_MCP_RECORD_PATH stops being reported instead of crashing."""
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["run-example"])
    assert excinfo.value.code == 2
    assert "AD_MCP_RECORD_PATH" in capsys.readouterr().err


def test_run_example_writes_a_record_file_and_prints_the_result(tmp_path, capsys):
    """Fails if run-example stops writing its execution record or printing valid JSON."""
    record_path = tmp_path / "record.jsonl"
    cli.main(["run-example", "--record", str(record_path)])
    out = capsys.readouterr().out
    value = json.loads(out)
    assert value == {"customer_id": "c-001", "open_amount_cents": 134999}
    assert record_path.exists()
    lines = record_path.read_text().strip().splitlines()
    assert len(lines) >= 2  # at least demand and result


def _put(root: Path, name: str, summary: str, visibility: str) -> None:
    operation = json.loads(EXAMPLE_PATH.read_text())
    operation.update(name=name, version="1.0.0", summary=summary, visibility=visibility)
    store.put(root, operation)


def _seed_store(root: Path) -> None:
    _put(root, "invoices.sum", "Sum open invoices.", "promoted")
    _put(root, "customers.lookup", "Find a customer.", "session:me")
    _put(root, "secret.op", "Hidden invoices report.", "session:other")


def test_list_operations_prints_what_store_find_returns(tmp_path, monkeypatch, capsys):
    """Fails if list-operations stops printing store.find's result or shows a hidden operation."""
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    _seed_store(tmp_path)
    cli.main(["list-operations", "--store", str(tmp_path), "--session", "me"])
    printed = json.loads(capsys.readouterr().out)
    assert printed == store.find(tmp_path, "me")
    assert [e["name"] for e in printed] == ["customers.lookup", "invoices.sum"]


def test_list_operations_word_filters_the_output(tmp_path, monkeypatch, capsys):
    """Fails if list-operations stops passing --word through to store.find."""
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    _seed_store(tmp_path)
    cli.main(["list-operations", "--store", str(tmp_path), "--session", "me", "--word", "INVOICE"])
    printed = json.loads(capsys.readouterr().out)
    assert [e["name"] for e in printed] == ["invoices.sum"]


def test_list_operations_rejects_name_and_word_together(tmp_path, monkeypatch):
    """Fails if list-operations accepts --name and --word at once."""
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    argv = ["list-operations", "--store", str(tmp_path), "--session", "me"]
    with pytest.raises(SystemExit) as excinfo:
        cli.main([*argv, "--name", "invoices.sum", "--word", "sum"])
    assert excinfo.value.code == 2


def test_list_operations_empty_word_exits_two_with_a_message(tmp_path, monkeypatch, capsys):
    """Fails if an empty --word stops exiting with status 2 and an ad-mcp error line."""
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["list-operations", "--store", str(tmp_path), "--session", "me", "--word", ""])
    assert excinfo.value.code == 2
    assert "ad-mcp" in capsys.readouterr().err


def test_list_operations_without_store_exits_two(monkeypatch):
    """Fails if list-operations stops requiring --store."""
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["list-operations", "--session", "me"])
    assert excinfo.value.code == 2


PROMOTE_NAME = "invoices.sum_open_amount_by_customer"


def _promote_argv(root: Path, record_path: Path) -> list[str]:
    return [
        "promote-operation",
        "--store",
        str(root),
        "--record",
        str(record_path),
        "--session",
        "s1",
        "--name",
        PROMOTE_NAME,
        "--version",
        "1.0.0",
    ]


def test_promote_operation_promotes_and_prints_the_event(tmp_path, monkeypatch, capsys):
    """Fails if promote-operation stops promoting, recording one event and printing it."""
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    root = tmp_path / "store"
    record_path = tmp_path / "record.jsonl"
    _put(root, PROMOTE_NAME, "Sum open invoices.", "session:s1")
    cli.main([*_promote_argv(root, record_path), "--owner", "team-ledger"])
    printed = json.loads(capsys.readouterr().out)
    assert printed["kind"] == "promotion"
    assert len(record.read(record_path)) == 1
    assert store.get(root, PROMOTE_NAME, "1.0.0", "other")["visibility"] == "promoted"


def test_promote_operation_refusal_exits_one_and_writes_nothing(tmp_path, monkeypatch, capsys):
    """Fails if a refused promotion stops exiting 1 with an ad-mcp error or writes a record."""
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    root = tmp_path / "store"
    record_path = tmp_path / "record.jsonl"
    _put(root, PROMOTE_NAME, "Sum open invoices.", "promoted")
    with pytest.raises(SystemExit) as excinfo:
        cli.main([*_promote_argv(root, record_path), "--owner", "team-ledger"])
    assert excinfo.value.code == 1
    assert "ad-mcp" in capsys.readouterr().err
    assert not record_path.exists()


def test_promote_operation_without_owner_exits_two(tmp_path, monkeypatch):
    """Fails if promote-operation stops requiring --owner."""
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(_promote_argv(tmp_path / "store", tmp_path / "record.jsonl"))
    assert excinfo.value.code == 2


def _help_output(argv: list[str], monkeypatch, capsys) -> str:
    """The real help output of argv, wide enough that argparse wraps nothing."""
    monkeypatch.setenv("COLUMNS", "2000")
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code == 0
    return capsys.readouterr().out


def test_serve_stdio_help_names_synthetic_and_upstream_tools(monkeypatch, capsys):
    """Fails if either help text of serve-stdio stops naming the configured upstreams, the
    setting that selects them or the kept-program tools, or returns to synthetic tools only."""
    listing = _help_output(["--help"], monkeypatch, capsys)
    (in_list,) = [x for x in listing.splitlines() if x.split()[:1] == ["serve-stdio"]]
    own = _help_output(["serve-stdio", "--help"], monkeypatch, capsys)
    (allow,) = [x for x in own.splitlines() if x.split()[:1] == ["--allow"]]
    for text in (in_list, own):
        assert "with AD_MCP_EXTERNAL_SERVER_CONFIG unset, the synthetic ledger tools" in text
        assert text.count("kept-program search and describe tools") == 2
        assert "with it set, only the configured upstreams' admitted tools" in text
        assert "write tools only while AD_MCP_WRITES_ENABLED is on" in text
        assert "run_kept_program when an upstream is declared allowed for code runs" in text
        assert "serve the synthetic tools over MCP stdio" not in text
    assert "not used when AD_MCP_EXTERNAL_SERVER_CONFIG is set" in allow
