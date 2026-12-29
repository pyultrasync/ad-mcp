"""Hermetic tests: a failed program is reported with the line of its own text where it failed.

The programs really run on Monty. The upstream is the stdio stub and the model is a script, as in
test_run_code_arm.py; every path is under tmp_path and all data is invented. In a ``_program`` the
first body line is line 2.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_rerun_kept_program import _kept, _rerun
from test_run_attended_code import _run
from test_run_code_arm import FLAG, GOOD, Bench, _call, _program
from test_run_direct_arm import Script
from test_run_operation import _events
from test_run_session_code import _write_submission

from ad_mcp import cli, external_admission, monty_executor, record, runner
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Gateway

ATTENDED = "ad-mcp: run-attended-code: failed: "
KINDS = external_admission.TransportKind
FAILS_ON_3 = _program("x = 1", 'raise ValueError("synthetic")')
RETURNS = _program("return 1")


@pytest.fixture
def bench(tmp_path, monkeypatch, capsys) -> Bench:
    made = Bench(tmp_path, monkeypatch, capsys)
    made.repin()
    return made


def _both(bench: Bench, program: dict[str, str]) -> tuple[str, str, str]:
    """The failure text the model is sent, the one run-attended-code prints, and everything both
    commands printed."""
    # Under a patch that fails every program, the third program is asked for too.
    script = Script(program, RETURNS, RETURNS)
    _, arm_out, arm_err = bench.run(script, "--cap", "9")
    assert script.prompts[0]["previous_run_failure"] is None
    code, _ = _run(bench.tmp_path, program["code"])
    captured = bench.capsys.readouterr()
    assert (code, captured.out) == (1, "")
    assert captured.err.startswith(ATTENDED)
    shown = captured.err.removeprefix(ATTENDED).removesuffix("\n")
    printed = arm_out + arm_err + captured.err
    return script.prompts[1]["previous_run_failure"], shown, printed


INDEXED = "list indices must be integers or slices, not str"


@pytest.mark.parametrize(
    ("lines", "kinds"),
    [
        ([_call(), 'return a["content"]["n"]'], "list was indexed with str"),
        (["x = 1", 'return x + "a"'], "+ was applied to int and str"),
        (["x = None", "return x < 1"], "< was applied to NoneType and int"),
        (["x = None", 'return x["a"]'], "NoneType was indexed"),
        (["x = 5", "return [y for y in x]"], "int was iterated over"),
        (["x = 'a'", "return x + 1"], "+ was applied to str and int"),
        (["x = 'a'", "return x['b']"], "str was indexed with str"),
    ],
)
def test_wrong_shape_kinds_reach_only_the_retry(bench, lines, kinds):
    """Fails if the retry lacks the value kinds, or they are shown, recorded or saved."""
    sent, shown, printed = _both(bench, _program(*lines))
    assert sent == f"TypeError at line 3: {kinds}"
    assert shown == "TypeError at line 3"
    saved = [path for path in bench.out.rglob("*") if path.is_file()]
    texts = [printed] + [path.read_text() for path in saved + _records(bench)]
    for text in texts:
        for leaked in (kinds, "indices must", "unsupported operand", "object is"):
            assert leaked not in text


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        pytest.param(
            ["x = 1", f'raise TypeError("{INDEXED}")'], "TypeError at line 3", id="own_raise"
        ),
        pytest.param(
            ["try:", '    [1]["a"]', "except TypeError as e:", "    raise e"],
            "TypeError at line 5",
            id="reraise",
        ),
        pytest.param(
            [
                "try:",
                f'    raise TypeError("{INDEXED}")',
                "finally:",
                '    x = {"k": 1}["k"]',
            ],
            "TypeError at line 5",
            id="finally",
        ),
        pytest.param(["x = {}", 'return x["SENTINEL"]'], "KeyError at line 3", id="key"),
        pytest.param(["x = [1]", "return x.SENTINEL"], "AttributeError at line 3", id="attribute"),
        pytest.param(
            [_call(), 'return int(a["content"][0]["text"])'],
            "ValueError at line 3",
            id="conversion",
        ),
        pytest.param(
            ["class SENTINEL:", "    pass", 'return SENTINEL()["a"]'],
            "TypeError at line 4",
            id="class",
        ),
        pytest.param(
            ["class list:", "    pass", 'return list()["a"]'],
            "TypeError at line 4",
            id="class_named_list",
        ),
        pytest.param(
            ['x = type("SENTINEL", (), {})', "return [1][x()]"],
            "TypeError at line 3",
            id="type_call",
        ),
        pytest.param(
            ["x = [1]", 'return "a".split(5)'], "TypeError at line 3", id="unrecognised"
        ),
    ],
)
def test_other_failures_reach_the_retry_as_type_and_line_only(bench, lines, expected):
    """Fails if any other failure, or one of uncertain origin, gains kinds or message text."""
    bench.results("SENTINEL")
    sent, shown, _ = _both(bench, _program(*lines))
    assert sent == shown == expected


def test_failed_call_that_copies_the_interpreter_wording_has_no_kinds(bench, monkeypatch):
    """Fails if a failed tool call's message is read as the interpreter's own wrong-shape one."""
    _patch_call(monkeypatch, TypeError(INDEXED))
    sent, shown, _ = _both(bench, _program(_call(), "return a"))
    assert sent == shown == "TypeError at line 2"


def _records(bench: Bench) -> list[Path]:
    return [bench.out / "record.jsonl", bench.tmp_path / "r.jsonl"]


def _patch_call(monkeypatch, error: Exception) -> None:
    def _fail(self, *args, **kwargs):
        raise error

    monkeypatch.setattr(Gateway, "call", _fail)


def _patch_no_line(monkeypatch) -> None:
    result = ExecutionResult("timeout", error_type="timeout")
    monkeypatch.setattr(monty_executor, "run", lambda *args, **kwargs: result)


def _exit_code(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    return stopped.value.code


def _json_lines(out: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in out.splitlines()]


def test_own_error_names_its_line(bench):
    """Fails if an error raised by the program is shown without its line, or with another one."""
    sent, shown, _ = _both(bench, FAILS_ON_3)
    assert (sent, shown) == ("ValueError at line 3",) * 2


def test_helper_error_names_the_inner_line(bench):
    """Fails if an error inside a helper is placed at the helper's call site."""
    program = _program("def helper(x):", "    y = x", "    return y / 0", "return helper(1)")
    sent, shown, _ = _both(bench, program)
    assert (sent, shown) == ("ZeroDivisionError at line 4",) * 2


@pytest.mark.parametrize(
    "call",
    [
        [_call()],
        ["a = tools.call(", '    "alpha/fetch",', '    {"n": 42},', ")"],
    ],
    ids=["one_line", "several_lines"],
)
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ValueError("synthetic"), "ValueError"),
        (
            external_admission.ExternalCallError(KINDS.CONNECTION_CLOSED),
            KINDS.CONNECTION_CLOSED.value,
        ),
    ],
    ids=["plain", "typed"],
)
def test_failed_call_names_the_first_line_of_the_call(bench, monkeypatch, call, error, reason):
    """Fails if a failed tool call is placed in the prelude or inside the call's own lines."""
    _patch_call(monkeypatch, error)
    sent, shown, _ = _both(bench, _program("x = 1", *call, "return a"))
    assert (sent, shown) == (f"{reason} at line 3",) * 2


def test_refused_call_names_its_line_and_the_record_keeps_the_bare_reason(bench):
    """Fails if a refused call has no line, or the line reaches the refusal event."""
    program = _program("x = 1", _call("alpha/absent"), "return a")
    sent, shown, _ = _both(bench, program)
    assert (sent, shown) == ("code_run_pin_mismatch at line 3",) * 2
    for path in _records(bench):
        assert [e["error_type"] for e in _events(path, "refusal")] == ["code_run_pin_mismatch"]


def test_failure_with_no_line_is_shown_as_before(bench, monkeypatch):
    """Fails if a failure with no line shows anything but the bare error type."""
    _patch_no_line(monkeypatch)
    sent, shown, _ = _both(bench, GOOD)
    assert (sent, shown) == ("timeout", "timeout")


def _unused(name: str, args: dict[str, Any]) -> dict[str, Any]:
    raise AssertionError("no tool call is expected")


def _direct(code: str, tool_caller=_unused, timeout_s: float = 10.0) -> ExecutionResult:
    return monty_executor.run(code, "run", {}, tool_caller, timeout_s)


def test_timeout_has_no_line():
    """Fails if an endless loop is given a line."""
    result = _direct("def run(tools, args):\n    while True:\n        pass\n", timeout_s=0.2)
    assert (result.outcome, result.error_type, result.error_line) == ("timeout", "timeout", None)


@pytest.mark.parametrize("end", ["", "\n"], ids=["no_final_newline", "final_newline"])
@pytest.mark.parametrize(
    ("code", "error_type"),
    [
        ("def other(tools, args):\n    return 1", "NameError"),
        ("def run(tools, args):\n    return (1", "SyntaxError"),
    ],
    ids=["missing_entrypoint", "unclosed_parenthesis"],
)
def test_failure_outside_the_program_has_no_line(code, error_type, end):
    """Fails if a failure the sandbox places after the program is reported as a program line."""
    result = _direct(code + end)
    assert (result.outcome, result.error_type, result.error_line) == ("error", error_type, None)


@pytest.mark.parametrize("end", ["", "\n"], ids=["no_final_newline", "final_newline"])
@pytest.mark.parametrize(
    ("code", "line"),
    [
        ("def run(tools, args):\n    return 1 / 0", 2),
        ("x = 1 / 0\ndef run(tools, args):\n    return x", 1),
        ("def run(tools, args):\n    x = = 1\n    return x", 2),
        ("def run(tools, args):\n\n    x = 1\n    return missing", 4),
        ('def run(tools, args):\n    return tools.call("alpha/fetch", {})', 2),
        ('def run(tools, args):\n    x = " \f"\n    return x + 1', 3),
        ("def run(tools, args):\n    return run(tools, args)", 2),
    ],
    ids=["last", "module", "syntax", "name", "call", "separators", "recursion"],
)
def test_reported_line_is_inside_the_program(code, line, end):
    """Fails if a reported line is wrong or outside 1..the program's line count."""

    def _fail(name, args):
        raise ValueError("synthetic")

    result = _direct(code + end, _fail)
    assert result.outcome == "error"
    assert 1 <= result.error_line <= code.count("\n") + 1
    assert result.error_line == line


@pytest.mark.parametrize(
    "last", ["return 1 / 0", 'return tools.call("alpha/second", {})'], ids=["own", "call"]
)
def test_caught_failure_gets_no_line_from_a_later_one(last):
    """Fails if the first, caught typed reason is shown with the line of a different failure."""
    kinds = {"alpha/first": KINDS.CONNECTION_CLOSED, "alpha/second": KINDS.TIMEOUT}
    called = []

    def _fail(name, args):
        called.append(name)
        raise external_admission.ExternalCallError(kinds[name])

    program = _program(
        "try:", '    tools.call("alpha/first", {})', "except Exception:", "    pass", last
    )
    result = _direct(program["code"], _fail)
    assert called == (["alpha/first", "alpha/second"] if "second" in last else ["alpha/first"])
    assert result.outcome == "error"
    assert result.error_type == KINDS.CONNECTION_CLOSED.value
    assert result.error_line is None


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value).union(*(_keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_keys(v) for v in value))
    return set()


def test_no_value_message_or_source_text_is_shown_or_recorded(bench):
    """Fails if an argument, a result, a message or source text leaves with the line, or a record
    event carries a line."""
    argument, result = 88120417, "SENTINEL-RESULT-8813"
    message, comment = "SENTINEL-MESSAGE-8814", "SENTINEL-COMMENT-8815"
    bench.results(result)
    program = _program(
        _call(n=argument),
        'text = a["content"][0]["text"]',
        f'raise ValueError("{message}" + text)  # {comment}',
    )
    sent, shown, printed = _both(bench, program)
    assert (sent, shown) == ("ValueError at line 4",) * 2
    texts = [sent, printed, *(p.read_text(encoding="utf-8") for p in _records(bench))]
    for marker in (str(argument), result, message, comment):
        assert all(marker not in text for text in texts), marker
    for path in _records(bench):
        events = record.read(path)
        assert [e["outcome"] for e in events if e["kind"] == "tool_call"] == ["ok"]
        assert not _keys(events) & {"line", "error_line"}
        assert "at line" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("line", [3, None])
def test_attended_need_reports_the_line(bench, monkeypatch, line):
    """Fails if the --need JSON line lacks the integer line, changes its reason, or has a line
    key when there is none."""
    reason = "ValueError"
    if line is None:
        _patch_no_line(monkeypatch)
        reason = "timeout"
    path = bench.tmp_path / "need.py"
    path.write_text(FAILS_ON_3["code"], encoding="utf-8")
    argv = ["run-attended-code", "--record", str(bench.tmp_path / "r.jsonl")]
    for need in ("first", "second"):
        argv += ["--need", need, str(path)]
    assert _exit_code(argv) == 1
    captured = bench.capsys.readouterr()
    (row,) = _json_lines(captured.out)
    assert (row["outcome"], row["reason"]) == ("failed", reason)
    if line is None:
        assert "line" not in row
        assert captured.err == f"{ATTENDED}timeout\n"
    else:
        assert type(row["line"]) is int
        assert row["line"] == line
        assert captured.err == f"{ATTENDED}ValueError at line 3\n"


def test_kept_rerun_reports_the_line(bench):
    """Fails if a kept program that fails on a rerun is shown without its line."""
    program = _program(
        'a = tools.call("alpha/fetch", {"n": args["n"]})',
        'return 1 / a["structuredContent"]["n"]',
    )
    assert _run(bench.tmp_path, program["code"], "--arg=n=1")[0] == 0
    bench.capsys.readouterr()
    name, _ = _kept(bench.tmp_path)
    code, _ = _rerun(bench.tmp_path, name, "--arg=n=0")
    captured = bench.capsys.readouterr()
    assert (code, captured.out) == (1, "")
    assert captured.err == f"{ATTENDED}ZeroDivisionError at line 3\n"


def test_submitted_code_reports_the_line(tmp_path, monkeypatch, capsys):
    """Fails if run-submitted-code shows a failure without its line."""
    monkeypatch.setenv(FLAG, "1")
    path = _write_submission(tmp_path, "a", FAILS_ON_3["code"])
    argv = ["run-submitted-code", str(path), "--record", str(tmp_path / "r.jsonl")]
    assert _exit_code(argv) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "ad-mcp: run-submitted-code failed: ValueError at line 3\n"


@pytest.mark.parametrize("line", [3, None])
def test_session_code_reports_the_line(tmp_path, monkeypatch, capsys, line):
    """Fails if a run-session-code JSON line lacks the integer line, changes its reason, or has a
    line key when there is none."""
    monkeypatch.setenv(FLAG, "1")
    reason = "ValueError"
    if line is None:
        _patch_no_line(monkeypatch)
        reason = "timeout"
    argv = ["run-session-code", "--record", str(tmp_path / "r.jsonl")]
    for need in ("a", "b"):
        path = _write_submission(tmp_path, need, FAILS_ON_3["code"])
        argv += ["--need", need, str(path)]
    assert _exit_code(argv) == 1
    rows = _json_lines(capsys.readouterr().out)
    assert [(row["outcome"], row["reason"]) for row in rows] == [("failed", reason)] * 2
    if line is None:
        assert all("line" not in row for row in rows)
    else:
        assert [(type(row["line"]), row["line"]) for row in rows] == [(int, line)] * 2


def test_failure_text():
    """Fails if the text changes with no line, or does not name a given one."""
    assert runner.failure_text("ValueError", None) == "ValueError"
    assert runner.failure_text("ValueError", 3) == "ValueError at line 3"
