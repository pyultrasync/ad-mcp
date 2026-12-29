"""The long-lived argument-check process (``bounded_validation.CheckProcess``).

Hermetic: no network; the only children are the ``--loop`` worker, tmp_path stub workers and
the invented upstream stubs the reused test helpers start. Child liveness is read only from
``pgrep -P <pid>``, as in tests/test_bounded_validation.py. Starts are counted by wrapping
``subprocess.Popen.__init__``, as tests/test_upstream_call_count_budget.py does.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import test_e2e_upstream_args_check as e2e
import test_run_operation as base
import test_upstream_call_count_budget as budget
from mcp import Client

from ad_mcp import (
    _validation_worker,
    bounded_validation,
    cli,
    external_admission,
    external_config,
    mcp_server,
    record,
    runner,
)
from ad_mcp.args_detail import ArgsDetail
from ad_mcp.bounded_validation import ARGS_CHECK_TIME_LIMIT_S, CheckProcess, Verdict

_REDOS = {
    "type": "object",
    "properties": {"s": {"type": "string", "pattern": "^(a+)+$"}},
    "required": ["s"],
}
_STUCK = "a" * 40 + "!"
_GRACE_S = 2.0
_PLAIN = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
_REAL_WORKER = bounded_validation._WORKER


def _children() -> set[str]:
    return set(
        subprocess.run(
            ["pgrep", "-P", str(os.getpid())], check=False, capture_output=True, text=True
        ).stdout.split()
    )


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    for name in (
        "AD_MCP_RECORD_PATH",
        "AD_MCP_WRITES_ENABLED",
        "AD_MCP_TOOL_PIN_PATH",
        external_config.CONFIG_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def starts(monkeypatch) -> list[dict[str, Any]]:
    """Every loop-worker start: its argv, keyword arguments and pid."""
    seen: list[dict[str, Any]] = []
    original = subprocess.Popen.__init__

    def wrapper(self, args, *a, **k):
        original(self, args, *a, **k)
        worker = str(bounded_validation._WORKER)
        argv = [str(x) for x in args] if isinstance(args, (list, tuple)) else []
        if worker in argv and "--loop" in argv:
            seen.append({"argv": list(args), "kwargs": k, "pid": self.pid})

    monkeypatch.setattr(subprocess.Popen, "__init__", wrapper)
    return seen


@pytest.fixture
def owner():
    checks = CheckProcess()
    yield checks
    checks.close()


def _no_one_shot(monkeypatch) -> None:
    """Refuse any per-check (one-shot) worker start; pass everything else through."""
    original = subprocess.run

    def guarded(args, *a, **k):
        if isinstance(args, (list, tuple)):
            argv = [str(x) for x in args]
            if str(_REAL_WORKER) in argv and "--loop" not in argv:
                raise AssertionError("the per-check worker start was used")
        return original(args, *a, **k)

    monkeypatch.setattr(bounded_validation.subprocess, "run", guarded)


def test_one_owner_reuses_one_process(starts, owner):
    inputs = [{"s": "aaaa"}, {"s": "aab"}, {"s": "a"}] * 3 + [{"s": "aa"}]
    got = [owner.check(_REDOS, value) for value in inputs]
    assert len(got) == 10
    assert len(starts) == 1
    assert owner.pid == starts[0]["pid"]
    assert got == [bounded_validation.validate_detailed(_REDOS, value) for value in inputs]
    assert got[1] == (Verdict.MISMATCH, ArgsDetail("pattern", ("s",)))
    assert got[0] == (Verdict.VALID, None)


def test_overrun_times_out_and_replaces_the_process(starts, owner):
    assert owner.check(_REDOS, {"s": "a"}) == (Verdict.VALID, None)
    old = owner.pid
    threads_before = set(threading.enumerate())
    start = time.monotonic()
    assert owner.check(_REDOS, {"s": _STUCK}) == (Verdict.TIMED_OUT, None)
    assert time.monotonic() - start < ARGS_CHECK_TIME_LIMIT_S + _GRACE_S
    assert str(old) not in _children()
    assert owner.pid is None
    assert set(threading.enumerate()) - threads_before == set()
    assert owner.check(_REDOS, {"s": "aa"}) == (Verdict.VALID, None)
    assert owner.pid not in (None, old)
    assert len(starts) == 2


def _stub(tmp_path: Path, name: str, body: str) -> Path:
    script = tmp_path / f"{name}.py"
    script.write_text(
        "import json, sys\n"
        "line = sys.stdin.buffer.readline()\n"
        "n = json.loads(line)['id']\n" + body
    )
    return script


def test_child_that_exits_is_unresolvable_then_replaced(tmp_path, monkeypatch, starts, owner):
    script = tmp_path / "exits.py"
    script.write_text("import sys\nsys.stdin.buffer.readline()\n")
    monkeypatch.setattr(bounded_validation, "_WORKER", script)
    assert owner.check(_REDOS, {"s": "a"}) == (Verdict.UNRESOLVABLE, None)
    bad = starts[0]["pid"]
    assert owner.pid is None
    monkeypatch.setattr(bounded_validation, "_WORKER", _REAL_WORKER)
    assert owner.check(_REDOS, {"s": "a"}) == (Verdict.VALID, None)
    assert owner.pid not in (None, bad)


_HOLD = "sys.stdout.flush()\nsys.stdin.buffer.read()\n"
_BAD_ANSWERS = {
    "non_json": "sys.stdout.write('garbage\\n')\n",
    "wrong_id": "sys.stdout.write(json.dumps({'id': n + 1, 'out': 'valid'}) + '\\n')\n",
    "stale_id": "sys.stdout.write(json.dumps({'id': n - 1, 'out': 'valid'}) + '\\n')\n",
    "extra_key": "sys.stdout.write(json.dumps({'id': n, 'out': 'valid', 'x': 1}) + '\\n')\n",
    "out_not_str": "sys.stdout.write(json.dumps({'id': n, 'out': 1}) + '\\n')\n",
    "two_frames": "sys.stdout.write((json.dumps({'id': n, 'out': 'valid'}) + '\\n') * 2)\n",
    "oversize": (
        "sys.stdout.write('{\"id\": %d,' % n + ' ' * 5000 + '\"out\": \"valid\"}\\n')\n"
    ),
    "malformed_detail": (
        "sys.stdout.write(json.dumps({'id': n, 'out': 'mismatch\\nnot-json'}) + '\\n')\n"
    ),
}


@pytest.mark.parametrize("case", list(_BAD_ANSWERS))
def test_unexpected_answer_is_unresolvable_and_discarded(tmp_path, monkeypatch, starts, case):
    owner = CheckProcess()
    try:
        # The first id is 1, so the stale id is 0 and never one this owner sent.
        script = _stub(tmp_path, case, _BAD_ANSWERS[case] + _HOLD)
        monkeypatch.setattr(bounded_validation, "_WORKER", script)
        assert owner.check(_REDOS, {"s": "a"}) == (Verdict.UNRESOLVABLE, None)
        bad = starts[0]["pid"]
        assert owner.pid is None
        assert str(bad) not in _children()
        monkeypatch.setattr(bounded_validation, "_WORKER", _REAL_WORKER)
        assert owner.check(_REDOS, {"s": "aab"}) == (
            Verdict.MISMATCH,
            ArgsDetail("pattern", ("s",)),
        )
        assert owner.pid not in (None, bad)
    finally:
        owner.close()


def test_stale_id_after_replacement_never_matches(tmp_path, monkeypatch, starts, owner):
    """Ids keep increasing across a replacement, so an answer to an earlier id is refused."""
    assert owner.check(_REDOS, {"s": "a"}) == (Verdict.VALID, None)
    script = _stub(tmp_path, "stale", _BAD_ANSWERS["stale_id"] + _HOLD)
    monkeypatch.setattr(bounded_validation, "_WORKER", script)
    owner.close()
    assert owner.check(_REDOS, {"s": "a"}) == (Verdict.UNRESOLVABLE, None)


def _no_parent_validation(monkeypatch) -> None:
    """Refuse validation in this process; the -I child loads its own copy of the worker."""

    def refuse(*args, **kwargs):
        raise AssertionError("a check given an owner ran in-process")

    monkeypatch.setattr(_validation_worker, "bounded_errors", refuse)


def test_plain_schema_uses_the_owner_process(monkeypatch, starts, owner):
    _no_parent_validation(monkeypatch)
    assert bounded_validation.validate_detailed(_PLAIN, {"n": 1}, owner) == (Verdict.VALID, None)
    assert bounded_validation.validate_detailed(_PLAIN, {"n": "x"}, owner)[0] is Verdict.MISMATCH
    assert len(starts) == 1
    assert owner.pid == starts[0]["pid"]


def test_unserializable_starts_nothing(starts):
    owner = CheckProcess()
    try:
        assert owner.check(_REDOS, {"s": object()}) == (Verdict.MISMATCH, None)
        assert bounded_validation.validate_detailed(_PLAIN, {"n": object()}, owner) == (
            Verdict.MISMATCH,
            None,
        )
    finally:
        owner.close()
    assert starts == []
    assert owner.pid is None


def test_close_ends_the_process_and_is_idempotent(starts):
    owner = CheckProcess()
    assert owner.check(_REDOS, {"s": "a"}) == (Verdict.VALID, None)
    pid = owner.pid
    assert str(pid) in _children()
    owner.close()
    assert str(pid) not in _children()
    owner.close()
    assert owner.pid is None


def test_start_arguments(starts, owner):
    owner.check(_REDOS, {"s": "a"})
    (start,) = starts
    assert start["argv"] == [sys.executable, "-I", str(_REAL_WORKER), "--loop"]
    assert start["kwargs"]["env"] is bounded_validation._CHILD_ENV
    assert start["kwargs"]["env"] == {"PATH": "/usr/bin:/bin"}
    assert start["kwargs"]["stderr"] is subprocess.DEVNULL


def test_legitimate_unresolvable_keeps_the_process(starts, owner):
    schema = {
        "type": "object",
        "properties": {
            "s": {"type": "string", "pattern": "^a$"},
            "r": {"$ref": "https://example.invalid/r.json"},
        },
    }
    value = {"s": "a", "r": 1}
    assert bounded_validation.validate_detailed(schema, value) == (Verdict.UNRESOLVABLE, None)
    assert owner.check(_REDOS, {"s": "a"}) == (Verdict.VALID, None)
    pid = owner.pid
    assert bounded_validation.validate_detailed(schema, value, owner) == (
        Verdict.UNRESOLVABLE,
        None,
    )
    assert owner.pid == pid
    assert len(starts) == 1


def test_worker_loop_exits_cleanly_on_eof():
    done = subprocess.run(
        [sys.executable, "-I", str(_REAL_WORKER), "--loop"],
        input=b"",
        capture_output=True,
        env=bounded_validation._CHILD_ENV,
        timeout=30,
        check=False,
    )
    assert (done.returncode, done.stdout) == (0, b"")


def test_worker_loop_answers_each_line_with_its_id():
    lines = [
        {"id": 7, "schema": _REDOS, "instance": {"s": "a"}},
        {"id": 8, "schema": _REDOS, "instance": {"s": "b"}},
        {"id": 9, "schema": _REDOS},
    ]
    done = subprocess.run(
        [sys.executable, "-I", str(_REAL_WORKER), "--loop"],
        input=b"".join(json.dumps(x).encode() + b"\n" for x in lines) + b"not json\n",
        capture_output=True,
        env=bounded_validation._CHILD_ENV,
        timeout=30,
        check=False,
    )
    answers = [json.loads(x) for x in done.stdout.decode("ascii").splitlines()]
    assert done.returncode == 0
    assert [a["id"] for a in answers] == [7, 8, None, None]
    assert answers[0]["out"] == "valid"
    assert answers[1]["out"].startswith("mismatch\n")
    assert [a["out"] for a in answers[2:]] == ["unresolvable", "unresolvable"]


# --- serve-stdio: one process per server, ended when the server ends ---------------------


def _serve(tmp_path, monkeypatch, tool, args, calls=5, raise_after=None):
    budget._configure(tmp_path, monkeypatch)
    _no_one_shot(monkeypatch)
    results: list[bool] = []

    async def run(server):
        async with Client(server) as client:
            await client.list_tools()
            for _ in range(calls):
                results.append((await client.call_tool(tool, args)).is_error)
        if raise_after is not None:
            raise raise_after

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    argv = ["serve-stdio", "--record", str(tmp_path / "r.jsonl")]
    if raise_after is None:
        cli.main(argv)
    else:
        with pytest.raises(type(raise_after)):
            cli.main(argv)
    return results


def test_serve_stdio_regex_calls_share_one_process(tmp_path, monkeypatch, starts):
    results = _serve(tmp_path, monkeypatch, "alpha__find_widget", {"code": "W123"})
    assert results == [False] * 5
    assert len(starts) == 1
    assert str(starts[0]["pid"]) not in _children()


def test_serve_stdio_plain_calls_share_one_process(tmp_path, monkeypatch, starts):
    results = _serve(tmp_path, monkeypatch, "alpha__count_widgets", {"n": 3})
    assert results == [False] * 5
    assert len(starts) == 1
    assert str(starts[0]["pid"]) not in _children()


@pytest.mark.parametrize("error", [RuntimeError("synthetic"), KeyboardInterrupt()])
def test_serve_stdio_ending_by_error_ends_the_process(tmp_path, monkeypatch, starts, error):
    _serve(tmp_path, monkeypatch, "alpha__find_widget", {"code": "W123"}, raise_after=error)
    assert len(starts) == 1
    assert str(starts[0]["pid"]) not in _children()


# --- run-operation: one process per run, ended when the run ends ---------------------------

_PATTERN_KEY = {
    "type": "object",
    "properties": {"key": {"type": "string", "pattern": "^k-[0-9]+$"}},
    "required": ["key"],
}
_FIVE_CALLS = (
    "def run(tools, args):\n"
    '    a = tools.call("external/lookup", {"key": args["key"]})\n'
    '    b = tools.call("external/lookup", {"key": args["key"]})\n'
    '    c = tools.call("external/lookup", {"key": args["key"]})\n'
    '    d = tools.call("external/lookup", {"key": args["key"]})\n'
    '    e = tools.call("external/lookup", {"key": args["key"]})\n'
    '    total = a["value"] + b["value"] + c["value"] + d["value"] + e["value"]\n'
    '    return {"key": args["key"], "value": total}\n'
)


def _run_operation(tmp_path, monkeypatch):
    monkeypatch.setitem(base._SCHEMAS, "lookup", _PATTERN_KEY)
    stub = base._configure(monkeypatch, tmp_path, {"lookup": True})
    _no_one_shot(monkeypatch)
    dependency = {
        "tool": "external/lookup",
        "schema_sha256": external_admission.listed_schema_sha256(_PATTERN_KEY),
        "effect_class": "read_only",
    }
    op_path = base._write_op(tmp_path, code=_FIVE_CALLS, dependencies=[dependency])
    operation = json.loads(op_path.read_text())
    assert operation["code_sha256"] == hashlib.sha256(_FIVE_CALLS.encode()).hexdigest()
    return stub, base._argv(op_path, tmp_path / "r.jsonl", '--arg=key="k-1"')


def test_run_operation_calls_share_one_process(tmp_path, monkeypatch, capsys, starts):
    stub, argv = _run_operation(tmp_path, monkeypatch)
    cli.main(argv)
    assert json.loads(capsys.readouterr().out) == {"key": "k-1", "value": 35}
    assert stub.calls == ["lookup"] * 5
    assert len(starts) == 1
    assert str(starts[0]["pid"]) not in _children()


@pytest.mark.parametrize("error", [RuntimeError("synthetic"), KeyboardInterrupt()])
def test_run_operation_ending_by_error_ends_the_process(
    tmp_path, monkeypatch, capsys, starts, error
):
    stub, argv = _run_operation(tmp_path, monkeypatch)
    original = runner.run_task

    def raising(*a, **k):
        original(*a, **k)
        raise error

    monkeypatch.setattr(runner, "run_task", raising)
    with pytest.raises(type(error)):
        cli.main(argv)
    capsys.readouterr()
    assert stub.calls == ["lookup"] * 5
    assert len(starts) == 1
    assert str(starts[0]["pid"]) not in _children()


# --- regex-free schemas: the same process and the same limit -------------------------------

# Distinct, so valid given time; uniqueItems over objects is quadratic.
_SLOW_ITEMS = [{"i": i} for i in range(4000)]
_UNIQUE_TOOL = {
    "description": "synthetic unique list",
    "inputSchema": {
        "type": "object",
        "properties": {
            "n": {"type": "integer"},
            "xs": {"type": "array", "uniqueItems": True, "items": {"type": "object"}},
        },
        "required": ["xs"],
    },
    "annotations": {"readOnlyHint": True},
}


def test_serve_stdio_mixed_calls_share_one_process(tmp_path, monkeypatch, starts):
    budget._configure(tmp_path, monkeypatch)
    _no_one_shot(monkeypatch)
    _no_parent_validation(monkeypatch)
    results: list[bool] = []
    calls = [
        ("alpha__find_widget", {"code": "W123"}),
        ("alpha__count_widgets", {"n": 3}),
    ] * 2

    async def run(server):
        async with Client(server) as client:
            await client.list_tools()
            for tool, args in calls:
                results.append((await client.call_tool(tool, args)).is_error)

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    assert results == [False] * 4
    assert len(starts) == 1
    assert str(starts[0]["pid"]) not in _children()


def test_serve_stdio_plain_overrun_times_out_then_next_calls_served(
    tmp_path, monkeypatch, starts
):
    monkeypatch.setitem(e2e.STDIO_TOOLS, "unique", _UNIQUE_TOOL)
    config = e2e._config(tmp_path)
    monkeypatch.setenv(external_config.CONFIG_ENV, str(config))
    monkeypatch.setenv(e2e.TOKEN_ENV, e2e.TOKEN)
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(tmp_path / "pins.json"))
    _no_one_shot(monkeypatch)
    seen: dict[str, Any] = {}

    async def run(server):
        async with Client(server) as client:
            await client.list_tools()
            seen["r1"] = await client.call_tool("alpha__unique", {"xs": _SLOW_ITEMS})
            seen["after"] = _children()
            seen["r2"] = await client.call_tool(
                "alpha__unique", {"n": 5, "xs": [{"i": 1}, {"i": 2}]}
            )
            seen["r3"] = await client.call_tool(
                "alpha__coded", {"n": 717171, "code": "ABC12345"}
            )

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    assert seen["r1"].is_error
    assert seen["r1"].content[0].text == "upstream_args_check_timeout"
    assert str(starts[0]["pid"]) not in seen["after"]
    assert not seen["r2"].is_error
    assert not seen["r3"].is_error
    assert len(starts) == 2
    assert starts[1]["pid"] != starts[0]["pid"]
    assert e2e._calls_file(tmp_path).read_text() == "unique\ncoded\n"
    events = record.read(tmp_path / "r.jsonl")
    assert [(e["kind"], e["outcome"]) for e in events] == [
        ("refusal", "refused"),
        ("tool_call", "ok"),
        ("tool_call", "ok"),
    ]
    assert events[0]["error_type"] == "upstream_args_check_timeout"


def test_run_operation_plain_overrun_times_out_and_ends_the_process(
    tmp_path, monkeypatch, capsys, starts
):
    schema = {
        "type": "object",
        "properties": {
            "key": {"type": "string"},
            "xs": {"type": "array", "uniqueItems": True, "items": {"type": "object"}},
        },
        "required": ["key"],
    }
    monkeypatch.setitem(base._SCHEMAS, "lookup", schema)
    stub = base._configure(monkeypatch, tmp_path, {"lookup": True})
    _no_one_shot(monkeypatch)
    code = (
        "def run(tools, args):\n"
        '    result = tools.call("external/lookup", {"key": args["key"], "xs": args["xs"]})\n'
        '    return {"key": args["key"], "value": result["value"]}\n'
    )
    dependency = {
        "tool": "external/lookup",
        "schema_sha256": external_admission.listed_schema_sha256(schema),
        "effect_class": "read_only",
    }
    inputs = {
        "type": "object",
        "required": ["key"],
        "properties": {"key": {"type": "string"}, "xs": {"type": "array"}},
    }
    op_path = base._write_op(tmp_path, code=code, dependencies=[dependency], inputs=inputs)
    rec = tmp_path / "r.jsonl"
    argv = base._argv(op_path, rec, '--arg=key="k-1"', "--arg=xs=" + json.dumps(_SLOW_ITEMS))
    assert base._exit_code(argv) == 1
    refused = [e["error_type"] for e in base._events(rec, "refusal")]
    assert refused == ["external_args_check_timeout"]
    assert base._events(rec, "tool_call") == []
    assert stub.calls == []
    assert len(starts) == 1
    assert str(starts[0]["pid"]) not in _children()
    capsys.readouterr()
