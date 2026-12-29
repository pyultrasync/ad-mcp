"""Hermetic tests for ``ad-mcp run-code-arm``: the Code Mode arm of a task file.

The upstream is the stdio stub and the model is a script, as in test_run_direct_arm.py; the
programs really run on Monty. No test runs ``claude`` or opens a socket; every path is under
tmp_path and every tool, question and answer is invented.
"""

from __future__ import annotations

import ast
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
import test_mcp_server_upstream_tools as served
import test_run_direct_arm as direct
from test_e2e_serve_stdio_upstreams import SCHEMA, _tool
from test_non_attended_faces_refusal_pins import _declare_stub
from test_run_direct_arm import EXPECTED, RESULT_MARK, Script
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls

from ad_mcp import code_arm, contract, kept_programs, mcp_server, monty_executor, spend_ledger

FLAG = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"


def _program(*lines: str) -> dict[str, str]:
    return {"code": "def run(tools, args):\n" + "".join(f"    {line}\n" for line in lines)}


def _call(tool: str = "alpha/fetch", n: int = 42) -> str:
    return f'a = tools.call("{tool}", {{"n": {n}}})'


GOOD = _program(_call(), 'return a["structuredContent"]["n"]')
RAISES = _program('raise ValueError("SENTINEL-RAISED-7734")')


class Bench(direct.Bench):
    """The direct arm's bench with the command swapped."""

    command = "run-code-arm"
    stated = True
    upstream = "alpha"

    def main(self, argv: list[str]) -> tuple[int, str, str]:
        if argv[0] == "run-direct-arm":
            stated = ["--non-production"] if self.stated and self.command != argv[0] else []
            argv = [self.command, *argv[1:], *stated]
        return super().main(argv)

    def write_tasks(self, *ids: str) -> None:
        super().write_tasks(*ids)
        doc = json.loads(self.tasks.read_text(encoding="utf-8"))
        for task in doc["tasks"]:
            task["upstream"] = self.upstream
        self.tasks.write_text(json.dumps(doc), encoding="utf-8")

    def programs(self) -> list[dict[str, Any]]:
        return json.loads((self.out / "programs.json").read_text(encoding="utf-8"))["programs"]

    def outcomes(self) -> list[tuple[str, str | None]]:
        return [(row["outcome"], row["error_type"]) for row in self.programs()]

    def entry(self) -> tuple[str, int, int]:
        (entry,) = self.report()["tasks"]
        return entry["status"], entry["model_calls"], entry["tool_calls"]

    def results(self, text: str) -> None:
        result = {"content": [{"type": "text", "text": text}], "structuredContent": {"n": 42}}
        path = self.root / "alpha" / "results.json"
        path.write_text(json.dumps({"fetch": result}), encoding="utf-8")

    def checked(self) -> list[str]:
        argv = ["check-real-upstream-tasks", str(self.tasks), "--answers"]
        _, out, _ = self.main([*argv, str(self.out / "answers.json")])
        return [json.loads(line)["result"] for line in out.splitlines()]

    def assert_nothing_started(self, script: Script) -> None:
        assert script.prompts == []
        assert not self.opened()
        assert not self.out.exists()


@pytest.fixture
def bench(tmp_path, monkeypatch, capsys) -> Bench:
    made = Bench(tmp_path, monkeypatch, capsys)
    made.repin()
    return made


def test_returned_value_is_the_answer_in_the_direct_arms_form(bench):
    """Fails if printed text becomes the answer or leaks, or the results form differs."""
    bench.results(RESULT_MARK)
    shown = 'print(a["content"][0]["text"])'
    script = Script(_program(_call(), shown, 'return a["structuredContent"]["n"]'))
    code, out, err = bench.run(script, "--cap", "3")
    assert (code, err) == (0, "")
    assert bench.answers() == {"t1": 42}
    assert bench.checked() == ["pass"]
    assert bench.entry() == ("answered", 1, 1)
    assert bench.report()["tasks"] == [json.loads(out)]
    assert [t["name"] for t in script.prompts[0]["tools"]] == ["alpha/fetch"]
    written = [p.read_text(encoding="utf-8") for p in bench.out.rglob("*") if p.is_file()]
    assert len(written) == 5
    assert all(RESULT_MARK not in text for text in (*written, out, err))
    report = bench.report()
    bench.command, bench.out = "run-direct-arm", bench.tmp_path / "direct"
    assert bench.run(Script({"answer": 42}), "--cap", "3")[0] == 0
    assert set(bench.report()) == set(report)
    assert set(bench.report()["tasks"][0]) == set(report["tasks"][0])


def test_declared_output_schema_is_offered_beside_the_input_schema(tmp_path, monkeypatch, capsys):
    """Fails if a declared output schema is missing or altered, a tool without one gets an entry,
    or the note about it is not stated."""
    declared_schema = {
        "type": "object",
        "properties": {"synthetic_total": {"type": "integer", "description": "synthetic total"}},
        "required": ["synthetic_total"],
    }
    plain = _tool("synthetic plain")
    del plain["outputSchema"]
    tools = {
        "fetch": {**_tool("synthetic fetch"), "outputSchema": declared_schema},
        "plain": plain,
    }
    declared = {"fetch": {"read_only": True}, "plain": {"read_only": True}}
    bench = Bench(tmp_path, monkeypatch, capsys, tools=tools, declared=declared)
    bench.repin()
    script = Script(_program("return 42"))
    assert bench.run(script, "--cap", "1")[0] == 0
    assert script.prompts[0]["tools"] == [
        {
            "name": "alpha/fetch",
            "description": "synthetic fetch",
            "input_schema": SCHEMA,
            "output_schema": declared_schema,
        },
        {"name": "alpha/plain", "description": "synthetic plain", "input_schema": SCHEMA},
    ]
    expected = code_arm.CODE_INSTRUCTIONS + code_arm.OUTPUT_SCHEMA_NOTE
    assert script.prompts[0]["code_instructions"] == expected


def test_prompt_is_unchanged_when_no_output_schema_is_declared(tmp_path, monkeypatch, capsys):
    """Fails if a tool with no output schema changes anything in the prompt."""
    plain = _tool("synthetic fetch")
    del plain["outputSchema"]
    declared = {"fetch": {"read_only": True}}
    bench = Bench(tmp_path, monkeypatch, capsys, tools={"fetch": plain}, declared=declared)
    bench.repin()
    script = Script(_program("return 42"))
    assert bench.run(script, "--cap", "1")[0] == 0
    assert script.prompts[0] == {
        "request": "write_code",
        "user_request": "question t1",
        "tools": [
            {"name": "alpha/fetch", "description": "synthetic fetch", "input_schema": SCHEMA}
        ],
        "tool_results": [],
        "code_instructions": code_arm.CODE_INSTRUCTIONS,
        "previous_run_failure": None,
    }


def test_only_failed_programs_are_retried_at_most_twice(bench):
    """Fails if a task gets a fourth program, or the retry is not told the error type and line only."""
    script = Script(RAISES, RAISES, RAISES)
    code, _, err = bench.run(script, "--cap", "9")
    assert (code, err) == (1, "ad-mcp: run-code-arm: unfinished_tasks\n")
    assert bench.entry() == ("program_failed", 3, 0)
    assert [p["previous_run_failure"] for p in script.prompts] == [None, *["ValueError at line 2"] * 2]
    assert bench.answers() == {}
    bench.out = bench.tmp_path / "out2"
    assert bench.run(Script(RAISES, GOOD), "--cap", "9")[0] == 0
    assert bench.entry() == ("answered", 2, 1)
    assert bench.outcomes() == [("failed", "ValueError"), ("finished", None)]


def test_wrong_answer_is_not_retried_and_nothing_expected_is_sent(bench):
    """Fails if the scorer's verdict or an expected value reaches the model."""
    script = Script(_program("return 7"))
    assert bench.run(script, "--cap", "9")[0] == 0
    assert bench.entry() == ("answered", 1, 0)
    assert bench.checked() == ["fail"]
    assert EXPECTED not in json.dumps(script.prompts)
    (row,) = bench.programs()
    assert row["kept_name"] is not None


@pytest.mark.parametrize(
    ("cap", "reason"),
    [([], "cap_missing"), *(([f"--cap={c}"], "cap_invalid") for c in ("0", "-1", "x"))],
)
def test_cap_is_required(bench, cap, reason):
    """Fails if a run with no usable cap opens an upstream, calls the model or writes output."""
    script = Script()
    code, out, err = bench.run(script, *cap)
    assert (code, out) == (2, "")
    assert err.startswith(f"ad-mcp: run-code-arm: {reason}: ")
    bench.assert_nothing_started(script)


def test_cap_counts_retries_across_the_run(bench):
    """Fails if a retry is not counted, or a task starts with no model call left."""
    script = Script(RAISES, RAISES)
    assert bench.run(script, "--cap", "2", ids=("t1", "t2"))[0] == 1
    assert len(script.prompts) == bench.report()["model_calls"] == bench.report()["cap"] == 2
    statuses = [e["status"] for e in bench.report()["tasks"]]
    assert statuses == ["unfinished_cap_reached", "not_run"]
    assert bench.checked() == ["missing", "missing"]


def test_non_production_must_be_stated(bench):
    """Fails if the command runs without the operator's statement."""
    bench.stated = False
    script = Script()
    code, out, err = bench.run(script, "--cap", "3")
    assert (code, out) == (2, "")
    assert err.startswith("ad-mcp: run-code-arm: non_production_not_stated: ")
    bench.assert_nothing_started(script)


def test_programs_are_saved_and_finished_ones_kept(bench):
    """Fails if a program cannot be matched to its task, its file or its kept entry."""
    script = Script(RAISES, GOOD, _program("return 7"))
    assert bench.run(script, "--cap", "9", ids=("t1", "t2"))[0] == 0
    rows = bench.programs()
    assert [(r["task"], r["attempt"]) for r in rows] == [("t1", 1), ("t1", 2), ("t2", 1)]
    assert [r["kept_name"] is None for r in rows] == [True, False, False]
    for row in rows:
        path = bench.out / row["file"]
        assert contract.code_sha256(path.read_text(encoding="utf-8")) == row["code_sha256"]
        assert path.stat().st_mode & 0o777 == 0o600
        attempts = _events(bench.out / "record.jsonl", "attempt")
        assert row["record_task_id"] in {e["task_id"] for e in attempts}
        if row["kept_name"] is not None:
            root = kept_programs.store_root()
            kept = kept_programs.load(root, row["kept_name"], kept_programs.VERSION)
            assert kept["trust_tier"] == "generated_unreviewed"
            assert kept["code_sha256"] == row["code_sha256"]
    assert (bench.out / "programs.json").stat().st_mode & 0o777 == 0o600


def test_undeclared_upstream_is_refused_before_any_prompt(bench):
    """Fails if a task on an upstream not declared allowed for code runs starts."""
    bench.upstream = "beta"
    script = Script()
    code, _, err = bench.run(script, "--cap", "3")
    assert code == 2
    assert err == "ad-mcp: run-code-arm: real_task_upstream_not_code_runs_allowed\n"
    bench.assert_nothing_started(script)
    assert not (bench.root / "beta" / "pid").exists()


def test_unpinned_upstream_has_no_admitted_tools(tmp_path, monkeypatch, capsys):
    """Fails if a tool with no recorded pin is offered to the model."""
    bench = Bench(tmp_path, monkeypatch, capsys)
    script = Script()
    code, _, err = bench.run(script, "--cap", "3")
    assert (code, err) == (2, "ad-mcp: run-code-arm: no_admitted_tools\n")
    assert script.prompts == []
    assert not bench.out.exists()


@pytest.mark.parametrize(
    ("line", "reason", "sent"),
    [
        (_call("alpha/save"), "code_run_write_attempted", 0),
        (_call("alpha/annotated"), "code_run_tool_not_read_only", 0),
        (_call("alpha/absent"), "code_run_pin_mismatch", 0),
        (_call("alpha/changed"), "code_run_pin_mismatch", 0),
        (_call("beta/fetch"), "code_run_upstream_not_configured", 0),
        ('a = tools.call("alpha/" + "fetch", {"n": 1})', "wrap_tool_name_not_static", 0),
        (f"for i in range(51): {_call()}", "code_run_call_limit_exceeded", 50),
    ],
)
def test_rule_11_refusals_reach_no_server(tmp_path, monkeypatch, capsys, line, reason, sent):
    """Fails if a program's call outside rule 11 is sent, even with writes switched on."""
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    tools = {n: _tool(f"synthetic {n}") for n in ("fetch", "save", "annotated", "changed")}
    declared = {n: {"read_only": n != "save"} for n in ("fetch", "save", "changed")}
    bench = Bench(tmp_path, monkeypatch, capsys, tools=tools, declared=declared)
    bench.repin()
    script = Script(_program(line, "return 42"))

    def change_listing(argv: list[str], prompt: str, timeout_s: float) -> tuple[int, str]:
        listed = {**tools, "changed": _tool("synthetic changed, after the prompt")}
        (bench.root / "alpha" / "tools.json").write_text(json.dumps(listed), encoding="utf-8")
        return script(argv, prompt, timeout_s)

    assert bench.run(change_listing, "--cap", "1")[0] == 1
    assert {t["name"] for t in script.prompts[0]["tools"]} == {"alpha/fetch", "alpha/changed"}
    assert bench.entry() == ("unfinished_cap_reached", 1, sent)
    outcome = "not_run" if reason == "wrap_tool_name_not_static" else "failed"
    assert bench.outcomes() == [(outcome, reason)]
    assert bench.programs()[0]["kept_name"] is None
    assert _calls(bench.root, "alpha") == "fetch\n" * sent
    assert not (bench.root / "beta" / "pid").exists()
    assert bench.answers() == {}


def test_calls_count_against_the_total_across_runs(tmp_path, monkeypatch, capsys):
    """Fails if a program's calls escape the upstream's call total across runs."""
    bench = Bench(tmp_path, monkeypatch, capsys)
    config = tmp_path / "external-server.json"
    doc = json.loads(config.read_text(encoding="utf-8"))
    doc["servers"]["alpha"]["code_call_bound"] = 1
    config.write_text(json.dumps(doc), encoding="utf-8")
    bench.repin()
    assert bench.run(Script(GOOD), "--cap", "1")[0] == 0
    assert spend_ledger.count("alpha") == 1
    bench.out = tmp_path / "out2"
    assert bench.run(Script(GOOD), "--cap", "1")[0] == 1
    assert bench.outcomes() == [("failed", spend_ledger.REFUSAL_REASON)]
    assert _calls(bench.root, "alpha") == "fetch\n"


@pytest.mark.parametrize("flag", ["", "1"])
def test_record_and_reports_hold_no_value(bench, flag):
    """Fails if the synthetic opt-in changes anything, or a value reaches a value-free output."""
    bench.monkeypatch.setenv(FLAG, flag)
    bench.results(RESULT_MARK)
    good = _program(_call(n=direct.ARG_MARK), 'return a["content"][0]["text"]')
    code, out, err = bench.run(Script(RAISES, good), "--cap", "3")
    assert code == 0
    assert bench.answers() == {"t1": RESULT_MARK}
    attempts = _events(bench.out / "record.jsonl", "attempt")
    assert [(e["executor"], e["code_origin"]) for e in attempts] == [
        ("monty_executor", "model_written")
    ] * 2
    names = ("record.jsonl", "report.json", "programs.json")
    kept = [(bench.out / name).read_text(encoding="utf-8") for name in names]
    for mark in (str(direct.ARG_MARK), RESULT_MARK, "SENTINEL-RAISED-7734", "question t1"):
        assert all(mark not in text for text in (*kept, out, err))


@pytest.mark.parametrize("value", [{1, 2}, "\ud800"], ids=["set", "lone_surrogate"])
def test_return_that_is_not_json_is_a_failed_program(bench, value):
    """Fails if a value answers.json cannot hold stops the run or is taken as an answer."""
    sandbox = monty_executor.run

    def swap_first(**kwargs: Any) -> Any:
        # Monty turns a surrogate in the source into U+FFFD, so that value is put in here.
        bench.monkeypatch.setattr(monty_executor, "run", sandbox)
        return dataclasses.replace(sandbox(**kwargs), value=value)

    if isinstance(value, str):
        bench.monkeypatch.setattr(monty_executor, "run", swap_first)
    script = Script(_program(_call(), f"return {value!r}"), GOOD)
    assert bench.run(script, "--cap", "3")[0] == 0
    assert script.prompts[1]["previous_run_failure"] == "return_not_json"
    assert bench.outcomes() == [("failed", "return_not_json"), ("finished", None)]
    assert bench.entry() == ("answered", 2, 2)
    assert bench.answers() == {"t1": 42}


def test_code_nested_too_deeply_is_a_failed_program(bench):
    """Fails if code the parser gives up on stops the run."""
    script = Script(_program("return " + "-" * 100_000 + "1"), GOOD)
    assert bench.run(script, "--cap", "3")[0] == 0
    assert bench.outcomes() == [("not_run", "wrap_not_parseable"), ("finished", None)]


def test_upstream_lost_after_the_prompt_stops_the_run(bench):
    """Fails if the run goes on without its upstream, or loses the model call it spent."""
    script = Script(GOOD)

    def lose_upstream(argv: list[str], prompt: str, timeout_s: float) -> tuple[int, str]:
        (bench.root / "alpha" / "tools.json").unlink()
        return script(argv, prompt, timeout_s)

    code, out, err = bench.run(lose_upstream, "--cap", "3")
    assert (code, out) == (2, "")
    assert err.startswith("ad-mcp: run-code-arm: transport_failed: ")
    assert bench.entry() == ("not_run", 1, 0)
    assert bench.outcomes() == [("not_run", None)]


def test_no_served_face_lists_or_runs_the_command(tmp_path, monkeypatch):
    """Fails if a served face offers the command, or a module but the CLI imports the arm."""
    _, calls_log = _declare_stub(tmp_path, monkeypatch)

    async def scenario(client):
        listed = [t.name for t in (await client.list_tools()).tools]
        names = ("run-code-arm", "run_code_arm")
        return listed, [await client.call_tool(n, GOOD) for n in names]

    ((listed, results),) = served._through_cli(tmp_path, monkeypatch, scenario)
    assert listed == ["alpha__fetch", mcp_server.KEPT_RUN_TOOL, *mcp_server.KEPT_TOOLS]
    assert [(r.is_error, r.content[0].text) for r in results] == [
        (True, "tool_not_in_capability")
    ] * 2
    assert not calls_log.exists()
    importing = {
        path.name
        for path in Path(mcp_server.__file__).parent.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.alias) and node.name.split(".")[-1] == "code_arm")
        or (isinstance(node, ast.ImportFrom) and node.module == "ad_mcp.code_arm")
    }
    assert importing == {"cli.py"}


def test_dry_run_calls_no_model(bench):
    """Fails if the dry-run choice runs the model command."""

    def refuse(*_: Any) -> tuple[int, str]:
        raise AssertionError("the model command ran")

    assert bench.run(refuse, "--cap", "9", model="dry-run")[0] == 1
    assert bench.entry() == ("program_failed", 3, 0)
    assert bench.outcomes() == [("not_run", "wrap_no_entrypoint")] * 3
