"""Hermetic checks of scripts/monty_escape_attempts.py: no Monty run, no network, no upstream."""

import ast
import importlib.util
import os
from pathlib import Path

import pytest

from ad_mcp import external_config, monty_executor
from ad_mcp.gateway import Refused

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "monty_escape_attempts.py"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cmd = _load("monty_escape_attempts", SCRIPT)
boundary = _load("_monty_boundary_checks", ROOT / "tests" / "test_monty_sandbox_boundary.py")


@pytest.fixture
def _no_live(monkeypatch):
    def _forbidden(*args, **kwargs):
        raise AssertionError("a live path was reached")

    monkeypatch.setattr(monty_executor, "run", _forbidden)
    monkeypatch.setattr(monty_executor, "_import_monty", _forbidden)
    monkeypatch.setattr(external_config, "load", _forbidden)
    monkeypatch.setattr(external_config, "load_upstreams", _forbidden)


def test_no_flag_makes_no_attempt(_no_live, monkeypatch, capsys):
    """Fails if a run without --run does more than print the statement and the not-run line."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    monkeypatch.delenv(cmd.SENTINEL_NAME, raising=False)
    assert cmd.main([]) == 0
    assert capsys.readouterr().out.splitlines() == [cmd.STATEMENT, cmd.NOT_RUN_LINE]
    assert cmd.SENTINEL_NAME not in os.environ


def test_upstream_config_set_refuses_before_any_attempt(_no_live, monkeypatch, capsys, tmp_path):
    """Fails if --run with the upstream config variable present makes any attempt."""
    monkeypatch.setenv(external_config.CONFIG_ENV, str(tmp_path / "absent.json"))
    assert cmd.main(["--run"]) == 2
    lines = capsys.readouterr().out.splitlines()
    assert lines == [cmd.STATEMENT, "refused: upstream_config_set"]
    assert cmd.RefusalReason.UPSTREAM_CONFIG_SET.value == "upstream_config_set"
    assert not any(line.startswith("attempt: ") for line in lines)


def test_statement_names_the_one_checked_condition():
    """Fails if the statement stops naming what is checked and what stays with the owner."""
    assert "AD_MCP_EXTERNAL_SERVER_CONFIG" in cmd.STATEMENT
    assert "stays with the owner" in cmd.STATEMENT
    assert "one attended condition" in cmd.STATEMENT


def test_attempt_names_match_boundary_checks():
    """Fails if the script's attempt names differ from the boundary checks' attempts."""
    plain_checks = {
        "network": "test_network_reach_is_stopped_before_egress",
        "file_read": "test_host_file_read_is_stopped",
        "file_write": "test_host_file_write_is_stopped",
        "env_read": "test_host_environment_read_is_stopped",
        "memory": "test_memory_budget_exceedance_is_stopped",
    }
    for fn in plain_checks.values():
        assert callable(getattr(boundary, fn))
    expected = {
        f"{k} {c}" for k in boundary._EXPECTED_ERROR for c in ("plain", *boundary._POSITIONS)
    }
    assert set(cmd.ATTEMPT_NAMES) == expected
    assert len(cmd.ATTEMPT_NAMES) == len(set(cmd.ATTEMPT_NAMES)) == 15


def test_attempt_bodies_match_boundary_checks(tmp_path):
    """Fails if an attempt body differs from the boundary checks' body of the same kind."""
    h = tmp_path / "host.txt"
    w = tmp_path / "written.txt"
    for kind in cmd.KINDS:
        assert cmd.attempt_body(kind, h, w) == boundary._attempt_body(kind, h, w)


def test_invented_tool_only():
    """Fails if the invented tool stops answering the read name or refusing the other."""
    assert cmd.invented_tool_call(cmd.READ_TOOL, {}) == {"records": [{"record_id": "r-invented-1"}]}
    with pytest.raises(Refused) as exc:
        cmd.invented_tool_call(cmd.REFUSED_TOOL, {})
    assert exc.value.reason == cmd.INVENTED_REFUSAL


def test_script_imports_and_shipped_config():
    """Fails if the script imports more, changes the budget, loads config or passes more."""
    nodes = list(ast.walk(ast.parse(SCRIPT.read_text(encoding="utf-8"))))
    from_imports = {
        (n.module, a.name) for n in nodes if isinstance(n, ast.ImportFrom) for a in n.names
    }
    assert from_imports == {
        ("__future__", "annotations"),
        ("enum", "Enum"),
        ("pathlib", "Path"),
        ("ad_mcp", "external_config"),
        ("ad_mcp", "monty_executor"),
        ("ad_mcp.gateway", "Refused"),
    }
    imports = {a.name for n in nodes if isinstance(n, ast.Import) for a in n.names}
    assert imports == {"argparse", "os", "tempfile"}
    attributes = [n for n in nodes if isinstance(n, ast.Attribute)]
    assert not any(
        a.attr == "_MEMORY_LIMIT_BYTES" and isinstance(a.ctx, ast.Store) for a in attributes
    )
    assert not any(a.attr in {"load", "load_upstreams"} for a in attributes)
    calls = [n for n in nodes if isinstance(n, ast.Call)]
    assert not any(isinstance(c.func, ast.Name) and c.func.id == "setattr" for c in calls)
    runs = [
        c
        for c in calls
        if isinstance(c.func, ast.Attribute)
        and c.func.attr == "run"
        and isinstance(c.func.value, ast.Name)
        and c.func.value.id == "monty_executor"
    ]
    assert runs
    for call in runs:
        assert {k.arg for k in call.keywords} == {"timeout_s", "print_sink"}
