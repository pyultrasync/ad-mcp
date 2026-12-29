"""The argument-check detail agrees on the in-process path and the check-process path.

Hermetic: no network; the worker child (src/ad_mcp/_validation_worker.py) is the only subprocess,
as in tests/test_bounded_validation.py.
"""

from __future__ import annotations

import copy
import subprocess
import time

import pytest
from test_args_detail import RULE_CASES

from ad_mcp import _validation_worker, args_detail, bounded_validation
from ad_mcp.args_detail import MAX_ERRORS, MAX_FIELD_CHARS, MAX_WIRE_CHARS, ArgsDetail
from ad_mcp.bounded_validation import ARGS_CHECK_TIME_LIMIT_S, Verdict
from ad_mcp.discovered_admission import ArgsCheck, ArgsOutcome, ArgsRefusal, check_args

_LONG_A = "a" * 70
_LONG_B = "b" * 70
_SCHEMA = {
    "type": "object",
    "properties": {
        "s": {"type": "string", "pattern": "^a$"},
        _LONG_A: {"type": "object", "properties": {_LONG_B: {}}},
    },
}


def _with_marker(schema: dict) -> dict:
    if bounded_validation.uses_regex(schema):
        return schema
    marked = copy.deepcopy(schema)
    marked.setdefault("$defs", {})["zz_marker"] = {"pattern": "^x$"}
    return marked


@pytest.mark.parametrize(
    ("schema", "instance", "expected"),
    [case[1:] for case in RULE_CASES],
    ids=[case[0] for case in RULE_CASES],
)
def test_both_paths_give_the_reference_detail(schema, instance, expected):
    reference = args_detail.derive(
        _validation_worker.bounded_errors(schema, instance, MAX_ERRORS)[1], schema
    )
    assert reference == expected
    marked = _with_marker(schema)
    assert bounded_validation.uses_regex(marked)
    child = bounded_validation.validate_detailed(marked, instance)
    assert child == (Verdict.MISMATCH, reference)
    assert check_args(marked, instance) == ArgsCheck(
        ArgsOutcome.MISMATCH, ArgsRefusal.INVALID_ARGS, reference
    )
    if not bounded_validation.uses_regex(schema):
        in_process = bounded_validation.validate_detailed(schema, instance)
        assert in_process == (Verdict.MISMATCH, reference)
        assert check_args(schema, instance) == ArgsCheck(
            ArgsOutcome.MISMATCH, ArgsRefusal.INVALID_ARGS, reference
        )


_MALFORMED = [
    b"mismatch",
    b"mismatch\nnot json",
    b'mismatch\n{"field":null,"rule":"bogus"}',
    b'mismatch\n{"field":null,"rule":7}',
    b'mismatch\n{"field":"s","rule":"type"}',
    b'mismatch\n{"field":[true],"rule":"type"}',
    b'mismatch\n{"field":[-1],"rule":"type"}',
    b'mismatch\n{"field":[0,0,0,0,0,0,0,0,0],"rule":"type"}',
    b'mismatch\n{"field":["' + _LONG_A.encode() + b'","' + _LONG_B.encode() + b'"],"rule":"type"}',
    b'mismatch\n{"field":["zz-undeclared"],"rule":"type"}',
    b'mismatch\n{"extra":1,"field":["s"],"rule":"type"}',
    b'mismatch\n{"field": ["s"], "rule": "type"}',
    b'mismatch\n{"rule":"type","field":["s"]}',
    b'mismatch\n{"field":["s"],"rule":"type"}' + b" " * MAX_WIRE_CHARS,
    b'mismatch\n{"field":["s\xc3\xa9"],"rule":"type"}',
    b'mismatch\n{"field":[],"rule":"type"}',
    b'mismatch\n{"field":["s"],"rule":"type"}\n',
]


def test_over_long_pointer_case_is_really_over_the_bound():
    assert len(args_detail._pointer([_LONG_A, _LONG_B])) > MAX_FIELD_CHARS


@pytest.mark.parametrize("stdout", _MALFORMED)
def test_malformed_child_output_fails_closed(monkeypatch, stdout):
    done = subprocess.CompletedProcess([], 0, stdout, b"")
    monkeypatch.setattr(bounded_validation.subprocess, "run", lambda *a, **k: done)
    assert bounded_validation.validate_detailed(_SCHEMA, {"s": "b"}) == (
        Verdict.UNRESOLVABLE,
        None,
    )
    assert check_args(_SCHEMA, {"s": "b"}) == ArgsCheck(
        ArgsOutcome.UNEVALUABLE, ArgsRefusal.SCHEMA_UNEVALUABLE
    )


@pytest.mark.parametrize(
    ("stdout", "detail"),
    [
        (b'mismatch\n{"field":["s"],"rule":"pattern"}', ArgsDetail("pattern", ("s",))),
        (b'mismatch\n{"field":null,"rule":"other"}', ArgsDetail("other", None)),
        (
            b'mismatch\n{"field":["' + _LONG_A.encode() + b'",3],"rule":"type"}',
            ArgsDetail("type", (_LONG_A, 3)),
        ),
    ],
)
def test_canonical_child_output_is_a_mismatch_with_its_detail(monkeypatch, stdout, detail):
    done = subprocess.CompletedProcess([], 0, stdout, b"")
    monkeypatch.setattr(bounded_validation.subprocess, "run", lambda *a, **k: done)
    assert bounded_validation.validate_detailed(_SCHEMA, {"s": "b"}) == (Verdict.MISMATCH, detail)
    assert check_args(_SCHEMA, {"s": "b"}) == ArgsCheck(
        ArgsOutcome.MISMATCH, ArgsRefusal.INVALID_ARGS, detail
    )


@pytest.mark.parametrize(
    ("items", "bad"),
    [({"type": "string", "pattern": "^a$"}, "b"), ({"type": "integer"}, "s")],
    ids=["check-process", "in-process"],
)
def test_many_failing_items_stay_a_bounded_mismatch(items, bad):
    schema = {"type": "object", "properties": {"xs": {"type": "array", "items": items}}}
    start = time.monotonic()
    result = check_args(schema, {"xs": [bad] * 20000})
    elapsed = time.monotonic() - start
    assert (result.outcome, result.refusal) == (ArgsOutcome.MISMATCH, ArgsRefusal.INVALID_ARGS)
    assert elapsed < ARGS_CHECK_TIME_LIMIT_S
    assert result.detail is not None
    assert result.detail.field == ("xs", 0)


def test_timeout_and_unevaluable_results_carry_no_detail(monkeypatch):
    remote = {"type": "object", "properties": {"n": {"$ref": "https://x.example.invalid/n"}}}
    assert check_args(remote, {"n": 1}).detail is None

    def overrun(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="worker", timeout=ARGS_CHECK_TIME_LIMIT_S)

    monkeypatch.setattr(bounded_validation.subprocess, "run", overrun)
    assert bounded_validation.validate_detailed(_SCHEMA, {"s": "b"}) == (Verdict.TIMED_OUT, None)
    result = check_args(_SCHEMA, {"s": "b"})
    assert result == ArgsCheck(ArgsOutcome.TIMED_OUT, ArgsRefusal.CHECK_TIMED_OUT)
    assert result.detail is None
