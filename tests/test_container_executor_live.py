"""The container executor against a real Docker runtime. No fake is used here.

Skipped unless AD_MCP_CONTAINER_EXECUTOR_LIVE=1, so the gate and CI never run it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from ad_mcp import cli, container_executor

pytestmark = pytest.mark.skipif(
    os.environ.get("AD_MCP_CONTAINER_EXECUTOR_LIVE") != "1",
    reason=(
        "live container check: set AD_MCP_CONTAINER_EXECUTOR_LIVE=1 to run against a real "
        "Docker runtime (image python:3.11-slim must be local)"
    ),
)


def _container_names() -> set[str]:
    out = subprocess.run(
        [
            shutil.which("docker"),
            "ps",
            "-a",
            "--filter",
            f"name={container_executor._NAME_PREFIX}",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        text=True,
        check=True,
        env={},
    ).stdout
    return set(out.split())


def test_worked_example_runs_in_a_real_container(tmp_path, monkeypatch, capsys):
    """Fails if the worked example stops producing its value inside a real container."""
    monkeypatch.setenv("AD_MCP_CONTAINER_EXECUTOR", "1")
    cli.main(["run-example", "--record", str(tmp_path / "record.jsonl")])
    value = json.loads(capsys.readouterr().out)
    assert value == {"customer_id": "c-001", "open_amount_cents": 134999}


def test_timed_out_run_leaves_no_container():
    """Fails if a timed-out run leaves its container behind."""
    before = _container_names()
    code = "import time\n\ndef run(tools, args):\n    time.sleep(60)\n    return {}\n"
    result = container_executor.run(code, "run", {}, lambda name, args: {}, timeout_s=3.0)
    assert result.outcome == "timeout"
    assert _container_names() - before == set()
