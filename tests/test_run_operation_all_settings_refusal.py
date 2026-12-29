"""End-to-end: ``ad-mcp run-operation`` refusals with every setting switched on.

Each upstream is the existing stdio stub (tests/fixtures/stdio_upstream_stub.py, mode
serve_tools); its calls file holds one line per tools/call it received. The operation calls
alpha/fetch first, then beta/fetch. Hermetic: stdio pipes only, every path under tmp_path.
"""

import dataclasses
import json

import pytest
from test_run_operation import _argv, _events, _exit_code, _write_op
from test_run_operation_named_upstreams import (
    _ARG,
    _calls,
    _clear_pids,
    _operation,
    _repin,
    _setup,
)

from ad_mcp import discovered_admission, settings

_WRITE = {"alpha": {"tools": {"fetch": {"read_only": False}}}}
_HINT_ONLY = {"alpha": {"tools": None}}
_CASES = pytest.mark.parametrize(
    ("entries", "reason"),
    [(_WRITE, "discovered_write_tool"), (_HINT_ONLY, "discovered_read_only_by_annotation_only")],
    ids=["write", "hint_only"],
)


def _all_on(tmp_path, monkeypatch) -> None:
    on = {
        "AD_MCP_RECORD_PATH": str(tmp_path / "default.jsonl"),
        "AD_MCP_PROVENANCE_DIR": str(tmp_path / "prov"),
        "AD_MCP_CONTAINER_EXECUTOR": "1",
        "AD_MCP_MONTY_EXECUTOR": "1",
        "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED": "1",
        "AD_MCP_TOOL_LISTING_RECORD_PATH": str(tmp_path / "listing.jsonl"),
        "AD_MCP_A2A_FACE": "1",
        "AD_MCP_RETURN_SIZE_LIMIT_BYTES": "65536",
        "AD_MCP_WRITES_ENABLED": "1",
        "AD_MCP_DATA_FLOW_CHECK": "1",
        "AD_MCP_RECORD_RETENTION_DAYS": "30",
        "AD_MCP_CAPTURE_FILE": str(tmp_path / "capture.jsonl"),
    }
    for name, value in on.items():
        monkeypatch.setenv(name, value)
    for name in settings.RETIRED_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    loaded = settings.load_settings()
    for field in dataclasses.fields(settings.Settings):
        assert getattr(loaded, field.name) not in (False, None, ""), field.name


def _start(tmp_path, monkeypatch, entries):
    root = _setup(tmp_path, monkeypatch, entries)
    _all_on(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha", "beta")
    return root, tmp_path / "r.jsonl"


def _assert_no_call(root, rec) -> None:
    assert _calls(root, "alpha") == ""
    assert _calls(root, "beta") == ""
    assert _events(rec, "upstream_write_forwarded") == []


def test_model_written_file_refused_before_any_upstream_opens(tmp_path, monkeypatch, capsys):
    """Fails if, with every setting on, a model-written file opens any upstream."""
    root, rec = _start(tmp_path, monkeypatch, _WRITE)
    _clear_pids(root)
    op = _operation(
        tmp_path,
        trust_tier="generated_unreviewed",
        visibility="session:s1",
        provenance={
            **json.loads(_write_op(tmp_path).read_text())["provenance"],
            "session_id": "s1",
        },
    )
    assert _exit_code(_argv(op, rec, _ARG)) == 2
    assert "model_written" in capsys.readouterr().err
    assert not (root / "alpha" / "pid").exists()
    assert not (root / "beta" / "pid").exists()
    _assert_no_call(root, rec)


@_CASES
def test_refused_on_operator_entry(tmp_path, monkeypatch, capsys, entries, reason):
    """Fails if, with every setting on, run-operation forwards a tool not config-read-only."""
    root, rec = _start(tmp_path, monkeypatch, entries)
    assert _exit_code(_argv(_operation(tmp_path), rec, _ARG)) == 1
    assert f"ad-mcp: run-operation failed: {reason}" in capsys.readouterr().err
    _assert_no_call(root, rec)


@_CASES
def test_refused_at_call_time_on_operator_entry(tmp_path, monkeypatch, capsys, entries, reason):
    """Fails if, with pre-run screening off, the call-time gate lets the tool call through."""
    root, rec = _start(tmp_path, monkeypatch, entries)
    monkeypatch.setattr(discovered_admission, "admit_operation_tool", lambda *a, **k: None)
    assert _exit_code(_argv(_operation(tmp_path), rec, _ARG)) == 1
    assert f"ad-mcp: run-operation failed: {reason}" in capsys.readouterr().err
    attempts = [(e["outcome"], e["error_type"]) for e in _events(rec, "attempt")]
    assert attempts == [("refused", reason)]
    refusals = _events(rec, "refusal")
    assert len(refusals) == 1
    assert refusals[0]["error_type"] == reason
    assert refusals[0]["detail"]["pep"] == "operation_call_time"
    _assert_no_call(root, rec)
