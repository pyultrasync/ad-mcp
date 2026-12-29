"""Hermetic tests for ``ad-mcp run-direct-arm``: the direct tool call arm of a task file.

The upstream is the stdio stub (tests/fixtures/stdio_upstream_stub.py) and the model is a script
in place of ``CommandClient._run_command``. No test runs ``claude`` or opens a socket; every path
is under tmp_path and every tool, question and answer is invented.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_e2e_serve_stdio_upstreams import _tool
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls, _repin, _setup

from ad_mcp import cli, cs_task_replay, direct_arm, model_client

EXPECTED = "SENTINEL-EXPECTED-7731"
ARG_MARK = 77310042
RESULT_MARK = "SENTINEL-RESULT-7732"
ERROR_MARK = "SENTINEL-ERROR-7733"
USAGE = {
    "input_tokens": 1,
    "cache_creation_input_tokens": 20,
    "cache_read_input_tokens": 300,
    "output_tokens": 4000,
}


def _reply(body: Any, usage: dict[str, int] | None = None) -> tuple[int, str]:
    envelope = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 1,
        "result": json.dumps(body),
        "usage": USAGE if usage is None else usage,
    }
    return (0, json.dumps(envelope))


def _fetch(n: int) -> dict[str, Any]:
    return {"tool": "fetch", "arguments": {"n": n}}


class Script:
    """The model stub: records each prompt and returns the next scripted reply."""

    def __init__(self, *replies: Any) -> None:
        self._replies = [r if isinstance(r, tuple) else _reply(r) for r in replies]
        self.prompts: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], prompt: str, timeout_s: float) -> tuple[int, str]:
        self.prompts.append(json.loads(prompt))
        return self._replies.pop(0)


class Bench:
    """One tmp_path run: the stub upstream, the task file and the scripted model."""

    def __init__(self, tmp_path: Path, monkeypatch, capsys, *, tools=None, declared=None) -> None:
        self.tmp_path, self.monkeypatch, self.capsys = tmp_path, monkeypatch, capsys
        entry: dict[str, Any] = {"code_runs_allowed": True}
        if declared is not None:
            entry["tools"] = declared
        self.root = _setup(tmp_path, monkeypatch, {"alpha": entry})
        if tools is not None:
            (self.root / "alpha" / "tools.json").write_text(json.dumps(tools), encoding="utf-8")
        self.out = tmp_path / "out"
        self.tasks = tmp_path / "tasks.json"

    def repin(self) -> None:
        _repin(self.tmp_path, "alpha")
        (self.root / "alpha" / "pid").unlink()  # a run's own open is what is checked

    def write_tasks(self, *ids: str) -> None:
        tasks = [
            {
                "id": i,
                "upstream": "alpha",
                "question": f"question {i}",
                "expected": {"kind": "one_of", "values": [EXPECTED, 42]},
            }
            for i in ids
        ]
        doc = {"format_version": 1, "tasks": tasks}
        self.tasks.write_text(json.dumps(doc), encoding="utf-8")

    def run(self, script: Any, *extra: str, ids=("t1",), model="model-x") -> tuple[int, str, str]:
        """Exit code, stdout and stderr of one command run over tasks ``ids``."""
        self.write_tasks(*ids)
        self.monkeypatch.setattr(
            model_client.CommandClient, "_run_command", staticmethod(script)
        )
        argv = ["run-direct-arm", str(self.tasks), "--model", model, "--out", str(self.out)]
        return self.main([*argv, *extra])

    def main(self, argv: list[str]) -> tuple[int, str, str]:
        code = 0
        try:
            cli.main(argv)
        except SystemExit as stopped:
            code = stopped.code
        captured = self.capsys.readouterr()
        return code, captured.out, captured.err

    def answers(self) -> dict[str, Any]:
        return json.loads((self.out / "answers.json").read_text(encoding="utf-8"))

    def report(self) -> dict[str, Any]:
        return json.loads((self.out / "report.json").read_text(encoding="utf-8"))

    def opened(self) -> bool:
        return (self.root / "alpha" / "pid").exists()


@pytest.fixture
def bench(tmp_path, monkeypatch, capsys) -> Bench:
    made = Bench(tmp_path, monkeypatch, capsys)
    made.repin()
    return made


def test_results_are_fed_back_in_order_until_the_answer(bench):
    """Fails if a tool result is dropped or reordered, or the expected answer reaches the model."""
    script = Script(_fetch(1), _fetch(2), {"answer": 42})
    code, out, err = bench.run(script, "--cap", "5")
    assert (code, err) == (0, "")
    first = {
        "call": _fetch(1),
        "result": {"content": [{"type": "text", "text": "fetch"}], "structuredContent": {"n": 1}},
    }
    second = {"call": _fetch(2), "result": {**first["result"], "structuredContent": {"n": 2}}}
    assert [p["tool_results"] for p in script.prompts] == [[], [first], [first, second]]
    assert {p["user_request"] for p in script.prompts} == {"question t1"}
    assert EXPECTED not in json.dumps(script.prompts)
    assert bench.answers() == {"t1": 42}
    assert bench.report() == {"cap": 5, "model_calls": 3, "tasks": [json.loads(out)]}
    assert json.loads(out)["tool_calls"] == 2
    assert _calls(bench.root, "alpha") == "fetch\nfetch\n"
    assert len(_events(bench.out / "record.jsonl", "tool_call")) == 2
    modes = {p.name: p.stat().st_mode & 0o777 for p in bench.out.iterdir()}
    assert modes == dict.fromkeys(("answers.json", "report.json", "record.jsonl"), 0o600)


@pytest.mark.parametrize(
    ("cap", "reason"),
    [
        ([], "cap_missing"),
        (["--cap", "0"], "cap_invalid"),
        (["--cap=-1"], "cap_invalid"),
        (["--cap", "x"], "cap_invalid"),
    ],
)
def test_cap_is_required_and_checked_first(bench, cap, reason):
    """Fails if a run with no usable cap opens an upstream, calls the model or writes output."""
    script = Script()
    code, out, err = bench.run(script, *cap)
    assert (code, out) == (2, "")
    assert reason in err
    assert "--cap" in err
    assert script.prompts == []
    assert not bench.opened()
    assert not bench.out.exists()


def test_cap_bounds_the_whole_run_and_answers_check(bench):
    """Fails if the cap is per task, the call asked for at the cap is sent, or an unfinished
    task gets an answer."""
    script = Script(_fetch(1), {"answer": 42}, _fetch(2), _fetch(3))
    code, out, err = bench.run(script, "--cap", "4", ids=("t1", "t2", "t3"))
    assert code == 1
    assert err == "ad-mcp: run-direct-arm: unfinished_tasks\n"
    assert len(script.prompts) == bench.report()["model_calls"] == 4
    lines = [json.loads(line) for line in out.splitlines()]
    assert [(e["status"], e["model_calls"], e["tool_calls"]) for e in lines] == [
        ("answered", 2, 1),
        ("unfinished_cap_reached", 2, 1),
        ("not_run", 0, 0),
    ]
    assert bench.answers() == {"t1": 42}
    assert _calls(bench.root, "alpha") == "fetch\nfetch\n"  # n=3 was never sent
    check = ["check-real-upstream-tasks", str(bench.tasks), "--answers"]
    code, out, _ = bench.main([*check, str(bench.out / "answers.json")])
    assert code == 1
    assert [json.loads(line)["result"] for line in out.splitlines()] == [
        "pass",
        "missing",
        "missing",
    ]


def test_cap_reached_at_a_task_end_leaves_the_next_not_run(bench):
    """Fails if a task starts with no model call left."""
    script = Script(_fetch(1), {"answer": 42})
    code, _, _ = bench.run(script, "--cap", "2", ids=("t1", "t2"))
    assert code == 1
    assert [e["status"] for e in bench.report()["tasks"]] == ["answered", "not_run"]
    assert len(script.prompts) == 2


def test_answers_file_passes_the_unmodified_checker(bench):
    """Fails if answers.json is not what check-real-upstream-tasks reads."""
    code, _, _ = bench.run(
        Script({"answer": 42}, {"answer": EXPECTED}), "--cap", "2", ids=("t1", "t2")
    )
    assert code == 0
    check = ["check-real-upstream-tasks", str(bench.tasks), "--answers"]
    code, out, _ = bench.main([*check, str(bench.out / "answers.json")])
    assert code == 0
    assert [json.loads(line)["result"] for line in out.splitlines()] == ["pass", "pass"]


def test_input_tokens_sum_per_task_and_missing_is_null(bench):
    """Fails if a cached count is left out, a missing count is read as zero, a null total
    recovers, or a failed model call is retried or not counted against the cap."""
    partial = {k: v for k, v in USAGE.items() if k != "cache_read_input_tokens"}
    script = Script(
        _fetch(1),
        {"answer": 42},
        _reply(_fetch(2), partial),
        {"answer": 42},
        _fetch(3),
        (1, ""),
        {"answer": 42},
    )
    code, _, _ = bench.run(script, "--cap", "6", ids=("t1", "t2", "t3", "t4"))
    assert code == 1
    report = bench.report()
    assert [e["input_tokens_total"] for e in report["tasks"]] == [642, None, None, 0]
    assert [e["status"] for e in report["tasks"]] == [
        "answered",
        "answered",
        "model_failed",
        "not_run",
    ]
    assert report["tasks"][2]["model_outcome"] == "transport_failed"
    assert report["model_calls"] == len(script.prompts) == 6
    assert set(bench.answers()) == {"t1", "t2"}


def test_record_report_and_output_hold_no_value(tmp_path, monkeypatch, capsys):
    """Fails if an argument, a result, a server error text, a question or an answer reaches the
    record, the report, stdout or stderr."""
    tools = {name: _tool(f"synthetic {name}") for name in ("fetch", "fail")}
    declared = {name: {"read_only": True} for name in tools}
    bench = Bench(tmp_path, monkeypatch, capsys, tools=tools, declared=declared)
    text = {"type": "text", "text": ERROR_MARK}
    results = {
        "fetch": {
            "content": [{"type": "text", "text": RESULT_MARK}],
            "structuredContent": {"n": 1},
        },
        "fail": {"content": [text], "structuredContent": {"n": 1}, "isError": True},
    }
    (bench.root / "alpha" / "results.json").write_text(json.dumps(results), encoding="utf-8")
    bench.repin()
    script = Script(
        _fetch(ARG_MARK), {"tool": "fail", "arguments": {"n": ARG_MARK}}, {"answer": EXPECTED}
    )
    code, out, err = bench.run(script, "--cap", "3")
    assert code == 0
    fed = [r["result"] for r in script.prompts[2]["tool_results"]]
    assert fed[0]["content"] == results["fetch"]["content"]
    assert (fed[1]["content"], fed[1]["isError"]) == ([text], True)
    events = _events(bench.out / "record.jsonl", "tool_call")
    assert [e["error_type"] for e in events] == [None, "server_flagged_error"]
    kept = [(bench.out / n).read_text(encoding="utf-8") for n in ("record.jsonl", "report.json")]
    for mark in (str(ARG_MARK), RESULT_MARK, ERROR_MARK, EXPECTED, "question t1"):
        assert all(mark not in written for written in (*kept, out, err))


def test_output_and_task_file_locations_are_refused(bench):
    """Fails if output or a task file inside the repository, or an existing output, is used."""
    script = Script()
    bench.out.mkdir()
    code, _, err = bench.run(script, "--cap", "1")
    assert (code, err) == (2, "ad-mcp: run-direct-arm: output_exists\n")
    repo = bench.tmp_path / "repo"
    repo.mkdir()
    bench.monkeypatch.setattr(cs_task_replay, "_REPO_ROOT", repo.resolve())
    bench.out = repo / "out"
    code, _, err = bench.run(script, "--cap", "1")
    assert (code, err) == (2, "ad-mcp: run-direct-arm: output_inside_repository\n")
    assert not bench.out.exists()
    bench.out, bench.tasks = bench.tmp_path / "out2", repo / "tasks.json"
    code, _, err = bench.run(script, "--cap", "1")
    assert (code, err) == (2, "ad-mcp: run-direct-arm: task_file_inside_repository\n")
    assert not bench.out.exists()
    assert script.prompts == []
    assert not bench.opened()


class UncheckedClient:
    """A model client that names any tool, offered or not."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        self._replies = list(replies)
        self.results: list[list[dict[str, Any]]] = []
        self.invocations = 0

    def step(self, request: str, tools: Any, results: Any) -> dict[str, Any]:
        self.invocations += 1
        self.results.append([dict(r) for r in results])
        return {**self._replies.pop(0), "usage": USAGE}


@pytest.mark.parametrize("writes", [None, "1"])
def test_only_tools_the_config_declares_read_only_are_reachable(
    tmp_path, monkeypatch, capsys, writes
):
    """Fails if a write tool, or one read-only only by its own annotation, is offered or
    called, whatever AD_MCP_WRITES_ENABLED says."""
    if writes is None:
        monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    else:
        monkeypatch.setenv("AD_MCP_WRITES_ENABLED", writes)
    tools = {name: _tool(f"synthetic {name}") for name in ("fetch", "save", "annotated")}
    declared = {"fetch": {"read_only": True}, "save": {"read_only": False}}
    bench = Bench(tmp_path, monkeypatch, capsys, tools=tools, declared=declared)
    bench.repin()
    for name in ("save", "annotated"):
        bench.out = tmp_path / f"out-{name}"
        script = Script({"tool": name, "arguments": {"n": 1}})
        assert bench.run(script, "--cap", "3")[0] == 1
        assert [t["name"] for t in script.prompts[0]["tools"]] == ["fetch"]
        (entry,) = bench.report()["tasks"]
        assert (entry["status"], entry["model_outcome"]) == ("model_failed", "malformed")
        client = UncheckedClient(
            {"kind": "tool_call", "tool": name, "arguments": {"n": 1}},
            {"kind": "answer", "answer": 42},
        )
        bench.out = tmp_path / f"out-unchecked-{name}"
        with monkeypatch.context() as patch:
            patch.setattr(cli, "_model_client_for", lambda *_, made=client: made)
            assert bench.run(Script(), "--cap", "3")[0] == 0
        refusals = _events(bench.out / "record.jsonl", "refusal")
        assert [e["error_type"] for e in refusals] == ["tool_not_in_capability"]
        assert client.results[1][0]["result"] == {
            "isError": True,
            "error": "tool_not_in_capability",
        }
    assert _calls(bench.root, "alpha") == ""


def test_unpinned_upstream_has_no_admitted_tools(tmp_path, monkeypatch, capsys):
    """Fails if a tool with no recorded pin is offered to the model."""
    bench = Bench(tmp_path, monkeypatch, capsys)
    script = Script()
    code, _, err = bench.run(script, "--cap", "1")
    assert (code, err) == (2, "ad-mcp: run-direct-arm: no_admitted_tools\n")
    assert script.prompts == []
    assert not bench.out.exists()


def test_dry_run_calls_no_model(bench):
    """Fails if the dry-run choice runs the model command or reports a token count."""

    def refuse(*_: Any) -> tuple[int, str]:
        raise AssertionError("the model command ran")

    code, out, _ = bench.run(refuse, "--cap", "1", model="dry-run")
    assert code == 0
    assert bench.answers() == {"t1": None}
    assert json.loads(out)["input_tokens_total"] is None


def _unit_run(bench: Bench, client: Any, out: Path) -> direct_arm.DirectArmRun:
    """A DirectArmRun over one task and a session object that lists nothing itself."""
    from ad_mcp import external_config, list_upstream_tools, real_upstream_tasks, tool_pins

    bench.write_tasks("t1")
    specs = external_config.load_upstreams()
    with list_upstream_tools.open_spec(specs["alpha"]) as session:
        listed = session.list_tools()
    pins = bench.tmp_path / "pins.json"
    return direct_arm.DirectArmRun(
        client=client,
        cap=2,
        out=out,
        tasks=real_upstream_tasks.load_task_file(bench.tasks, specs),
        specs={"alpha": specs["alpha"]},
        sessions={"alpha": session},
        listed={"alpha": listed},
        recorded=tool_pins.recorded_pins(str(pins), ["alpha"]),
        pin_path=pins,
        limits=cli.run_limits(),
    )


def test_output_that_cannot_be_created_is_refused_before_any_model_call(bench):
    """Fails if the model is called when the output directory cannot be created."""
    blocker = bench.tmp_path / "blocker"
    blocker.write_text("", encoding="utf-8")
    client = UncheckedClient()
    with pytest.raises(direct_arm.DirectArmError) as raised:
        _unit_run(bench, client, blocker / "out").run()
    assert raised.value.reason is direct_arm.DirectArmError.Reason.OUTPUT_UNWRITABLE
    assert client.invocations == 0


def test_unwritable_record_stops_the_run_and_keeps_the_count(bench):
    """Fails if the run goes on without a record, or the report loses the model call spent."""
    script = Script(_fetch(1))

    def block_record(argv: list[str], prompt: str, timeout_s: float) -> tuple[int, str]:
        (bench.out / "record.jsonl").mkdir()
        return script(argv, prompt, timeout_s)

    code, out, err = bench.run(block_record, "--cap", "3")
    assert (code, out) == (2, "")
    assert err == "ad-mcp: run-direct-arm: record_unwritable\n"
    assert bench.report()["model_calls"] == 1
    assert bench.answers() == {}
