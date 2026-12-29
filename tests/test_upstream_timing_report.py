"""Runs scripts/upstream_timing_report.py in-process, hermetically, and asserts no duration
bound: only that every phase and step is reported, finite and non-negative, that the timed run
is identical to the plain one, and that every patched attribute is restored.
"""

import importlib.util
import json
import math
from pathlib import Path

import pytest

from ad_mcp import (
    discovered_admission,
    external_config,
    gateway,
    list_upstream_tools,
    mcp_server,
    record,
    tool_pins,
    upstream_session,
)

_spec = importlib.util.spec_from_file_location(
    "upstream_timing_report",
    Path(__file__).resolve().parents[1] / "scripts" / "upstream_timing_report.py",
)
report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report)


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    for name in (
        "AD_MCP_RECORD_PATH",
        "AD_MCP_WRITES_ENABLED",
        "AD_MCP_TOOL_PIN_PATH",
        external_config.CONFIG_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def test_names_and_stub():
    assert report.STUB.is_file()
    assert report.UPSTREAMS == ("alpha", "beta")
    assert report.STARTUP_PHASES == ("opening", "listing", "pin_check", "admission")
    assert report.CALL_STEPS == (
        "relisting",
        "pin_read",
        "admission",
        "argument_check",
        "forwarding",
        "recording",
    )
    assert report.CALL_TOOL == "alpha__count_widgets"
    assert report.CALL_ARGS == {"n": 3}
    assert "Run: uv run python scripts/upstream_timing_report.py" in report.__doc__.splitlines()


def test_report_every_phase_and_step(capsys):
    attributes = [
        (list_upstream_tools, "open_spec"),
        (upstream_session.StdioUpstreamSession, "list_tools"),
        (tool_pins, "check_listing"),
        (tool_pins, "read_pins"),
        (discovered_admission, "decide_all"),
        (discovered_admission, "check_args"),
        (gateway, "_call_within_deadline"),
        (record, "append"),
        (mcp_server, "_run_stdio"),
    ]
    originals = [getattr(target, name) for target, name in attributes]
    assert report.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    labels, values = [], []
    for line in lines[:-1]:
        label, value = line.split(" ")
        labels.append(label)
        values.append(value)
    assert labels == [
        "server_startup",
        "upstream.alpha.opening",
        "upstream.alpha.listing",
        "upstream.alpha.pin_check",
        "upstream.alpha.admission",
        "upstream.beta.opening",
        "upstream.beta.listing",
        "upstream.beta.pin_check",
        "upstream.beta.admission",
        "call.relisting",
        "call.pin_read",
        "call.admission",
        "call.argument_check",
        "call.forwarding",
        "call.recording",
    ]
    for value in values:
        assert math.isfinite(float(value))
        assert float(value) >= 0
    assert labels.count("server_startup") == 1
    assert lines[-1] == "identical true"
    for (target, name), original in zip(attributes, originals, strict=True):
        assert getattr(target, name) is original


def test_timed_run_is_identical_to_plain(tmp_path):
    plain_d, plain = report.measure(tmp_path / "plain", False)
    _timed_d, timed = report.measure(tmp_path / "timed", True)
    assert plain_d == {}
    assert plain["result"] == timed["result"]
    assert plain["record"] == timed["record"]
    assert '"kind": "tool_call"' in timed["record"]
    assert '"kind": "refusal"' not in timed["record"]
    assert json.loads(timed["result"])["is_error"] is False
