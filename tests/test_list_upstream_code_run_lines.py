"""ad-mcp list-upstream-tools: the code-run lines per upstream and the closing code-run lines.

Hermetic: stdio spawns only ``sys.executable`` on the one stdio stub, and every path is under
tmp_path. The lines go to stderr, never stdout, and never change the exit status.
"""

import json
from pathlib import Path

import pytest
from test_list_upstream_tools import _SCHEMA, _write_config

from ad_mcp import cli, external_config, list_upstream_tools, upstream_code_run_gate
from ad_mcp.gateway import ModelCodeRefusal

PREFIX = "ad-mcp: list-upstream-tools: code_runs_"
SETUP = (Path(__file__).resolve().parents[1] / "docs" / "SETUP.md").read_text(encoding="utf-8")
EXPECTED = [
    "ad-mcp: list-upstream-tools: code_runs_declared: alpha: allowed",
    "ad-mcp: list-upstream-tools: code_runs_admissible: alpha: run-attended-code",
    (
        "ad-mcp: list-upstream-tools: code_runs_refused: alpha: other_entries: "
        "model_code_upstream_joined"
    ),
    "ad-mcp: list-upstream-tools: code_runs_declared: beta: not_declared",
    (
        "ad-mcp: list-upstream-tools: code_runs_refused: beta: run-attended-code: "
        "code_run_upstream_not_declared"
    ),
    (
        "ad-mcp: list-upstream-tools: code_runs_refused: beta: other_entries: "
        "model_code_upstream_joined"
    ),
    (
        "ad-mcp: list-upstream-tools: code_runs_checked: declaration derived_list "
        "operator_read_only pin_match writes_judged_off cross_run_call_bound call_limit=50 "
        "value_free_record"
    ),
    "ad-mcp: list-upstream-tools: code_runs_still_refused: write delete publish",
    (
        "ad-mcp: list-upstream-tools: code_runs_unchecked: containment_gate_recorded "
        "read_only_declaration_true server_identity sandbox_os_bound"
    ),
]


@pytest.fixture(autouse=True)
def _no_pin_path(monkeypatch):
    monkeypatch.delenv("AD_MCP_TOOL_PIN_PATH", raising=False)


def _configure(tmp_path, monkeypatch, mode: dict | None = None):
    path = _write_config(
        tmp_path,
        {
            "alpha": ({"lookup": _SCHEMA}, {"lookup": True}),
            "beta": ({"fetch": _SCHEMA}, {"fetch": True}),
        },
        mode,
    )
    data = json.loads(path.read_text())
    data["servers"]["alpha"]["code_runs_allowed"] = True
    path.write_text(json.dumps(data))
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv("SYN_LIST_TOKEN", "synthetic-token")
    return path


def _code_run_lines(stderr: str) -> list[str]:
    return [ln for ln in stderr.splitlines() if ln.startswith(PREFIX)]


def test_code_run_lines_exact(tmp_path, monkeypatch):
    """Fails if a line is missing, wrongly worded or out of upstream-name order."""
    _configure(tmp_path, monkeypatch)
    specs = external_config.load_upstreams()
    assert list_upstream_tools.code_run_lines(specs) == EXPECTED


def test_cli_listing_shows_both_lines_per_upstream(tmp_path, monkeypatch, capsys):
    """Fails if the listing omits a code-run line, prints one to stdout or exits nonzero."""
    _configure(tmp_path, monkeypatch)
    capsys.readouterr()
    cli.main(["list-upstream-tools"])
    captured = capsys.readouterr()
    assert _code_run_lines(captured.err) == EXPECTED
    assert [ln.split()[0:2] for ln in captured.out.splitlines()] == [
        ["alpha", "lookup"],
        ["beta", "fetch"],
    ]


def test_failing_upstream_still_gets_lines(tmp_path, monkeypatch, capsys):
    """Fails if an upstream that fails to connect loses its code-run lines or the exit changes."""
    _configure(tmp_path, monkeypatch, {"beta": ["exit_before_init"]})
    capsys.readouterr()
    with pytest.raises(SystemExit) as caught:
        cli.main(["list-upstream-tools"])
    assert caught.value.code == 1
    assert _code_run_lines(capsys.readouterr().err) == EXPECTED


def test_unconfigured_prints_no_code_run_lines(monkeypatch, capsys):
    """Fails if an unconfigured listing prints a code-run line or its exit status changes."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    capsys.readouterr()
    with pytest.raises(SystemExit) as caught:
        cli.main(["list-upstream-tools"])
    assert caught.value.code == 2
    assert _code_run_lines(capsys.readouterr().err) == []


def test_lines_read_gate_constants():
    """Fails if the listing hard-codes a value the gate or the runner owns."""
    limit = upstream_code_run_gate.CALL_LIMIT
    assert EXPECTED[6].endswith(f"call_limit={limit} value_free_record")
    not_declared = upstream_code_run_gate.GateRefusal.UPSTREAM_NOT_DECLARED.value
    assert EXPECTED[4].endswith(not_declared)
    joined = ModelCodeRefusal.UPSTREAM_JOINED.value
    assert all(EXPECTED[i].endswith(joined) for i in (2, 5))


def test_setup_doc_quotes_every_line():
    """Fails if docs/SETUP.md does not quote each code-run line word for word."""
    text = " ".join(SETUP.split())
    for line in EXPECTED:
        template = line.replace(": alpha:", ": <server>:").replace(": beta:", ": <server>:")
        assert f"`{template}`" in text, template
    assert "the second saying code runs are still refused whatever the declaration says" not in text
    assert "no run reads it" not in text


def test_cross_run_bound_listed_checked_not_unchecked(tmp_path, monkeypatch):
    """Fails if the listing names spend or calls across runs as unchecked, or drops the
    cross-run bound from the checked line."""
    _configure(tmp_path, monkeypatch)
    lines = list_upstream_tools.code_run_lines(external_config.load_upstreams())
    (checked,) = [ln for ln in lines if ln.startswith(f"{PREFIX}checked: ")]
    (unchecked,) = [ln for ln in lines if ln.startswith(f"{PREFIX}unchecked: ")]
    assert "cross_run_call_bound" in checked.split(": ", 2)[2].split()
    assert "quota_across_runs" not in unchecked.split(": ", 2)[2].split()
    assert all("across_runs" not in tok for tok in unchecked.split(": ", 2)[2].split())
    assert "started_in_person" not in unchecked.split(": ", 2)[2].split()
