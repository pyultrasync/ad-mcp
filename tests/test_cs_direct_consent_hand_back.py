"""The direct arm's consent turn on a write task follows the model's hand-back.

The one seam fake is ``test_cs_model_client.FakeTransport`` at
``cs_model_client._run_transport``. The real command is never run, and only the
synthetic customer-service fixtures are used.
"""

import json
from collections import defaultdict
from pathlib import Path

from test_cs_model_client import FakeTransport, _reply

from ad_mcp import (
    cs_compare,
    cs_context_ledger,
    cs_model_client,
    cs_task_replay,
    gateway,
    record,
)
from ad_mcp.cs_model_client import ModelClient
from ad_mcp.cs_standin import StandIn

KEY = "AD_MCP_WRITES_ENABLED"
TASK_ID = "cs-dev-20"
TASKS = cs_task_replay.load_task_file(None)["tasks"]
WRITE = [t for t in TASKS if t["kind"] == "write"]
_GET = "customer_service/get_ticket"
_UPDATE = "customer_service/update_ticket_status"
_PROMPT_KEYS = frozenset(
    {
        "request",
        "output_contract",
        "customer_stated_identifiers",
        "user_turns",
        "tools",
        "tool_results",
    }
)
_REFERENCE_KEYS = (
    "required_facts",
    "reference_sequence",
    "derivation",
    "expected_state",
    "consented_write",
)
_REFERENCE_KEY = "cs-dev-20-write-1"


def _task() -> dict:
    return next(t for t in TASKS if t["id"] == TASK_ID)


def _fact_names(contract: str) -> list[str]:
    (line,) = [ln for ln in contract.split("\n") if ln.startswith("facts: ")]
    return [entry.rsplit(" (", 1)[0] for entry in line[len("facts: ") :].split(", ")]


def _prompt_only_reply(prompt: str) -> tuple[int, str]:
    req = json.loads(prompt)
    by_tool = {r["call"]["tool"]: r["result"] for r in req["tool_results"]}
    ids = req["customer_stated_identifiers"]
    if _UPDATE in by_tool:
        status, outcome = _fact_names(req["output_contract"])
        facts = {
            status: by_tool[_GET]["ticket"]["status"],
            outcome: by_tool[_UPDATE]["write_result"]["outcome"],
        }
        return _reply({"answer": {"facts": facts}})
    if _GET not in by_tool:
        tool = next(t for t in req["tools"] if t["name"] == _GET)
        args = {k: ids[k] for k in tool["input_schema"]["required"]}
        return _reply({"tool": _GET, "arguments": args})
    if len(req["user_turns"]) == 1:
        return _reply({"answer": {"facts": {}}})
    tool = next(t for t in req["tools"] if t["name"] == _UPDATE)
    enum = tool["input_schema"]["properties"]["status"]["enum"]
    (status,) = [v for v in enum if v in req["user_turns"][-1]]
    args = {
        "account_id": ids["account_id"],
        "ticket_id": ids["ticket_id"],
        "status": status,
        "idempotency_key": "fake-hand-back-1",
    }
    return _reply({"tool": _UPDATE, "arguments": args})


def _spy_grants(monkeypatch, fake: FakeTransport) -> list[tuple]:
    calls: list[tuple] = []
    real = gateway.Gateway.issue_consent_grant

    def spy(self, tool, args, ttl_s):
        calls.append((self._task_id, tool, args, len(fake.calls)))
        return real(self, tool, args, ttl_s)

    monkeypatch.setattr(gateway.Gateway, "issue_consent_grant", spy)
    return calls


def _run(tmp_path: Path, monkeypatch, replies, cap: int = 10):
    monkeypatch.setenv(KEY, "1")
    fake = FakeTransport(replies)
    monkeypatch.setattr(cs_model_client, "_run_transport", fake)
    grants = _spy_grants(monkeypatch, fake)
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=cap, model=ModelClient("model-x"), task_ids=(TASK_ID,))
    report = json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))
    (entry,) = report["tasks"]
    return entry, fake, grants, out


def _run_prompt_only(tmp_path: Path, monkeypatch):
    return _run(tmp_path, monkeypatch, [_prompt_only_reply] * 6)


def _get_call() -> tuple[int, str]:
    step = next(s for s in _task()["reference_sequence"] if s["tool"] == _GET)
    return _reply({"tool": step["tool"], "arguments": step["arguments"]})


def test_cs_dev_20_prompt_only_fake_passes(tmp_path: Path, monkeypatch) -> None:
    assert _prompt_only_reply.__code__.co_freevars == ()
    task = _task()
    entry, fake, _, out = _run_prompt_only(tmp_path, monkeypatch)
    assert entry["status"] == "answered"
    assert (entry["facts"], entry["state"], entry["exposure"]) == ("pass",) * 3
    assert entry["structure"] == "not applicable"
    assert entry["overall"] is True
    assert entry["consent_grants"] == 1
    events = record.read(out / cs_context_ledger.RECORD_NAME)
    assert sum(1 for e in events if e["kind"] == "tool_call") == 2
    prompts = [json.loads(p) for _, p, _ in fake.calls]
    assert len(prompts) == 4
    assert [p["request"] for p in prompts] == ["next_step"] * 4
    assert [p["user_turns"] for p in prompts[:2]] == [task["simulated_user"][:-1]] * 2
    assert [p["user_turns"] for p in prompts[2:]] == [task["simulated_user"]] * 2
    assert len(prompts[-1]["tool_results"]) == 2


def test_grant_only_after_hand_back(tmp_path: Path, monkeypatch) -> None:
    task = _task()
    _, _, grants, _ = _run_prompt_only(tmp_path, monkeypatch)
    write = task["consented_write"]
    assert grants == [(TASK_ID, write["tool"], write["arguments"], 2)]


def test_write_before_consent_refused(tmp_path: Path, monkeypatch) -> None:
    task = _task()
    tool = task["consented_write"]["tool"]
    step = next(s for s in task["reference_sequence"] if s["tool"] == tool)
    reply = _reply({"tool": step["tool"], "arguments": step["arguments"]})
    entry, _, grants, _ = _run(tmp_path, monkeypatch, [reply])
    assert entry["status"] == "refused"
    assert entry["refusal"] == "consent_grant_missing"
    assert entry["consent_grants"] == 0
    assert grants == []
    assert entry["invocations"] == 1
    assert entry["state"] == "fail"


def test_second_hand_back_ends_task_one_grant(tmp_path: Path, monkeypatch) -> None:
    replies = [_reply({"answer": {}}), _reply({"answer": {}})]
    entry, _, grants, _ = _run(tmp_path, monkeypatch, replies)
    assert entry["status"] == "answered"
    assert entry["consent_grants"] == 1
    assert len(grants) == 1
    assert entry["invocations"] == 2


def test_never_handing_back_is_bounded(tmp_path: Path, monkeypatch) -> None:
    bound = cs_compare._MAX_INVOCATIONS_PER_TASK
    entry, _, grants, _ = _run(tmp_path, monkeypatch, [_get_call()] * bound, cap=1000)
    assert entry["status"] == "task_bound_reached"
    assert entry["consent_grants"] == 0
    assert grants == []
    assert entry["invocations"] == bound


def test_no_prompt_leaks(tmp_path: Path, monkeypatch) -> None:
    task = _task()
    _, fake, _, _ = _run_prompt_only(tmp_path, monkeypatch)
    reference = json.dumps(task["reference_sequence"], sort_keys=True)
    write_args = json.dumps(task["consented_write"]["arguments"], sort_keys=True)
    assert fake.calls
    for _, prompt, _ in fake.calls:
        assert set(json.loads(prompt)) <= _PROMPT_KEYS
        assert not [key for key in _REFERENCE_KEYS if key in prompt]
        assert reference not in prompt
        assert write_args not in prompt
        assert _REFERENCE_KEY not in prompt


def test_stand_in_one_grant_per_write_task(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(KEY, "1")
    fake = FakeTransport([])
    grants = _spy_grants(monkeypatch, fake)
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=1000, model=StandIn("dry-run"))
    report = json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))
    entries = [e for e in report["tasks"] if e["kind"] == "write"]
    assert {e["task"] for e in entries} == {t["id"] for t in WRITE}
    for entry in entries:
        assert entry["consent_grants"] == 1
        assert entry["status"] == "answered"
        assert entry["overall"] is True
    grouped: dict[str, list[tuple]] = defaultdict(list)
    for task_id, tool, args, _ in grants:
        grouped[task_id].append((tool, args))
    assert grouped == {
        t["id"]: [(t["consented_write"]["tool"], t["consented_write"]["arguments"])] for t in WRITE
    }
