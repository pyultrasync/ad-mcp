"""Pins the per-call cost of the upstream-serving path: check processes started, listing
requests the upstreams receive, schema-document checks, in-process argument validations and
event validations during one forwarded call. Asserts no duration.

Hermetic: stdio spawns only ``sys.executable -I`` on tests/fixtures/budget_upstream_stub.py,
and every path is under tmp_path. The MCP client talks to the built server in memory through
a patched ``mcp_server._run_stdio``.
"""

import json
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest
from mcp import Client

from ad_mcp import (
    _validation_worker,
    bounded_validation,
    cli,
    discovered_admission,
    external_config,
    mcp_server,
    record,
    upstream_session,
)

STUB = Path(__file__).parent / "fixtures" / "budget_upstream_stub.py"

# Measured on HEAD 4b9536c (2026-12-03), with two upstreams alpha and beta both running the
# stub, one call per measurement through cli.main(['serve-stdio', '--record', ...]) with
# mcp_server._run_stdio replaced by an in-memory mcp.Client.
# subprocess.Popen starts during one call to alpha__count_widgets (no regex in its schema): the
# gateway's one -I _validation_worker --loop child, started on the server's first check.
CHECK_PROCESSES_PLAIN_CALL = 1
# Popen starts during one call to alpha__find_widget (bounded_validation's -I
# _validation_worker child).
CHECK_PROCESSES_REGEX_CALL = 1
# 'tools/list' lines all stubs log during one call (gateway._call_discovered re-lists the
# called upstream).
LISTING_REQUESTS_PER_CALL = 1
# jsonschema.Draft202012Validator.check_schema calls: the gateway's one schema_refusal on its
# first call to a schema (decide_all and check_args skip the check on that path).
SCHEMA_DOCUMENT_CHECKS_PER_CALL = 1
# _validation_worker.bounded_errors calls in-process during the plain call (the check runs in
# the child).
IN_PROCESS_ARG_VALIDATIONS_PLAIN_CALL = 0
# _validation_worker.bounded_errors calls in-process during the regex call (the regex check
# runs in the child instead).
IN_PROCESS_ARG_VALIDATIONS_REGEX_CALL = 0
# record.validate_event calls during one call (the one tool_call event).
EVENT_VALIDATIONS_PER_CALL = 1


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    for name in (
        "AD_MCP_RECORD_PATH",
        "AD_MCP_WRITES_ENABLED",
        "AD_MCP_TOOL_PIN_PATH",
        external_config.CONFIG_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def _configure(tmp_path, monkeypatch):
    servers, logs = {}, {}
    for name in ("alpha", "beta"):
        logs[name] = tmp_path / f"{name}.log"
        servers[name] = {
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-I", str(STUB), str(logs[name])],
            "tools": {"count_widgets": {"read_only": True}, "find_widget": {"read_only": True}},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": "SYN_BUDGET_TOKEN"},
        }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}))
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv("SYN_BUDGET_TOKEN", "synthetic-budget-token")
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(tmp_path / "pins.json"))
    return logs


def _lines(path):
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _measure(tmp_path, monkeypatch, tool, args, inject=None):
    logs = _configure(tmp_path, monkeypatch)
    window = [False]
    counts = {"processes": 0, "schema_checks": 0, "arg_validations": 0, "event_validations": 0}

    def counted(key, original):
        def wrapper(*a, **k):
            if window[0]:
                counts[key] += 1
            return original(*a, **k)

        return wrapper

    monkeypatch.setattr(
        subprocess.Popen, "__init__", counted("processes", subprocess.Popen.__init__)
    )
    check_schema = jsonschema.Draft202012Validator.check_schema
    schema_wrapper = counted("schema_checks", check_schema)
    monkeypatch.setattr(
        jsonschema.Draft202012Validator,
        "check_schema",
        classmethod(lambda cls, *a, **k: schema_wrapper(*a, **k)),
    )
    monkeypatch.setattr(
        _validation_worker,
        "bounded_errors",
        counted("arg_validations", _validation_worker.bounded_errors),
    )
    monkeypatch.setattr(
        record, "validate_event", counted("event_validations", record.validate_event)
    )
    new_lines = {}
    out = {}

    async def run(server):
        async with Client(server) as client:
            await client.list_tools()
            if inject is not None:
                inject(monkeypatch)
            before = {name: len(_lines(log)) for name, log in logs.items()}
            window[0] = True
            result = await client.call_tool(tool, args)
            window[0] = False
            for name, log in logs.items():
                new_lines[name] = _lines(log)[before[name] :]
            out["is_error"] = result.is_error

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    every = [line for lines in new_lines.values() for line in lines]
    bare = tool.split("__", 1)[1]
    return {
        **counts,
        "listings": sum(1 for line in every if line == "tools/list"),
        "forwards": sum(1 for line in every if line == "tools/call " + bare),
        "is_error": out["is_error"],
    }


def test_stub_serves_only_invented_read_only_tools(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    listed = []

    async def run(server):
        async with Client(server) as client:
            listed.extend((await client.list_tools()).tools)

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    assert sorted(t.name for t in listed) == [
        "alpha__count_widgets",
        "alpha__find_widget",
        "beta__count_widgets",
        "beta__find_widget",
        *sorted(mcp_server.KEPT_TOOLS),
    ]
    for t in listed:
        assert t.annotations is not None
        assert t.annotations.read_only_hint is True


def test_plain_call_within_budget(tmp_path, monkeypatch):
    got = _measure(tmp_path, monkeypatch, "alpha__count_widgets", {"n": 3})
    assert got["is_error"] is False
    assert got["forwards"] == 1
    assert got["processes"] <= CHECK_PROCESSES_PLAIN_CALL
    assert got["listings"] <= LISTING_REQUESTS_PER_CALL
    assert got["schema_checks"] <= SCHEMA_DOCUMENT_CHECKS_PER_CALL
    assert got["arg_validations"] <= IN_PROCESS_ARG_VALIDATIONS_PLAIN_CALL
    assert got["event_validations"] <= EVENT_VALIDATIONS_PER_CALL


def test_regex_call_within_budget(tmp_path, monkeypatch):
    got = _measure(tmp_path, monkeypatch, "alpha__find_widget", {"code": "W123"})
    assert got["is_error"] is False
    assert got["forwards"] == 1
    assert got["processes"] <= CHECK_PROCESSES_REGEX_CALL
    assert got["listings"] <= LISTING_REQUESTS_PER_CALL
    assert got["schema_checks"] <= SCHEMA_DOCUMENT_CHECKS_PER_CALL
    assert got["arg_validations"] <= IN_PROCESS_ARG_VALIDATIONS_REGEX_CALL
    assert got["event_validations"] <= EVENT_VALIDATIONS_PER_CALL


def _list_twice(monkeypatch):
    original = upstream_session.StdioUpstreamSession.list_tools

    def twice(self, *a, **k):
        original(self, *a, **k)
        return original(self, *a, **k)

    monkeypatch.setattr(upstream_session.StdioUpstreamSession, "list_tools", twice)


def _before_check_args(extra):
    def inject(monkeypatch):
        original = discovered_admission.check_args

        def wrapped(*a, **k):
            extra()
            return original(*a, **k)

        monkeypatch.setattr(discovered_admission, "check_args", wrapped)

    return inject


@pytest.mark.parametrize(
    ("inject", "key", "budget"),
    [
        (_list_twice, "listings", LISTING_REQUESTS_PER_CALL),
        (
            _before_check_args(
                lambda: bounded_validation.validate({"type": "string", "pattern": "^a$"}, "a")
            ),
            "processes",
            CHECK_PROCESSES_PLAIN_CALL,
        ),
        (
            _before_check_args(lambda: jsonschema.Draft202012Validator.check_schema({})),
            "schema_checks",
            SCHEMA_DOCUMENT_CHECKS_PER_CALL,
        ),
    ],
    ids=["extra_listing", "extra_check_process", "extra_schema_check"],
)
def test_counters_catch_injected_extra_work(tmp_path, monkeypatch, inject, key, budget):
    got = _measure(tmp_path, monkeypatch, "alpha__count_widgets", {"n": 3}, inject)
    assert got[key] > budget
