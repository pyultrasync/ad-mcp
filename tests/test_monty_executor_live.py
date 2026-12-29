"""The Monty executor against the real pydantic_monty package. No stand-in is used here.

Runs whenever pydantic_monty is installed, which `uv sync --frozen` now does, so the gate and CI run it.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess

import pytest

from ad_mcp import cli, monty_executor
from ad_mcp.gateway import Refused

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pydantic_monty") is None,
    reason="live Monty check: the pydantic_monty package is not installed",
)


def test_worked_example_runs_in_real_monty(tmp_path, monkeypatch, capsys):
    """Fails if the worked example stops producing its value inside real Monty."""
    monkeypatch.setenv("AD_MCP_MONTY_EXECUTOR", "1")
    monkeypatch.delenv("AD_MCP_CONTAINER_EXECUTOR", raising=False)
    cli.main(["run-example", "--record", str(tmp_path / "record.jsonl")])
    value = json.loads(capsys.readouterr().out)
    assert value == {"customer_id": "c-001", "open_amount_cents": 134999}


def test_refused_tool_call_is_surfaced():
    """Fails if real Monty stops letting code catch a refusal as PermissionError, or the
    refusal reason stops reaching tool_refusal_reason."""
    code = (
        "def run(tools, args):\n"
        "    try:\n"
        "        tools.call('ledger/list_invoices', {})\n"
        "    except PermissionError:\n"
        "        pass\n"
        "    return {}\n"
    )

    def _refuse(name, call_args):
        raise Refused("not_in_capability")

    result = monty_executor.run(code, "run", {}, _refuse, timeout_s=5.0)
    assert result.outcome == "ok", result
    assert result.tool_refusal_reason == "not_in_capability"


def test_timeout_stops_and_leaves_no_worker():
    """Fails if a looping run stops timing out, or leaves a Monty worker process behind."""
    code = "def run(tools, args):\n    while True:\n        pass\n"

    def _children() -> set[str]:
        return set(
            subprocess.run(
                ["pgrep", "-P", str(os.getpid())], check=False, capture_output=True, text=True
            ).stdout.split()
        )

    # Only children this run adds: the pytest process may already hold other tests' children.
    before = _children()
    result = monty_executor.run(code, "run", {}, lambda name, args: {}, timeout_s=1.0)
    assert result.outcome == "timeout", result
    assert _children() - before == set()
