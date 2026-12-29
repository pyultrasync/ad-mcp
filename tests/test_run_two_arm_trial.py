"""Hermetic tests for ``ad-mcp run-two-arm-trial``: both arms under one cap, with the verdict.

The upstream is the stdio stub and the model is a script, as in test_run_code_arm.py. No test
runs ``claude`` or opens a socket; every path is under tmp_path and every tool, question and
answer is invented. Model calls come in the order direct t1, code t1, direct t2, code t2, and
each scripted step costs 321 input tokens.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import test_run_code_arm as code_arm_tests
import test_run_direct_arm as direct_arm_tests
from test_e2e_serve_stdio_upstreams import OUTPUT, SCHEMA
from test_run_code_arm import GOOD, RAISES, _call, _program
from test_run_direct_arm import EXPECTED, Script, _fetch

from ad_mcp import arm_compare_report

PREFIX = "ad-mcp: run-two-arm-trial: "
ANSWER = {"answer": 42}
WRONG = _program("return 7")
C, N, A = "unfinished_cap_reached", "not_run", "answered"


class Bench(code_arm_tests.Bench):
    """The Code Mode arm's bench with the command swapped."""

    command = "run-two-arm-trial"

    def trial(
        self, script: Script, cap: int, *ids: str
    ) -> tuple[int, list[dict[str, Any]], dict[str, Any], str]:
        """Exit code, result lines, report line and stderr of one run over tasks ``ids``."""
        code, out, err = self.run(script, "--cap", str(cap), ids=ids)
        *results, report = [json.loads(line) for line in out.splitlines()]
        assert self.report() == {**report, "results": results}
        return code, results, report, err


@pytest.fixture
def bench(tmp_path, monkeypatch, capsys) -> Bench:
    made = Bench(tmp_path, monkeypatch, capsys)
    made.repin()
    return made


@pytest.mark.parametrize(
    ("replies", "verdict", "correct", "tokens"),
    [
        ([_fetch(42), ANSWER, GOOD], "pass", (1, 1), (642, 321)),
        ([_fetch(42), ANSWER, WRONG], "fail", (1, 0), (642, 321)),
        ([ANSWER, GOOD], "fail", (1, 1), (321, 321)),
        ([ANSWER, RAISES, RAISES, RAISES], "fail", (1, 0), (321, 963)),
    ],
    ids=["cheaper", "wrong_answer", "not_cheaper", "programs_failed"],
)
def test_verdict_over_finished_tasks(bench, replies, verdict, correct, tokens):
    """Fails if the verdict ignores correctness or tokens, or failed programs are left out."""
    script = Script(*replies)
    code, results, report, err = bench.trial(script, 200, "t1")
    assert (code, err) == (0, "")
    assert report["verdict"] == verdict
    assert report["correct"] == {"direct": correct[0], "code_mode": correct[1]}
    assert report["input_tokens"] == {"direct": tokens[0], "code_mode": tokens[1]}
    assert report["cap"] == 200
    assert report["stopped_at_cap"] is False
    assert report["compared_tasks"] == 1
    assert report["model_calls"]["total"] == len(script.prompts) == len(replies)
    assert [(r["arm"], r["task"], r["result"]) for r in results] == [
        ("direct", "t1", "correct" if correct[0] else "wrong"),
        ("code_mode", "t1", "correct" if correct[1] else "wrong"),
    ]
    assert EXPECTED not in json.dumps(script.prompts)


def test_only_the_code_mode_arm_is_offered_the_output_schema(bench):
    """Fails if the Code Mode arm of the trial lacks the declared output schema, or the direct
    arm's tool entries change."""
    script = Script(ANSWER, GOOD)
    assert bench.trial(script, 2, "t1")[0] == 0
    direct, code = script.prompts
    shown = {"description": "synthetic alpha fetch", "input_schema": SCHEMA}
    assert direct["tools"] == [{"name": "fetch", **shown}]
    assert code["tools"] == [{"name": "alpha/fetch", **shown, "output_schema": OUTPUT}]


def test_answers_are_scored_unmasked_in_both_arms(bench, monkeypatch):
    """Fails if an answer holding personal data is masked before it is kept or scored in either
    arm."""
    email = "jane.doe@example.com"
    monkeypatch.setattr(direct_arm_tests, "EXPECTED", email)
    bench.results(email)
    program = _program(_call(), 'return a["content"][0]["text"]')
    script = Script(_fetch(42), {"answer": email}, program)
    code, _, report, err = bench.trial(script, 3, "t1")
    assert (code, err) == (0, "")
    assert report["correct"] == {"direct": 1, "code_mode": 1}
    for arm in ("direct", "code_mode"):
        answers = (bench.out / arm / "answers.json").read_text(encoding="utf-8")
        assert json.loads(answers) == {"t1": email}


def test_no_task_finished_in_both_arms_is_never_a_pass(bench):
    """Fails if a failed model call counts as finished, or a verdict is given over no task."""
    code, results, report, err = bench.trial(Script((1, ""), GOOD), 9, "t1")
    assert (code, err) == (1, f"{PREFIX}unfinished_tasks\n")
    assert report["verdict"] == "no_compared_tasks"
    assert [r["result"] for r in results] == ["unfinished", "correct"]


@pytest.mark.parametrize(
    ("cap", "statuses", "verdict"),
    [
        (1, [C, N, N, N], "no_compared_tasks"),
        (2, [A, N, N, N], "no_compared_tasks"),
        (3, [A, N, C, N], "no_compared_tasks"),
        (4, [A, N, A, N], "fail"),
        (5, [A, C, A, N], "fail"),
        (6, [A, A, A, N], "fail"),
    ],
)
def test_one_cap_bounds_both_arms(bench, cap, statuses, verdict):
    """Fails if an arm has a cap of its own, a retry is not counted, or the arms do not take
    turns task by task."""
    script = Script(_fetch(42), ANSWER, RAISES, GOOD, _fetch(42), ANSWER, GOOD)
    code, results, report, err = bench.trial(script, cap, "t1", "t2")
    assert code == 1
    assert err.startswith(f"{PREFIX}cap_reached")
    assert len(script.prompts) == report["model_calls"]["total"] == cap
    assert report["stopped_at_cap"] is True
    assert report["verdict"] == verdict
    assert [(r["arm"], r["task"]) for r in results] == [
        ("direct", "t1"),
        ("direct", "t2"),
        ("code_mode", "t1"),
        ("code_mode", "t2"),
    ]
    assert [r["status"] for r in results] == statuses
    assert [r["result"] for r in results] == [
        "correct" if status == A else "unfinished" for status in statuses
    ]


def test_a_cap_used_up_by_the_last_task_did_not_stop_the_run(bench):
    """Fails if a finished run is reported as stopped because its last call used up the cap."""
    code, _, report, err = bench.trial(Script(_fetch(42), ANSWER, GOOD), 3, "t1")
    assert (code, err) == (0, "")
    assert report["verdict"] == "pass"
    assert report["stopped_at_cap"] is False


@pytest.mark.parametrize("cap", [[], ["--cap=201"], ["--cap=0"], ["--cap=-1"], ["--cap=x"]])
def test_missing_or_too_large_cap_is_refused(bench, cap):
    """Fails if a run with no usable cap opens an upstream, calls the model or writes output."""
    script = Script()
    code, out, err = bench.run(script, *cap)
    assert (code, out) == (2, "")
    assert err == f"{PREFIX}cap_invalid: --cap must be a whole number from 1 to 200\n"
    bench.assert_nothing_started(script)


def test_the_verdict_command_keeps_its_own_limit():
    """Fails if the trial's limit of 200 loosens the default limit of 60."""
    assert arm_compare_report.parse_cap("60") == 60
    with pytest.raises(arm_compare_report.ReportError):
        arm_compare_report.parse_cap("61")
    with pytest.raises(arm_compare_report.ReportError):
        arm_compare_report.build_report([], [], cap=61, stopped_at_cap=False)


def test_non_production_must_be_stated(bench):
    """Fails if the command runs without the operator's statement."""
    bench.stated = False
    script = Script()
    code, out, err = bench.run(script, "--cap", "3")
    assert (code, out) == (2, "")
    assert err.startswith(f"{PREFIX}non_production_not_stated: ")
    bench.assert_nothing_started(script)


def test_each_arm_keeps_its_own_outputs(bench):
    """Fails if the arms share an output file, or a file is missing or readable by others."""
    assert bench.trial(Script(_fetch(42), ANSWER, GOOD), 3, "t1")[0] == 0
    modes = {
        path.relative_to(bench.out).as_posix(): path.stat().st_mode & 0o777
        for path in bench.out.rglob("*")
        if path.is_file()
    }
    names = ("answers.json", "record.jsonl", "report.json")
    expected = [
        "report.json",
        *(f"{arm}/{name}" for arm in ("direct", "code_mode") for name in names),
        "code_mode/programs.json",
        "code_mode/programs/task-1-program-1.py",
    ]
    assert modes == dict.fromkeys(expected, 0o600)
