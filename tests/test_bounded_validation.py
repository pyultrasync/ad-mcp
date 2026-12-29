"""The time-bounded argument check (src/ad_mcp/bounded_validation.py).

Hermetic: no network; the worker child (src/ad_mcp/_validation_worker.py) is the only subprocess.
Child liveness is read only from ``pgrep -P <pid>``, as in tests/test_run_operation.py.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from ad_mcp import bounded_validation, cli, record
from ad_mcp.args_detail import ArgsDetail
from ad_mcp.bounded_validation import ARGS_CHECK_TIME_LIMIT_S, Verdict
from ad_mcp.discovered_admission import (
    ArgsCheck,
    ArgsOutcome,
    ArgsRefusal,
    DiscoveredRefusal,
    check_args,
)
from ad_mcp.external_admission import AdmissionReason

_REDOS = {
    "type": "object",
    "properties": {"s": {"type": "string", "pattern": "^(a+)+$"}},
    "required": ["s"],
}
_STUCK = "a" * 40 + "!"
_GRACE_S = 2.0
_INTEGER = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


def _children() -> set[str]:
    return set(
        subprocess.run(
            ["pgrep", "-P", str(os.getpid())], check=False, capture_output=True, text=True
        ).stdout.split()
    )


def test_overrun_check_times_out_in_time_and_leaves_nothing_running():
    """Fails if a backtracking check overruns the limit, leaks a child or thread, or a value."""
    before = _children()
    threads_before = set(threading.enumerate())
    start = time.monotonic()
    result = check_args(_REDOS, {"s": _STUCK})
    elapsed = time.monotonic() - start
    assert result == ArgsCheck(ArgsOutcome.TIMED_OUT, ArgsRefusal.CHECK_TIMED_OUT)
    assert elapsed < ARGS_CHECK_TIME_LIMIT_S + _GRACE_S
    assert _children() - before == set()
    assert set(threading.enumerate()) - threads_before == set()
    for text in (
        repr(result),
        str(result.refusal.value),
        json.dumps(dataclasses.asdict(result)),
    ):
        for leaked in (_STUCK, "a" * 40, "(a+)+", "does not match"):
            assert leaked not in text


def test_pattern_schema_still_admits_match_and_refuses_mismatch():
    """Fails if moving the regex check to a child changes its finished outcomes."""
    assert check_args(_REDOS, {"s": "aaaa"}) == ArgsCheck(ArgsOutcome.VALID, None)
    result = check_args(_REDOS, {"s": "aab"})
    assert (result.outcome, result.refusal) == (ArgsOutcome.MISMATCH, ArgsRefusal.INVALID_ARGS)
    assert result.detail == ArgsDetail("pattern", ("s",))


def test_schema_without_regex_keyword_uses_the_owner_process(monkeypatch):
    """Fails if a regex-free check given an owner runs anywhere but in the owner's process."""

    def refuse(*args, **kwargs):
        raise AssertionError("a regex-free check ran in-process despite an owner")

    owner = bounded_validation.CheckProcess()
    monkeypatch.setattr(bounded_validation._validation_worker, "bounded_errors", refuse)
    try:
        assert check_args(_INTEGER, {"n": 1}, owner).outcome is ArgsOutcome.VALID
        assert check_args(_INTEGER, {"n": "x"}, owner).outcome is ArgsOutcome.MISMATCH
        assert owner.pid is not None
    finally:
        owner.close()


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"$defs": {"c": {"type": "string", "pattern": "^x$"}}}, True),
        ({"type": "array", "items": {"type": "string", "pattern": "^x$"}}, True),
        ({"type": "object", "patternProperties": {"^x": {}}}, True),
        ({"anyOf": [{"type": "integer"}, {"type": "string", "pattern": "x"}]}, True),
        (
            {
                "type": "object",
                "properties": {"n": {"type": "integer"}, "code": {"minLength": 8}},
                "required": ["code"],
            },
            False,
        ),
        ({"type": "object", "properties": {"patterns": {"type": "string"}}}, False),
        ({"description": "pattern"}, False),
        ({}, False),
    ],
)
def test_uses_regex_table(schema, expected):
    assert bounded_validation.uses_regex(schema) is expected


def test_worker_failure_fails_closed(monkeypatch):
    """Fails if a crashed or garbled worker is read as anything but unresolvable."""
    for done in (
        subprocess.CompletedProcess([], 1, b"", b"boom"),
        subprocess.CompletedProcess([], 0, b"garbage", b""),
    ):
        monkeypatch.setattr(bounded_validation.subprocess, "run", lambda *a, _d=done, **k: _d)
        assert bounded_validation.validate(_REDOS, {"s": "a"}) is Verdict.UNRESOLVABLE


def test_timeout_reasons_are_typed_and_distinct():
    """Fails if a timeout reason collides with another reason or is not a valid refusal."""
    upstream = ArgsRefusal.CHECK_TIMED_OUT
    external = AdmissionReason.ARGS_CHECK_TIMEOUT
    assert upstream.value == "upstream_args_check_timeout"
    assert external.value == "external_args_check_timeout"
    others = (
        {r.value for r in ArgsRefusal if r is not upstream}
        | {d.value for d in DiscoveredRefusal}
        | {a.value for a in AdmissionReason if a is not external}
    )
    assert upstream.value not in others | {external.value}
    assert external.value not in others | {upstream.value}
    for reason in (upstream, external):
        record.validate_event(
            record.make_event(
                kind="refusal",
                session_id="s",
                task_id="t",
                caller="local",
                provenance_ref="r",
                tool="external/a",
                outcome="refused",
                error_type=reason.value,
                detail={"upstream": "external", "tool": "a"},
            )
        )


def test_limit_is_fixed_and_under_run_deadline():
    """Fails if the limit becomes settable or no longer fits inside a run's deadline."""
    assert ARGS_CHECK_TIME_LIMIT_S == 3.0
    assert ARGS_CHECK_TIME_LIMIT_S + _GRACE_S < cli._RUN_TIMEOUT_S
    source = Path(bounded_validation.__file__).read_text(encoding="utf-8")
    assert "environ" not in source
    assert "getenv" not in source
