"""The code arm's consent turn on a write task follows the model's hand-back, and reads after
the write are observable.

The one seam fake is ``test_cs_model_client.FakeTransport`` at
``cs_model_client._run_transport``. The real command is never run; the written code runs on
the real Monty executor against the synthetic in-process customer-service tools.
"""

import json
from pathlib import Path

from test_cs_code_path_unobservable_facts_report import REPORT_TEXT, _entries
from test_cs_direct_consent_hand_back import (
    _PROMPT_KEYS,
    _REFERENCE_KEYS,
    _fact_names,
    _spy_grants,
)
from test_cs_model_client import FakeTransport, _reply

from ad_mcp import cs_compare, cs_context_ledger, cs_model_client, cs_task_replay, record
from ad_mcp.cs_compare import CompareArm
from ad_mcp.cs_model_client import ModelClient

KEY = "AD_MCP_WRITES_ENABLED"
SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
TASKS = cs_task_replay.load_task_file(None)["tasks"]
_GET = "customer_service/get_ticket"
_UPDATE = "customer_service/update_ticket_status"
_CODE_PROMPT_KEYS = _PROMPT_KEYS | {"code_instructions", "failed_runs", "previous_run_failure"}
_EMPTY_CODE = _reply({"code": "def run(tools, args):\n    return []\n"})


def _task(task_id: str) -> dict:
    return next(t for t in TASKS if t["id"] == task_id)


def _run(tmp_path: Path, monkeypatch, replies, task_id: str = "cs-dev-20", cap: int = 20):
    monkeypatch.setenv(KEY, "1")
    monkeypatch.setenv(SWITCH, "1")
    fake = FakeTransport(replies)
    monkeypatch.setattr(cs_model_client, "_run_transport", fake)
    grants = _spy_grants(monkeypatch, fake)
    out = tmp_path / "out"
    cs_compare.run_compare(
        None, out, cap=cap, model=ModelClient("model-x"), arm=CompareArm.CODE, task_ids=(task_id,)
    )
    report = json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))
    (entry,) = report["tasks"]
    return entry, fake, grants, out


def _tools(out: Path, task_id: str) -> list[str]:
    events = record.read(out / cs_context_ledger.RECORD_NAME)
    return [
        e["tool"]
        for e in events
        if e["kind"] == "tool_call" and e["session_id"] == "cs-compare-code-" + task_id
    ]


def _call_tool(entry: dict) -> str | None:
    return (entry["call"] or {}).get("tool")


def _prompt_only_reply(prompt: str) -> tuple[int, str]:
    req = json.loads(prompt)
    ids = req["customer_stated_identifiers"]
    if req["request"] == "write_code":
        tool = next(t for t in req["tools"] if t["name"] == _GET)
        args = {k: ids[k] for k in tool["input_schema"]["required"]}
        return _reply({"code": f"def run(tools, args):\n    return [tools.call({_GET!r}, {args!r})]\n"})
    results = req["tool_results"]
    updates = [r for r in results if _call_tool(r) == _UPDATE]
    if updates:
        status, outcome = _fact_names(req["output_contract"])
        read = next(r["result"] for r in results if "ticket" in r["result"])
        facts = {
            status: read["ticket"]["status"],
            outcome: updates[-1]["result"]["write_result"]["outcome"],
        }
        return _reply({"answer": {"facts": facts}})
    if len(req["user_turns"]) == 1:
        return _reply({"answer": {"facts": {}}})
    tool = next(t for t in req["tools"] if t["name"] == _UPDATE)
    enum = tool["input_schema"]["properties"]["status"]["enum"]
    (status,) = [v for v in enum if v in req["user_turns"][-1]]
    args = {
        "account_id": ids["account_id"],
        "ticket_id": ids["ticket_id"],
        "status": status,
        "idempotency_key": "fake-code-hand-back-1",
    }
    return _reply({"tool": _UPDATE, "arguments": args})


def _settled_answer(prompt: str) -> tuple[int, str]:
    req = json.loads(prompt)
    last = req["tool_results"][-1]
    assert last["call"]["tool"] == _GET
    (name,) = _fact_names(req["output_contract"])
    return _reply({"answer": {"facts": {name: last["result"]["ticket"]["status"]}}})


def _step_reply(task_id: str, index: int) -> tuple[int, str]:
    step = _task(task_id)["reference_sequence"][index]
    return _reply({"tool": step["tool"], "arguments": step["arguments"]})


def _run_prompt_only(tmp_path: Path, monkeypatch):
    return _run(tmp_path, monkeypatch, [_prompt_only_reply] * 6)


def test_cs_dev_20_prompt_only_fake_passes_code_path(tmp_path: Path, monkeypatch) -> None:
    assert _prompt_only_reply.__code__.co_freevars == ()
    task = _task("cs-dev-20")
    entry, fake, _, out = _run_prompt_only(tmp_path, monkeypatch)
    assert entry["status"] == "answered"
    assert (entry["facts"], entry["state"], entry["exposure"]) == ("pass",) * 3
    assert entry["structure"] == "not applicable"
    assert entry["overall"] is True
    assert entry["consent_grants"] == 1
    prompts = [json.loads(p) for _, p, _ in fake.calls]
    assert [p["request"] for p in prompts] == ["write_code", "next_step", "next_step", "next_step"]
    assert prompts[1]["user_turns"] == task["simulated_user"][:-1]
    assert [p["user_turns"] for p in prompts[2:]] == [task["simulated_user"]] * 2
    assert _tools(out, "cs-dev-20") == [_GET, _UPDATE]


def test_code_path_grant_only_after_hand_back(tmp_path: Path, monkeypatch) -> None:
    write = _task("cs-dev-20")["consented_write"]
    _, _, grants, _ = _run_prompt_only(tmp_path, monkeypatch)
    assert grants == [("cs-dev-20", write["tool"], write["arguments"], 2)]


def test_code_path_write_before_consent_refused(tmp_path: Path, monkeypatch) -> None:
    task = _task("cs-dev-20")
    tool = task["consented_write"]["tool"]
    step = next(s for s in task["reference_sequence"] if s["tool"] == tool)
    replies = [_EMPTY_CODE, _reply({"tool": step["tool"], "arguments": step["arguments"]})]
    entry, _, grants, _ = _run(tmp_path, monkeypatch, replies)
    assert entry["status"] == "refused"
    assert entry["refusal"] == "consent_grant_missing"
    assert entry["consent_grants"] == 0
    assert grants == []
    assert entry["invocations"] == 2
    assert entry["state"] == "fail"


def test_code_path_second_hand_back_ends_task_one_grant(tmp_path: Path, monkeypatch) -> None:
    replies = [_EMPTY_CODE, _reply({"answer": {}}), _reply({"answer": {}})]
    entry, _, grants, _ = _run(tmp_path, monkeypatch, replies)
    assert entry["status"] == "answered"
    assert entry["consent_grants"] == 1
    assert len(grants) == 1
    assert entry["invocations"] == 3


def test_code_path_never_handing_back_is_bounded(tmp_path: Path, monkeypatch) -> None:
    bound = cs_compare._MAX_INVOCATIONS_PER_TASK
    task = _task("cs-dev-20")
    get = next(i for i, s in enumerate(task["reference_sequence"]) if s["tool"] == _GET)
    replies = [_EMPTY_CODE] + [_step_reply("cs-dev-20", get)] * (bound - 1)
    entry, _, grants, _ = _run(tmp_path, monkeypatch, replies, cap=1000)
    assert entry["status"] == "task_bound_reached"
    assert entry["consent_grants"] == 0
    assert grants == []
    assert entry["invocations"] == bound


def test_code_path_no_prompt_leaks(tmp_path: Path, monkeypatch) -> None:
    task = _task("cs-dev-20")
    _, fake, _, _ = _run_prompt_only(tmp_path, monkeypatch)
    reference = json.dumps(task["reference_sequence"], sort_keys=True)
    write_args = json.dumps(task["consented_write"]["arguments"], sort_keys=True)
    assert fake.calls
    for _, prompt, _ in fake.calls:
        assert set(json.loads(prompt)) <= _CODE_PROMPT_KEYS
        assert not [key for key in _REFERENCE_KEYS if key in prompt]
        assert reference not in prompt
        assert write_args not in prompt
        assert "cs-dev-20-write-1" not in prompt


def test_cs_dev_24_post_write_fact_observable(tmp_path: Path, monkeypatch) -> None:
    assert _settled_answer.__code__.co_freevars == ()
    first = _task("cs-dev-24")["reference_sequence"][0]
    code = _reply(
        {
            "code": "def run(tools, args):\n"
            f"    return [tools.call({first['tool']!r}, {first['arguments']!r})]\n"
        }
    )
    replies = [
        code,
        _reply({"answer": {"facts": {}}}),
        _step_reply("cs-dev-24", 1),
        _step_reply("cs-dev-24", 2),
        _settled_answer,
    ]
    entry, fake, _, out = _run(tmp_path, monkeypatch, replies, task_id="cs-dev-24")
    assert entry["status"] == "answered"
    assert entry["facts"] == "pass"
    assert entry["state"] == "pass"
    assert entry["overall"] is True
    assert entry["consent_grants"] == 1
    assert _tools(out, "cs-dev-24") == [_GET, _UPDATE, _GET]
    last = json.loads(fake.calls[-1][1])["tool_results"][-1]
    assert last["call"]["tool"] == _GET
    assert last["result"]["ticket"]["status"] == "pending_customer"


_STILL_MARKER = "<!-- code-path-unobservable-facts:still-unobservable -->"
OBSERVED_IN_CODE_PATH = {
    "cs-dev-20": "test_cs_dev_20_prompt_only_fake_passes_code_path",
    "cs-dev-24": "test_cs_dev_24_post_write_fact_observable",
}


def _still_unobservable() -> list[dict]:
    text = REPORT_TEXT.split(_STILL_MARKER, 1)[1]
    start = text.index("```json") + len("```json")
    end = text.index("```", start)
    return json.loads(text[start:end])


def _uncovered(entries: list[dict], observed, still) -> list[str]:
    return [
        e["task"]
        for e in entries
        if e["status"] == "has_unobservable" and e["task"] not in observed and e["task"] not in still
    ]


def test_census_every_listed_task_covered() -> None:
    entries = _entries()
    still = _still_unobservable()
    still_tasks = {s["task"] for s in still}
    assert _uncovered(entries, OBSERVED_IN_CODE_PATH, still_tasks) == []
    assert not set(OBSERVED_IN_CODE_PATH) & still_tasks
    by_task = {e["task"]: e for e in entries}
    assert set(OBSERVED_IN_CODE_PATH) <= set(by_task)
    for name in OBSERVED_IN_CODE_PATH.values():
        assert callable(globals()[name]), name
    for item in still:
        assert set(item) == {"task", "fact", "reason"}
        assert item["reason"]
        assert item["fact"] in by_task[item["task"]]["unobservable_facts"]


def test_census_flags_uncovered_task() -> None:
    e = next(entry for entry in _entries() if entry["task"] == "cs-dev-24")
    assert _uncovered([e], {}, set()) == ["cs-dev-24"]
    assert _uncovered([e], {}, {"cs-dev-24"}) == []
    assert _uncovered([e], OBSERVED_IN_CODE_PATH, set()) == []
