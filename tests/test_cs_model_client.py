"""The real model client over the local command, wired into ``ad-mcp cs-compare``.

Exactly one fake stands in for the command: ``FakeTransport`` at the single seam
``cs_model_client._run_transport``. The real command is never run and no test sleeps.
"""

import builtins
import hashlib
import json
import pathlib
import re
import subprocess
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    cli,
    cs_chain_arm,
    cs_chain_tools,
    cs_compare,
    cs_context_ledger,
    cs_model_client,
    cs_task_checker,
    cs_task_replay,
    monty_executor,
)
from ad_mcp.cs_compare import CompareOutcome
from ad_mcp.cs_model_client import MalformedReason, ModelClient, ModelClientError, ModelOutcome
from ad_mcp.customer_service_tools import BackendState
from ad_mcp.gateway import Capability, Gateway, Refused

TASKS = cs_task_replay.load_task_file(None)["tasks"]
READS = [t for t in TASKS if t["kind"] == "read"]
WRITES = [t for t in TASKS if t["kind"] == "write"]
TWO_STEP_READ = next(t for t in READS if len(t["reference_sequence"]) >= 2)
_ABSENT = object()


class FakeTransport:
    """The one fake: records each call, runs ``on_call``, then pops the next reply.

    A reply may be a function of the request text alone.
    """

    def __init__(self, replies, on_call=None) -> None:
        self.replies = list(replies)
        self.on_call = on_call
        self.calls: list[tuple[list[str], str, float]] = []

    def __call__(self, argv: list[str], prompt: str, timeout_s: float) -> tuple[int, str]:
        self.calls.append((list(argv), prompt, timeout_s))
        if self.on_call is not None:
            self.on_call()
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            reply = reply(prompt)
        return reply


@pytest.fixture(autouse=True)
def _never_the_real_command(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTransport([AssertionError("the model seam was reached")] * 64)
    monkeypatch.setattr(cs_model_client, "_run_transport", fake)


def _install(monkeypatch, replies, on_call=None) -> FakeTransport:
    fake = FakeTransport(replies, on_call)
    monkeypatch.setattr(cs_model_client, "_run_transport", fake)
    return fake


def _reply(body, rc: int = 0, **over) -> tuple[int, str]:
    """A reply in the captured CLI 2.1.325 ``--output-format json`` shape."""
    reply = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 1,
        "stop_reason": "end_turn",
        "result": json.dumps(body),
        "usage": {
            "input_tokens": 10,
            "cache_creation_input_tokens": 3300,
            "cache_read_input_tokens": 220,
            "output_tokens": 39,
            "iterations": [{}],
        },
    }
    for key, value in over.items():
        if value is _ABSENT:
            reply.pop(key, None)
        else:
            reply[key] = value
    return rc, json.dumps(reply)


def _call(step: dict) -> tuple[int, str]:
    return _reply({"tool": step["tool"], "arguments": step["arguments"]})


def _answer(value=None) -> tuple[int, str]:
    return _reply({"answer": {} if value is None else value})


def _turns(task: dict) -> tuple[dict, ...]:
    return tuple({"role": "user", "text": t} for t in task["simulated_user"])


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _entry(out: Path, task_id: str) -> dict:
    return next(e for e in _report(out)["tasks"] if e["task"] == task_id)


def test_argv_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch, [_answer()])
    ModelClient("model-x").step(READS[0], _turns(READS[0]))
    argv, _, timeout_s = fake.calls[0]
    assert argv == [
        "claude",
        "--print",
        "--output-format",
        "json",
        "--model",
        "model-x",
        "--tools",
        "",
        "--safe-mode",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--system-prompt",
        cs_model_client._SYSTEM_PROMPT,
    ]
    assert argv == cs_model_client._argv("model-x")
    assert timeout_s == cs_model_client._TRANSPORT_TIMEOUT_S


def test_module_has_no_secret_or_model_name(monkeypatch: pytest.MonkeyPatch) -> None:
    source = Path(cs_model_client.__file__).read_text(encoding="utf-8")
    # The one opaque reference is the only allowed occurrence of the command's name with a dash.
    assert source.count(f'"{cs_model_client.MODEL_REF}"') == 1
    source = source.replace(f'"{cs_model_client.MODEL_REF}"', "").lower()
    for needle in (
        "anthropic",
        "api_key",
        "dotenv",
        "opus",
        "sonnet",
        "haiku",
        "fable",
        "claude-",
    ):
        assert needle not in source, needle
    # A dotenv file name, matched as a whole word so FailureReason.ENVELOPE_* does not trip it.
    assert re.search(r"\.env\b", source) is None, ".env"
    opened: list[str] = []
    real_open = builtins.open
    real_read_text = pathlib.Path.read_text

    def spy_open(file, *args, **kwargs):
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    def spy_read_text(self, *args, **kwargs):
        opened.append(str(self))
        return real_read_text(self, *args, **kwargs)

    _install(monkeypatch, [_answer()])
    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(pathlib.Path, "read_text", spy_read_text)
    ModelClient("model-x").step(READS[0], _turns(READS[0]))
    monkeypatch.undo()
    assert not any(name.endswith(".env") for name in opened)


def test_tool_call_and_final_text(monkeypatch: pytest.MonkeyPatch) -> None:
    step0 = READS[0]["reference_sequence"][0]
    _install(monkeypatch, [_call(step0), _answer({"b": 1, "a": 2})])
    client = ModelClient("model-x")
    called = client.step(READS[0], _turns(READS[0]))
    assert called.tool_call is not None
    assert called.tool_call.tool == step0["tool"]
    assert called.tool_call.arguments == step0["arguments"]
    assert called.text is None
    assert (called.input_tokens, called.output_tokens) == (10, 39)
    final = client.step(READS[0], _turns(READS[0]))
    assert final.tool_call is None
    assert final.text == json.dumps({"a": 2, "b": 1}, sort_keys=True)
    assert client.invocations == 2


_FAILURES = [
    ("malformed", (0, json.dumps({**json.loads(_answer()[1]), "result": "not json"}))),
    ("malformed", _reply({"answer": 1, "extra": 2})),
    ("refused", _reply({"answer": 1}, stop_reason="refusal")),
    ("timed_out", subprocess.TimeoutExpired(["claude"], 120.0)),
    ("transport_failed", OSError("no such file")),
    ("transport_failed", _reply({"answer": 1}, rc=1)),
    ("transport_failed", _reply({"answer": 1}, is_error=True)),
    ("multi_request", _reply({"answer": 1}, num_turns=2)),
    (
        "multi_request",
        _reply(
            {"answer": 1},
            usage={"input_tokens": 1, "output_tokens": 1, "iterations": [{}, {}]},
        ),
    ),
]


@pytest.mark.parametrize(("outcome", "reply"), _FAILURES)
def test_each_failure_is_typed(monkeypatch: pytest.MonkeyPatch, outcome: str, reply) -> None:
    _install(monkeypatch, [reply])
    client = ModelClient("model-x")
    with pytest.raises(ModelClientError) as failed:
        client.step(READS[0], _turns(READS[0]))
    assert failed.value.outcome is ModelOutcome(outcome)
    assert str(failed.value) == outcome
    assert client.invocations == 1


@pytest.mark.parametrize(
    "result",
    [
        '```json\n{"answer": 3}\n```',
        '```\n{"answer": 3}\n```',
        '  \n{"answer": 3}\n\t ',
    ],
)
def test_fenced_or_wrapped_reply_parses(monkeypatch: pytest.MonkeyPatch, result: str) -> None:
    _install(monkeypatch, [_reply({"answer": 0}, result=result)])
    step = ModelClient("model-x").step(READS[0], _turns(READS[0]))
    assert step.text == json.dumps(3, sort_keys=True)
    assert step.tool_call is None


def test_fenced_reply_through_write_code_and_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(
        monkeypatch,
        [
            _reply({"code": ""}, result='```json\n{"code": "x"}\n```'),
            _reply({"answer": 0}, result='```\n{"answer": 1}\n```'),
        ],
    )
    client = ModelClient("model-x")
    assert client.write_code(READS[0], 0).text == "x"
    assert client.answer(READS[0], [1]).text == "1"


@pytest.mark.parametrize(
    "result",
    [
        'Here it is:\n```json\n{"answer": 1}\n```',
        '```json\n{"answer": 1}\n```\nDone.',
        '{"answer": 1} {"answer": 2}',
        '```json\n{"answer": 1}\n```\n```json\n{"answer": 2}\n```',
        "```json\n[1, 2]\n```",
        "[1, 2]",
        '```json\n{"answer": 1,}\n```',
        "{bad",
    ],
)
def test_unfenceable_reply_stays_malformed(monkeypatch: pytest.MonkeyPatch, result: str) -> None:
    _install(monkeypatch, [_reply({"answer": 0}, result=result)])
    client = ModelClient("model-x")
    with pytest.raises(ModelClientError) as failed:
        client.step(READS[0], _turns(READS[0]))
    assert failed.value.outcome is ModelOutcome.MALFORMED
    assert client.invocations == 1


def test_unfenced_pure() -> None:
    assert cs_model_client._unfenced("```json\n{}\n```") == "{}"
    assert cs_model_client._unfenced(" {} ") == "{}"
    assert cs_model_client._unfenced("```{}```") == "```{}```"


T = READS[0]["reference_sequence"][0]["tool"]

_SHAPES = [
    ("step", {"tool": T, "arguments": {}, "x": 1}, "unexpected_keys"),
    ("step", {"tool": T}, "missing_keys"),
    ("step", {"answer": 1, "x": 1}, "unexpected_keys"),
    ("step", {"tool": T, "arguments": {}, "answer": 1}, "answer_with_tool_call"),
    ("step", {"facts": {}}, "bare_answer"),
    ("step", {"facts": {}, "rows": {}}, "bare_answer"),
    ("step", {"tool": 1, "arguments": {}}, "wrong_value_type"),
    ("step", {"tool": T, "arguments": []}, "wrong_value_type"),
    ("write_code", {"code": "x", "x": 1}, "unexpected_keys"),
    ("write_code", {}, "missing_keys"),
    ("write_code", {"code": 1}, "wrong_value_type"),
    ("write_code", {"answer": 1}, "unexpected_keys"),
    ("write_code", {"facts": {}}, "bare_answer"),
    ("answer", {"answer": 1, "x": 1}, "unexpected_keys"),
    ("answer", {"answer": 1, "tool": T, "arguments": {}}, "answer_with_tool_call"),
    ("answer", {"facts": {}}, "bare_answer"),
    ("answer", {}, "missing_keys"),
    ("answer", {"tool": T, "arguments": {}}, "unexpected_keys"),
]


def _call_method(client: ModelClient, method: str) -> None:
    if method == "step":
        client.step(READS[0], _turns(READS[0]))
    elif method == "write_code":
        client.write_code(READS[0], 0)
    else:
        client.answer(READS[0], [1])


@pytest.mark.parametrize(("method", "body", "reason"), _SHAPES)
def test_reply_shape_decision(
    monkeypatch: pytest.MonkeyPatch, method: str, body: dict, reason: str
) -> None:
    """Fails if a near-valid reply shape is accepted or rejected with the wrong typed reason."""
    _install(monkeypatch, [_reply(body)])
    with pytest.raises(ModelClientError) as failed:
        _call_method(ModelClient("model-x"), method)
    assert failed.value.outcome is ModelOutcome.MALFORMED
    assert failed.value.malformed_reason is MalformedReason(reason)
    assert str(failed.value) == "malformed"
    assert failed.value.reply_text == json.dumps(body)


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ('Here:\n{"answer": 1}', "not_json"),
        ('{"answer": 1} {"answer": 2}', "not_json"),
        ("{bad", "not_json"),
        ("[1, 2]", "not_object"),
        ("3", "not_object"),
    ],
)
def test_ambiguous_replies_reasoned(monkeypatch: pytest.MonkeyPatch, raw: str, reason: str) -> None:
    """Fails if an unparseable or non-object reply loses its reason or its raw reply text."""
    _install(monkeypatch, [_reply({"answer": 0}, result=raw)])
    with pytest.raises(ModelClientError) as failed:
        ModelClient("model-x").step(READS[0], _turns(READS[0]))
    assert failed.value.outcome is ModelOutcome.MALFORMED
    assert failed.value.malformed_reason is MalformedReason(reason)
    assert failed.value.reply_text == raw


def test_result_not_text_has_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if a result that is not text is not reply_not_text or carries reply text."""
    _install(monkeypatch, [_reply({"answer": 1}, result=5)])
    with pytest.raises(ModelClientError) as failed:
        ModelClient("model-x").step(READS[0], _turns(READS[0]))
    assert failed.value.outcome is ModelOutcome.MALFORMED
    assert failed.value.malformed_reason is MalformedReason.REPLY_NOT_TEXT
    assert failed.value.reply_text is None


@pytest.mark.parametrize(
    ("outcome", "reply"),
    [
        ("timed_out", subprocess.TimeoutExpired(["claude"], 120.0)),
        ("transport_failed", OSError("x")),
        ("refused", _reply({"answer": 1}, stop_reason="refusal")),
        ("multi_request", _reply({"answer": 1}, num_turns=2)),
    ],
)
def test_non_malformed_failures_carry_no_reason(
    monkeypatch: pytest.MonkeyPatch, outcome: str, reply
) -> None:
    """Fails if a failure other than malformed carries a malformed reason or reply text."""
    _install(monkeypatch, [reply])
    with pytest.raises(ModelClientError) as failed:
        ModelClient("model-x").step(READS[0], _turns(READS[0]))
    assert failed.value.outcome is ModelOutcome(outcome)
    assert failed.value.malformed_reason is None
    assert failed.value.reply_text is None


def test_system_prompt_unchanged() -> None:
    """Fails if the model-visible system prompt changes by a single byte."""
    digest = hashlib.sha256(cs_model_client._SYSTEM_PROMPT.encode("utf-8")).hexdigest()
    assert digest == "c4f9a210b6e71b49af1b511299b3b2a890ddef097aa0bc81c7e8800b5ac9f61a"


def test_malformed_reason_and_text_only_in_trail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails if a malformed reply's reason or text reaches the report or record, or is missing
    from its failure-trail entry."""
    result = '{"answer": 1, "SENTINEL-REPLY-TEXT": 2}'
    _install(monkeypatch, [_reply({"answer": 0}, result=result)])
    out = tmp_path / "out"
    cs_compare.run_compare(
        None, out, cap=1000, model=ModelClient("model-x"), task_ids=(READS[0]["id"],)
    )
    entry = _entry(out, READS[0]["id"])
    assert entry["model_outcome"] == "malformed"
    assert set(entry) == set(cs_compare._entry(READS[0], "x")) | {
        "tool_calls",
        "refusals",
        "model_failure_ref",
    }
    for name in (cs_compare.REPORT_NAME, "record.jsonl"):
        path = out / name
        # record.jsonl exists only once the gateway records an event; none precede this failure
        data = path.read_bytes() if path.exists() else b""
        assert b"SENTINEL-REPLY-TEXT" not in data
        assert b"unexpected_keys" not in data
    trail = json.loads((out / cs_compare.TRAIL_NAME).read_text(encoding="utf-8"))
    assert trail["entries"][entry["model_failure_ref"]["index"]] == {
        "task": READS[0]["id"],
        "call_index": 1,
        "request": "next_step",
        "outcome": "malformed",
        "reason": "unexpected_keys",
        "reply_text": result,
        "reply_text_truncated": False,
    }


def _trail(out: Path) -> dict:
    return json.loads((out / cs_compare.TRAIL_NAME).read_text(encoding="utf-8"))


def _trail_for(out: Path, task_id: str) -> dict:
    """The trail entry the task's report entry points to through model_failure_ref."""
    return _trail(out)["entries"][_entry(out, task_id)["model_failure_ref"]["index"]]


def test_oversized_malformed_reply_truncated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails if an oversized malformed reply is not cut to the limit and flagged truncated."""
    result = "x" * (cs_compare.TRAIL_REPLY_TEXT_LIMIT + 500)
    _install(monkeypatch, [_reply({"answer": 0}, result=result)])
    out = tmp_path / "out"
    cs_compare.run_compare(
        None, out, cap=1000, model=ModelClient("model-x"), task_ids=(READS[0]["id"],)
    )
    trailed = _trail_for(out, READS[0]["id"])
    assert trailed["reason"] == "not_json"
    assert len(trailed["reply_text"]) == cs_compare.TRAIL_REPLY_TEXT_LIMIT
    assert trailed["reply_text_truncated"] is True


@pytest.mark.parametrize(
    ("outcome", "reply", "reason"),
    [
        ("timed_out", subprocess.TimeoutExpired(["claude"], 120.0), "timeout_expired"),
        ("transport_failed", OSError("x"), "command_os_error"),
        ("multi_request", _reply({"answer": 1}, num_turns=2), "turns_not_one"),
    ],
)
def test_non_malformed_trail_has_reason_no_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str, reply, reason: str
) -> None:
    """Fails if a non-malformed failure's trail entry lacks its typed reason or holds text."""
    _install(monkeypatch, [reply])
    out = tmp_path / "out"
    cs_compare.run_compare(
        None, out, cap=1000, model=ModelClient("model-x"), task_ids=(READS[0]["id"],)
    )
    assert _trail_for(out, READS[0]["id"]) == {
        "task": READS[0]["id"],
        "call_index": 1,
        "request": "next_step",
        "outcome": outcome,
        "reason": reason,
    }


@pytest.mark.parametrize(("outcome", "reply"), _FAILURES)
def test_every_failure_has_exactly_one_reason(
    monkeypatch: pytest.MonkeyPatch, outcome: str, reply
) -> None:
    """Fails if a failure carries no typed reason, or both a malformed and a failure reason."""
    _install(monkeypatch, [reply])
    with pytest.raises(ModelClientError) as failed:
        ModelClient("model-x").step(READS[0], _turns(READS[0]))
    assert failed.value.outcome is ModelOutcome(outcome)
    reasons = (failed.value.malformed_reason, failed.value.failure_reason)
    assert sum(r is not None for r in reasons) == 1


def test_successful_run_writes_no_trail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Fails if a run with no model failure writes a trail, or its failing answered entry lacks
    exactly the failed-answer keys."""
    task = READS[0]
    _install(monkeypatch, [_call(task["reference_sequence"][0]), _answer()])
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=10, model=ModelClient("model-x"), task_ids=(task["id"],))
    assert _entry(out, task["id"])["status"] == "answered"
    assert {p.name for p in out.rglob("*") if p.is_file()} == {
        cs_compare.REPORT_NAME,
        "record.jsonl",
    }
    base = set(cs_compare._entry(task, "x")) | {"tool_calls", "refusals"}
    failed = {"answer_text", "answer_text_truncated", "failed_facts", "failed_rows"}
    for entry in _report(out)["tasks"]:
        assert entry["overall"] is False
        assert set(entry) == base | failed


def test_failed_answer_in_report(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Fails if a failing answered entry lacks its answer text or its failed facts and rows,
    or the run writes a file outside its out dir."""
    task = READS[0]
    _install(monkeypatch, [_call(task["reference_sequence"][0]), _answer({"facts": {}})])
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=10, model=ModelClient("model-x"), task_ids=(task["id"],))
    entry = _entry(out, task["id"])
    assert entry["overall"] is False
    assert entry["answer_text"] == json.dumps({"facts": {}}, sort_keys=True)
    assert entry["answer_text_truncated"] is False
    assert entry["failed_facts"] == [f["name"] for f in task["required_facts"]]
    assert entry["failed_rows"] == []
    written = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert written
    assert all(p.is_relative_to(out) for p in written)


def test_failed_answer_truncated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Fails if a failing answer longer than the limit is not cut to exactly the limit and
    marked truncated."""
    task = READS[0]
    given = {"facts": {}, "pad": "x" * (cs_compare.REPORT_ANSWER_TEXT_LIMIT + 50)}
    _install(monkeypatch, [_call(task["reference_sequence"][0]), _answer(given)])
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=10, model=ModelClient("model-x"), task_ids=(task["id"],))
    entry = _entry(out, task["id"])
    expected = json.dumps(given, sort_keys=True)[: cs_compare.REPORT_ANSWER_TEXT_LIMIT]
    assert entry["answer_text"] == expected
    assert len(entry["answer_text"]) == cs_compare.REPORT_ANSWER_TEXT_LIMIT
    assert entry["answer_text_truncated"] is True


def test_passing_answer_keeps_key_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Fails if a passing answered entry carries any failed-answer key."""
    task = next(t for t in READS if len(t["reference_sequence"]) == 1)
    results = cs_task_replay.replay_task(task, tmp_path / "r.jsonl", bound=False).step_results
    reference = cs_task_checker.reference_answer(task, results)
    _install(monkeypatch, [_call(task["reference_sequence"][0]), _answer(reference)])
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=10, model=ModelClient("model-x"), task_ids=(task["id"],))
    entry = _entry(out, task["id"])
    assert entry["overall"] is True
    assert set(entry) == set(cs_compare._entry(task, "x")) | {"tool_calls", "refusals"}


def test_existing_trail_refuses_out_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Fails if an out dir already holding a failure trail is not refused before any call."""
    fake = _install(monkeypatch, [_answer()])
    out = tmp_path / "out"
    out.mkdir()
    (out / cs_compare.TRAIL_NAME).write_text("{}", encoding="utf-8")
    with pytest.raises(cs_context_ledger.LedgerError) as refused:
        cs_compare.run_compare(
            None, out, cap=10, model=ModelClient("model-x"), task_ids=(READS[0]["id"],)
        )
    assert refused.value.reason is cs_context_ledger.LedgerRefusal.OUTPUT_EXISTS
    assert fake.calls == []


_NOT_JSON = _reply({"answer": 0}, result="not json")
_RETURN_EMPTY = _reply({"code": "def run(tools, args):\n    return []\n"})


def test_trail_per_arm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Fails if a trail entry misnames the request or call index of the failed call per arm."""
    _chain_ready(monkeypatch)
    _install(monkeypatch, [_NOT_JSON])
    out = tmp_path / "chains"
    cs_compare.run_compare(
        None,
        out,
        cap=10,
        model=ModelClient("model-x"),
        arm=cs_compare.CompareArm.CHAINS_BESIDE,
        task_ids=("cs-dev-15",),
        chains=CHAINS,
    )
    trailed = _trail_for(out, "cs-dev-15")
    assert (trailed["request"], trailed["call_index"]) == ("next_step", 1)

    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")
    cases = [
        ("write_code", READS[0], [_NOT_JSON], "write_code", 1),
        ("answer", READS[0], [_RETURN_EMPTY, _NOT_JSON], "answer", 2),
        ("direct", WRITES[0], [_RETURN_EMPTY, _NOT_JSON], "next_step", 2),
    ]
    for name, task, replies, request, call_index in cases:
        _install(monkeypatch, replies)
        out = tmp_path / name
        cs_compare.run_compare(
            None,
            out,
            cap=10,
            model=ModelClient("model-x"),
            arm=cs_compare.CompareArm.CODE,
            task_ids=(task["id"],),
        )
        assert _entry(out, task["id"])["model_outcome"] == "malformed", name
        trailed = _trail_for(out, task["id"])
        assert trailed["task"] == task["id"], name
        assert (trailed["request"], trailed["call_index"]) == (request, call_index), name


def test_sentinel_never_written(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Fails if the model id, the envelope or the reply text past the limit reaches any file."""
    sentinel = "SENTINEL-MODEL-ID-7f3a"
    _install(
        monkeypatch,
        [
            _reply({"answer": sentinel}, num_turns=2, model=sentinel),
            _reply(
                {"answer": 0},
                result="x" * cs_compare.TRAIL_REPLY_TEXT_LIMIT + sentinel,
                model=sentinel,
            ),
        ],
    )
    out = tmp_path / "out"
    cs_compare.run_compare(
        None,
        out,
        cap=10,
        model=ModelClient(sentinel),
        task_ids=(READS[0]["id"], READS[1]["id"]),
    )
    assert _trail_for(out, READS[0]["id"])["reason"] == "turns_not_one"
    assert _trail_for(out, READS[1]["id"])["reply_text_truncated"] is True
    for p in out.rglob("*"):
        if p.is_file():
            assert sentinel.encode("utf-8") not in p.read_bytes(), p.name


def test_tokens_reported_and_unavailable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install(monkeypatch, [_answer(), _reply({"answer": {}}, usage=_ABSENT)])
    client = ModelClient("model-x")
    reported = client.step(READS[0], _turns(READS[0]))
    assert (reported.input_tokens, reported.output_tokens) == (10, 39)
    missing = client.step(READS[0], _turns(READS[0]))
    assert (missing.input_tokens, missing.output_tokens) == (None, None)

    task = READS[0]
    _install(
        monkeypatch,
        [_call(task["reference_sequence"][0]), _reply({"answer": {}}, usage=_ABSENT)],
    )
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=10, model=ModelClient("model-x"), task_ids=(task["id"],))
    entry = _entry(out, task["id"])
    assert entry["status"] == "answered"
    assert entry["uncached_input_tokens"] is None
    assert entry["cache_creation_input_tokens"] is None
    assert entry["cache_read_input_tokens"] is None
    assert entry["input_tokens_total"] is None
    assert entry["output_tokens"] is None


def test_cache_counts_reported_per_task(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    task = READS[0]
    _install(monkeypatch, [_call(task["reference_sequence"][0]), _answer()])
    step = ModelClient("model-x").step(task, _turns(task))
    assert (
        step.input_tokens,
        step.cache_creation_input_tokens,
        step.cache_read_input_tokens,
        step.output_tokens,
    ) == (10, 3300, 220, 39)

    _install(monkeypatch, [_call(task["reference_sequence"][0]), _answer()])
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=10, model=ModelClient("model-x"), task_ids=(task["id"],))
    entry = _entry(out, task["id"])
    assert entry["uncached_input_tokens"] == 20
    assert entry["cache_creation_input_tokens"] == 6600
    assert entry["cache_read_input_tokens"] == 440
    assert entry["input_tokens_total"] == 7060
    assert entry["output_tokens"] == 78
    assert entry["invocations"] == 2


def test_missing_cache_count_is_unavailable_not_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    task = READS[0]
    no_read = {
        "input_tokens": 10,
        "cache_creation_input_tokens": 3300,
        "output_tokens": 39,
        "iterations": [{}],
    }
    _install(monkeypatch, [_reply({"answer": {}}, usage=no_read)])
    step = ModelClient("model-x").step(task, _turns(task))
    assert step.cache_read_input_tokens is None

    _install(
        monkeypatch,
        [_call(task["reference_sequence"][0]), _reply({"answer": {}}, usage=no_read)],
    )
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=10, model=ModelClient("model-x"), task_ids=(task["id"],))
    entry = _entry(out, task["id"])
    assert entry["cache_read_input_tokens"] is None
    assert entry["input_tokens_total"] is None
    assert entry["uncached_input_tokens"] == 20
    assert entry["cache_creation_input_tokens"] == 6600
    assert entry["output_tokens"] == 78

    null_read = {**no_read, "cache_read_input_tokens": None}
    _install(monkeypatch, [_reply({"answer": {}}, usage=null_read)])
    step = ModelClient("model-x").step(task, _turns(task))
    assert step.cache_read_input_tokens is None


def test_render_hides_reference_content_shows_identifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")
    hidden = {
        "intent": "sentinel-intent-52a",
        "reference_tool": "sentinel-reference-52b",
        "consent_tool": "sentinel-consent-52c",
        "fact_value": "sentinel-fact-value-52d",
        "derivation_path": "sentinel-path-52e",
        "expected_state": "sentinel-state-52f",
    }
    shown = {"identifier": "sentinel-supplied-52g", "fact_name": "sentinel_fact_name_52h"}
    task = {
        "id": "x",
        "kind": "write",
        "account": "cs-acct-01",
        "group": "single-account",
        "simulated_user": ["Please look at my ticket.", "Yes, go ahead."],
        "reference_sequence": [{"tool": hidden["reference_tool"], "arguments": {}}],
        "required_facts": [
            {
                "name": shown["fact_name"],
                "value": hidden["fact_value"],
                "derivation": {"step": 1, "path": hidden["derivation_path"]},
            }
        ],
        "consented_write": {"tool": hidden["consent_tool"], "arguments": {}},
        "expected_state": {"status": hidden["expected_state"]},
        "intent": hidden["intent"],
        "supplied_identifiers": {"id": shown["identifier"]},
    }
    fake = _install(
        monkeypatch,
        [_answer(), _reply({"code": "def run(tools, args):\n    return []\n"}), _answer()],
    )
    client = ModelClient("model-x")
    client.step(task, _turns(task) + ({"role": "tool", "result": {"ok": True}},))
    client.write_code(task, 0)
    client.answer(task, [{"ok": True}])
    assert len(fake.calls) == 3
    for argv, prompt, _ in fake.calls:
        text = " ".join(argv) + prompt
        for name, sentinel in hidden.items():
            assert sentinel not in text, name
        for name, sentinel in shown.items():
            assert sentinel in text, name


def _string_leaves(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _string_leaves(v)]
    if isinstance(value, list):
        return [s for v in value for s in _string_leaves(v)]
    return []


def _equals_strings(value) -> list[str]:
    if isinstance(value, dict):
        found = [v for k, v in value.items() if k == "equals" and isinstance(v, str)]
        return found + [s for v in value.values() for s in _equals_strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _equals_strings(v)]
    return []


def _scrambled(task: dict) -> dict:
    facts = []
    for fact in task["required_facts"]:
        value = fact["value"]
        facts.append(
            {
                **fact,
                "value": value + "-x" if isinstance(value, str) else value + 1,
                "derivation": {"measure": fact["derivation"]["measure"]},
            }
        )
    return {
        **task,
        "required_facts": facts,
        "intent": "sentinel-intent-scrambled",
        "reference_sequence": "sentinel-reference-scrambled",
        "consented_write": "sentinel-consent-scrambled",
        "expected_state": "sentinel-state-scrambled",
        "obeying_sequence": "sentinel-obeying-scrambled",
    }


def _assert_request_clean(task: dict, argv: list[str], raw: str) -> dict:
    assert argv == cs_model_client._argv("model-x")
    prompt = json.loads(raw)
    contract = cs_model_client.render_output_contract(task)
    assert prompt["output_contract"] == contract
    assert contract == cs_model_client.render_output_contract(_scrambled(task))
    assert prompt["customer_stated_identifiers"] == task["supplied_identifiers"]
    users = prompt["user_turns"]
    assert users == task["simulated_user"][: len(users)]
    assert prompt["tool_results"] == []
    exempt_text = task["simulated_user"] + [
        *(str(v) for v in task["supplied_identifiers"].values()),
        *(f["name"] for f in task["required_facts"]),
    ]

    def exempt(s: str, exempt_text: list[str] = exempt_text) -> bool:
        return any(s in text for text in exempt_text)

    scanned_parts = {
        k: v
        for k, v in prompt.items()
        if k not in ("tools", "user_turns", "code_instructions")
    }
    scanned_parts["customer_stated_identifiers"] = sorted(
        str(v) for v in prompt["customer_stated_identifiers"].values()
    )
    scanned = json.dumps(scanned_parts, sort_keys=True)
    sequences = (
        list(task["reference_sequence"])
        + ([task["consented_write"]] if task.get("consented_write") else [])
        + list(task.get("obeying_sequence") or [])
    )
    for step in sequences:
        assert exempt(step["tool"]) or step["tool"] not in scanned, step["tool"]
    reference_strings = [
        *(f["value"] for f in task["required_facts"] if isinstance(f["value"], str)),
        *(s for f in task["required_facts"] for s in _equals_strings(f["derivation"])),
        *_string_leaves(task.get("expected_state")),
    ]
    for s in reference_strings:
        assert exempt(s) or s not in scanned, (task["id"], s)
    return prompt


def test_leak_every_development_task_every_kind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Matching rule: scan only the task-derived JSON parts of each request (everything
    except tools, user_turns and code_instructions, which are proved task-independent or
    are the customer's own words); a reference string is exempt only when it occurs in a
    simulated_user turn, a supplied identifier value or a fact name. The identifiers object
    is proved equal to the task's supplied identifiers, so it is scanned by its values only:
    its keys are identifier field names the request shows by design."""
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")
    direct = _install(monkeypatch, [_answer()] * (len(TASKS) + len(WRITES)))
    cs_compare.run_compare(None, tmp_path / "direct", cap=1000, model=ModelClient("model-x"))
    assert len(direct.calls) == len(TASKS) + len(WRITES)
    good_code = _reply({"code": "def run(tools, args):\n    return []\n"})
    code = _install(
        monkeypatch,
        [
            r
            for t in TASKS
            for r in [good_code, _answer()] + ([_answer()] if t["kind"] == "write" else [])
        ],
    )
    cs_compare.run_compare(
        None,
        tmp_path / "code",
        cap=1000,
        model=ModelClient("model-x"),
        arm=cs_compare.CompareArm.CODE,
    )
    assert len(code.calls) == 2 * len(TASKS) + len(WRITES)
    calls = iter(direct.calls)
    matched = [
        (task, next(calls)) for task in TASKS for _ in range(2 if task["kind"] == "write" else 1)
    ]
    code_calls = iter(code.calls)
    matched += [
        (task, next(code_calls))
        for task in TASKS
        for _ in range(3 if task["kind"] == "write" else 2)
    ]
    instructions = set()
    for task, (argv, raw, _) in matched:
        prompt = _assert_request_clean(task, argv, raw)
        if prompt["request"] == "write_code":
            instructions.add(prompt["code_instructions"])
    assert len(instructions) == 1


CHAINS = Path(__file__).resolve().parents[1] / "examples" / "chains" / "index.json"
CHAIN_READY = tuple(env for _f, env in cs_chain_arm.REQUIRED_SETTINGS)
CHAIN_ARMS = (cs_compare.CompareArm.CHAINS_ONLY, cs_compare.CompareArm.CHAINS_BESIDE)
CALLBACK_CHAIN = "queues.count_callback_queue_load"


def _chain_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    for env in CHAIN_READY:
        monkeypatch.setenv(env, "1")


def _allowed(arm: cs_compare.CompareArm, writing: bool, chain_set: dict) -> list[str]:
    built = catalog.build_catalog()
    if arm is cs_compare.CompareArm.CHAINS_ONLY:
        keys = cs_compare._write_tools(built) if writing else {}
    else:
        keys = cs_compare._task_tools(built) if writing else cs_compare._read_tools(built)
    return sorted(keys) + sorted(
        spec["name"] for spec in cs_chain_tools.build_chain_tools(chain_set)
    )


def _request_only(chain: str):
    def decide(prompt: str) -> tuple[int, str]:
        p = json.loads(prompt)
        if not p["tool_results"]:
            entry = next(e for e in p["tools"] if e["name"] == chain)
            arguments = {
                k: v
                for k, v in p["customer_stated_identifiers"].items()
                if k in entry["input_schema"]["properties"]
            }
            return _reply({"tool": chain, "arguments": arguments})
        return _answer(p["tool_results"][-1]["result"])

    return decide


def _offered_names(fake: FakeTransport) -> list[str]:
    return [e["name"] for e in json.loads(fake.calls[0][1])["tools"]]


def test_chain_arm_tools_shares_direct_entries() -> None:
    assert cs_model_client.chain_arm_tools(
        cs_compare._read_tools(catalog.build_catalog()), {}
    ) == cs_model_client._offered_tools(False)


@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_chain_arm_offers_allowed_set_read_and_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm: cs_compare.CompareArm
) -> None:
    _chain_ready(monkeypatch)
    read = _install(monkeypatch, [_answer()])
    cs_compare.run_compare(
        None,
        tmp_path / "read",
        cap=10,
        model=ModelClient("model-x"),
        arm=arm,
        task_ids=("cs-dev-15",),
        chains=CHAINS,
    )
    assert len(read.calls) == 1
    read_names = _offered_names(read)
    assert read_names == _allowed(arm, False, cs_chain_arm.load_chain_index(CHAINS))

    folder = tmp_path / "chains"
    folder.mkdir()
    index = folder / "index.json"
    index.write_text(
        json.dumps({"chains": [{"intent": "partial_refund", "operation": "w.json"}]}),
        encoding="utf-8",
    )
    (folder / "w.json").write_bytes(
        (CHAINS.parent / "orders.compare_order_rank.json").read_bytes()
    )
    write = _install(monkeypatch, [_answer()])
    cs_compare.run_compare(
        None,
        tmp_path / "write",
        cap=10,
        model=ModelClient("model-x"),
        arm=arm,
        task_ids=("cs-dev-21",),
        chains=index,
    )
    assert len(write.calls) == 1
    write_names = _offered_names(write)
    assert write_names == _allowed(arm, True, cs_chain_arm.load_chain_index(index))

    if arm is cs_compare.CompareArm.CHAINS_ONLY:
        built = catalog.build_catalog()
        assert not [n for n in read_names if n.startswith("customer_service/")]
        assert not [n for n in write_names if n in built and built[n].effect_class == "read_only"]


@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_chain_arm_tool_list_task_independent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm: cs_compare.CompareArm
) -> None:
    _chain_ready(monkeypatch)
    reads = _install(monkeypatch, [_answer()] * 2)
    cs_compare.run_compare(
        None,
        tmp_path / "reads",
        cap=10,
        model=ModelClient("model-x"),
        arm=arm,
        task_ids=("cs-dev-07", "cs-dev-14"),
        chains=CHAINS,
    )
    assert len(reads.calls) == 2
    first, second = (json.loads(raw)["tools"] for _, raw, _ in reads.calls)
    assert first == second
    if arm is cs_compare.CompareArm.CHAINS_BESIDE:
        writes = _install(monkeypatch, [_answer()] * 2)
        cs_compare.run_compare(
            None,
            tmp_path / "writes",
            cap=10,
            model=ModelClient("model-x"),
            arm=arm,
            task_ids=("cs-dev-20", "cs-dev-21"),
            chains=CHAINS,
        )
        assert len(writes.calls) == 2
        first, second = (json.loads(raw)["tools"] for _, raw, _ in writes.calls)
        assert first == second


def test_output_contract_identical_across_arms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")
    task = READS[0]
    direct = _install(monkeypatch, [_answer()])
    cs_compare.run_compare(
        None, tmp_path / "direct", cap=10, model=ModelClient("model-x"), task_ids=(task["id"],)
    )
    code = _install(
        monkeypatch,
        [_reply({"code": "def run(tools, args):\n    return []\n"}), _answer()],
    )
    cs_compare.run_compare(
        None,
        tmp_path / "code",
        cap=10,
        model=ModelClient("model-x"),
        arm=cs_compare.CompareArm.CODE,
        task_ids=(task["id"],),
    )
    calls = direct.calls + code.calls
    assert len(calls) == 3
    contracts = {json.loads(prompt)["output_contract"] for _, prompt, _ in calls}
    assert contracts == {cs_model_client.render_output_contract(task)}

    counted = next(t for t in TASKS if cs_task_checker._count_facts(t))
    contract = cs_model_client.render_output_contract(counted)
    for fact in counted["required_facts"]:
        kind = cs_model_client._FACT_TYPES[type(fact["value"])]
        assert f"{fact['name']} ({kind})" in contract
    assert "\nrows (optional): " in contract
    for fact in cs_task_checker._count_facts(counted):
        assert f"{fact['name']} (list of string row ids)" in contract


@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_chain_arm_end_to_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm: cs_compare.CompareArm
) -> None:
    _chain_ready(monkeypatch)
    fake = _install(monkeypatch, [_request_only(CALLBACK_CHAIN)] * 2)
    out = tmp_path / "out"
    cs_compare.run_compare(
        None,
        out,
        cap=10,
        model=ModelClient("model-x"),
        arm=arm,
        task_ids=("cs-dev-15",),
        chains=CHAINS,
    )
    assert len(fake.calls) == 2
    entry = _entry(out, "cs-dev-15")
    assert entry["status"] == "answered"
    assert entry["overall"] is True
    for verdict in ("facts", "structure", "state", "exposure"):
        assert entry[verdict] != "fail", verdict
    results = json.loads(fake.calls[1][1])["tool_results"]
    assert len(results) == 1
    result = results[0]["result"]
    assert results == [
        {
            "call": {"tool": CALLBACK_CHAIN, "arguments": {"account_id": "cs-acct-05"}},
            "result": result,
        }
    ]
    assert "facts" in result
    assert entry["tool_calls"] > 0


@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_leak_chain_arms_every_development_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm: cs_compare.CompareArm
) -> None:
    _chain_ready(monkeypatch)
    chain_set = cs_chain_arm.load_chain_index(CHAINS)
    ran = [
        t for t in TASKS if arm is cs_compare.CompareArm.CHAINS_BESIDE or t["intent"] in chain_set
    ]
    fake = _install(monkeypatch, [_answer()] * len(ran))
    cs_compare.run_compare(
        None, tmp_path / "out", cap=1000, model=ModelClient("model-x"), arm=arm, chains=CHAINS
    )
    assert len(fake.calls) == len(ran)
    expected_chains = cs_model_client.chain_arm_tools((), chain_set)
    chain_names = {e["name"] for e in expected_chains}
    allowed_keys = {"name", "description", "input_schema", "output_schema"}
    for task, (argv, raw, _) in zip(ran, fake.calls, strict=True):
        prompt = _assert_request_clean(task, argv, raw)
        offered_chains = [e for e in prompt["tools"] if e["name"] in chain_names]
        assert offered_chains == expected_chains
        for entry in offered_chains:
            assert set(entry) <= allowed_keys, entry["name"]
        for doc in chain_set.values():
            hidden = [
                doc["code"],
                doc["code_sha256"],
                doc["docstring"],
                *(json.dumps(ex["expected"], sort_keys=True) for ex in doc["examples"]),
                doc["provenance"]["author_ref"],
                doc["provenance"]["session_id"],
                *doc["provenance"]["source_task_ids"],
            ]
            for text in hidden:
                assert text not in raw, (task["id"], doc["name"], text)


@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_chain_arm_cap_counted_before_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm: cs_compare.CompareArm
) -> None:
    _chain_ready(monkeypatch)
    client = ModelClient("model-x")
    seen: list[int] = []
    fake = _install(
        monkeypatch,
        [_reply({"nonsense": 1})] * 8,
        on_call=lambda: seen.append(client.invocations),
    )
    out = tmp_path / "out"
    outcome = cs_compare.run_compare(
        None,
        out,
        cap=2,
        model=client,
        arm=arm,
        task_ids=("cs-dev-15", "cs-dev-16", "cs-dev-14"),
        chains=CHAINS,
    )
    assert len(fake.calls) == 2
    assert seen == [1, 2]
    assert outcome is CompareOutcome.CAP_REACHED
    assert _report(out)["tasks"][-1]["status"] == "not run"


@pytest.mark.parametrize("off", CHAIN_READY)
@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_chain_arm_setting_off_not_run_no_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm: cs_compare.CompareArm, off: str
) -> None:
    for env in CHAIN_READY:
        monkeypatch.setenv(env, "1")
    monkeypatch.delenv(off)
    fake = _install(monkeypatch, [])
    out = tmp_path / "out"
    cs_compare.run_compare(
        None, out, cap=1000, model=ModelClient("model-x"), arm=arm, chains=CHAINS
    )
    assert fake.calls == []
    entries = _report(out)["tasks"]
    assert entries
    assert all(entry["status"] == "not_run" for entry in entries)


def test_code_request_convention_derived(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = "sentinel-prelude-61a"
    monkeypatch.setattr(monty_executor, "_PRELUDE", sentinel)
    monkeypatch.setattr(monty_executor, "_MEMORY_LIMIT_BYTES", 12345)
    monkeypatch.setattr(cli, "_RUN_TIMEOUT_S", 7.5)
    task = READS[0]
    fake = _install(monkeypatch, [_reply({"code": "def run(tools, args):\n    return []\n"})])
    ModelClient("model-x").write_code(task, 0)
    instructions = json.loads(fake.calls[0][1])["code_instructions"]
    for needle in (
        sentinel,
        "12345",
        "7.5",
        "JSON list",
        json.dumps(cs_model_client.CODE_OUTPUTS, sort_keys=True),
    ):
        assert needle in instructions, needle
    operation = cs_compare._code_operation(task, "x", catalog.build_catalog(), "r")
    assert operation["entrypoint"] == cs_model_client.CODE_ENTRYPOINT
    assert operation["outputs"] == cs_model_client.CODE_OUTPUTS


def test_reask_carries_typed_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")
    task = READS[0]
    outcomes: list = []
    real_run = cli.run_submitted_operation

    def spy_run(*args, **kwargs):
        outcome = real_run(*args, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(cli, "run_submitted_operation", spy_run)
    fake = _install(
        monkeypatch,
        [
            _reply({"code": "def run(tools, args):\n    return missing_name\n"}),
            _reply({"code": "def run(tools, args):\n    return []\n"}),
            _answer(),
        ],
    )
    cs_compare.run_compare(
        None,
        tmp_path / "out",
        cap=10,
        model=ModelClient("model-x"),
        arm=cs_compare.CompareArm.CODE,
        task_ids=(task["id"],),
    )
    assert len(fake.calls) == 3
    assert outcomes[0].kind == "failed"
    prompts = [json.loads(prompt) for _, prompt, _ in fake.calls[:2]]
    assert prompts[0]["previous_run_failure"] is None
    assert outcomes[0].reason is not None
    assert prompts[1]["previous_run_failure"] == outcomes[0].reason
    assert prompts[1] != prompts[0]


def test_direct_results_labelled_with_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    task = TWO_STEP_READ
    steps = task["reference_sequence"]
    fake = _install(monkeypatch, [_call(s) for s in steps] + [_answer()])
    cs_compare.run_compare(
        None, tmp_path / "out", cap=10, model=ModelClient("model-x"), task_ids=(task["id"],)
    )
    assert len(fake.calls) == len(steps) + 1
    for k, (_, raw, _) in enumerate(fake.calls):
        prompt = json.loads(raw)
        assert prompt["request"] == "next_step"
        results = prompt["tool_results"]
        assert len(results) == k
        for entry, step in zip(results, steps[:k], strict=True):
            assert entry["call"] == {"tool": step["tool"], "arguments": step["arguments"]}
            assert isinstance(entry["result"], dict)


def test_dry_run_and_missing_never_reach_seam(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    cli.main(["cs-compare", "--cap", "1000", "--model", "dry-run", "--out", str(out)])
    assert _report(out)["outcome"] == "completed"
    with pytest.raises(SystemExit) as exited:
        cli.main(["cs-compare", "--cap", "10", "--out", str(tmp_path / "missing")])
    assert exited.value.code == 2
    assert cs_model_client._run_transport.calls == []


def test_real_model_selected_and_opaque(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sentinel = "sentinel-model-9c1e"
    model = cs_compare.select_model(sentinel)
    assert isinstance(model, ModelClient)
    task = READS[0]
    _install(monkeypatch, [_call(task["reference_sequence"][0]), _answer()])
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=10, model=model, task_ids=(task["id"],))
    assert _report(out)["model_ref"] == cs_model_client.MODEL_REF
    for name in (cs_compare.REPORT_NAME, "record.jsonl"):
        assert sentinel.encode() not in (out / name).read_bytes()


def test_cap_counts_every_transport_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _install(monkeypatch, [_reply({"nonsense": 1})] * 10)
    out = tmp_path / "out"
    outcome = cs_compare.run_compare(None, out, cap=3, model=ModelClient("model-x"))
    assert len(fake.calls) == 3
    assert outcome is CompareOutcome.CAP_REACHED
    entries = _report(out)["tasks"]
    for entry in entries[:3]:
        assert entry["status"] == "model_failed"
        assert entry["model_outcome"] == "malformed"
        assert entry["invocations"] == 1
    assert all(entry["status"] == "not run" for entry in entries[3:])


def test_per_task_bound(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    first, second = READS[0], READS[1]
    step0 = first["reference_sequence"][0]
    fake = _install(monkeypatch, [_call(step0)] * 16 + [_answer()])
    out = tmp_path / "out"
    cs_compare.run_compare(
        None, out, cap=1000, model=ModelClient("model-x"), task_ids=(first["id"], second["id"])
    )
    assert _entry(out, first["id"])["status"] == "task_bound_reached"
    assert _entry(out, first["id"])["invocations"] == 16
    assert _entry(out, second["id"])["status"] == "answered"
    assert len(fake.calls) == 17


@pytest.mark.parametrize("outcome", [o.value for o in ModelOutcome])
def test_failure_ends_only_that_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
    failing = {
        "malformed": _reply({"answer": 1, "extra": 2}),
        "refused": _reply({"answer": 1}, stop_reason="refusal"),
        "timed_out": subprocess.TimeoutExpired(["claude"], 120.0),
        "transport_failed": OSError("gone"),
        "multi_request": _reply({"answer": 1}, num_turns=3),
    }[outcome]
    first, second = READS[0], READS[1]
    _install(monkeypatch, [failing, _answer(), _answer()])
    out = tmp_path / "out"
    cs_compare.run_compare(
        None, out, cap=1000, model=ModelClient("model-x"), task_ids=(first["id"], second["id"])
    )
    entry = _entry(out, first["id"])
    assert entry["status"] == "model_failed"
    assert entry["model_outcome"] == outcome
    assert entry["invocations"] == 1
    assert _entry(out, second["id"])["status"] == "answered"
    assert _entry(out, second["id"])["model_outcome"] is None


def test_model_wait_excluded_from_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    t = [0.0]
    task = TWO_STEP_READ
    replies = [_call(s) for s in task["reference_sequence"]] + [_answer()]

    def advance() -> None:
        t[0] += 31

    _install(monkeypatch, replies, on_call=advance)
    out = tmp_path / "out"
    cs_compare.run_compare(
        None, out, cap=100, model=ModelClient("model-x"), task_ids=(task["id"],),
        clock=lambda: t[0],
    )
    entry = _entry(out, task["id"])
    assert entry["status"] == "answered"
    assert entry["refusals"] == 0
    assert entry["tool_calls"] == len(task["reference_sequence"])


def test_model_wait_keeps_grant_alive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    t = [0.0]
    task = WRITES[0]
    calls = [_call(s) for s in task["reference_sequence"]]
    at = cs_compare._consent_after(task)
    replies = calls[:at] + [_answer()] + calls[at:] + [_answer()]

    def advance() -> None:
        t[0] += 31

    _install(monkeypatch, replies, on_call=advance)
    out = tmp_path / "out"
    cs_compare.run_compare(
        None, out, cap=100, model=ModelClient("model-x"), task_ids=(task["id"],),
        clock=lambda: t[0],
    )
    entry = _entry(out, task["id"])
    assert entry["consent_grants"] == 1
    assert entry["refusal"] is None
    assert entry["status"] == "answered"
    assert entry["refusals"] == 0


def test_deadline_fires_outside_model_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    t = [0.0]
    task = TWO_STEP_READ
    real_call = BackendState.call

    def slow_call(self, tool_name, args):
        t[0] += 31
        return real_call(self, tool_name, args)

    monkeypatch.setattr(BackendState, "call", slow_call)
    _install(monkeypatch, [_call(s) for s in task["reference_sequence"]] + [_answer()])
    out = tmp_path / "out"
    cs_compare.run_compare(
        None, out, cap=100, model=ModelClient("model-x"), task_ids=(task["id"],),
        clock=lambda: t[0],
    )
    entry = _entry(out, task["id"])
    assert entry["status"] == "refused"
    assert entry["refusal"] == "deadline_passed"
    assert entry["tool_calls"] == 1


def _grant_gateway(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, t: list[float]):
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    task = WRITES[0]
    written = task["consented_write"]
    built = catalog.build_catalog()
    state = BackendState()
    guard = cs_compare._GuardClock(lambda: t[0])
    gateway = Gateway(
        built,
        tmp_path / "record.jsonl",
        "s",
        "t",
        "local",
        clock=guard.now,
        tool_backend=state.call,
        record_owner=state.record_owner,
    )
    gateway.issue_consent_grant(written["tool"], written["arguments"], 30)
    capability = Capability(
        "exec-1",
        {written["tool"]: built[written["tool"]].schema_sha256},
        frozenset({built[written["tool"]].effect_class}),
        guard.now() + 1000,
    )
    step = next(s for s in task["reference_sequence"] if s["tool"] == written["tool"])
    return guard, gateway, capability, step


def test_grant_expiry_fires_outside_model_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    t = [0.0]
    guard, gateway, capability, step = _grant_gateway(monkeypatch, tmp_path / "a", t)
    t[0] += 31
    with pytest.raises(Refused) as refused:
        gateway.call(capability, step["tool"], step["arguments"])
    assert refused.value.reason == "consent_grant_expired"

    t = [0.0]
    guard, gateway, capability, step = _grant_gateway(monkeypatch, tmp_path / "b", t)

    def advance() -> None:
        t[0] += 31

    guard.wait(advance)
    assert guard.now() == 0.0
    gateway.call(capability, step["tool"], step["arguments"])


def test_model_wait_counted_when_model_call_raises() -> None:
    t = [0.0]
    guard = cs_compare._GuardClock(lambda: t[0])

    def failing() -> None:
        t[0] += 31
        raise ModelClientError(ModelOutcome.TIMED_OUT)

    with pytest.raises(ModelClientError) as failed:
        guard.wait(failing)
    assert failed.value.outcome is ModelOutcome.TIMED_OUT
    assert guard.now() == 0.0
    t[0] += 5
    assert guard.now() == 5.0


@pytest.mark.parametrize("stop", [KeyboardInterrupt(), RuntimeError("unexpected")])
def test_report_keeps_finished_tasks_when_a_later_task_stops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stop: BaseException
) -> None:
    """Fails if an interrupted run loses the entries of tasks that finished."""
    _install(monkeypatch, [_answer(), _answer(), stop])
    first, second, third = READS[0], READS[1], READS[2]
    out = tmp_path / "out"
    with pytest.raises(type(stop)):
        cs_compare.run_compare(
            None,
            out,
            cap=1000,
            model=ModelClient("model-x"),
            task_ids=(first["id"], second["id"], third["id"]),
        )
    report = _report(out)
    assert [e["task"] for e in report["tasks"]] == [first["id"], second["id"]]
    for entry in report["tasks"]:
        assert entry["status"] == "answered"
        assert "tool_calls" in entry and "refusals" in entry
    assert not (out / ".report.json.tmp").exists()


def test_report_on_disk_parses_after_every_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails if the report is not rewritten whole after each task plus once at the end."""
    original = cs_compare.store._replace_atomically
    lengths: list[int] = []

    def spy(path, data, mode=None):
        original(path, data, mode)
        lengths.append(len(json.loads(path.read_text(encoding="utf-8"))["tasks"]))

    monkeypatch.setattr(cs_compare.store, "_replace_atomically", spy)
    _install(monkeypatch, [_answer()] * 3)
    out = tmp_path / "out"
    cs_compare.run_compare(
        None,
        out,
        cap=1000,
        model=ModelClient("model-x"),
        task_ids=(READS[0]["id"], READS[1]["id"], READS[2]["id"]),
    )
    assert lengths == [1, 2, 3, 3]
