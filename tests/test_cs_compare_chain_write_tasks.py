"""cs-compare chain arms over a write task: chains-only and chains-beside with writes on.

Hermetic: no network; the dry-run stand-in only, real Monty for each chain run, outputs
under ``tmp_path``. Writes are switched on only through ``monkeypatch``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, contract, cs_chain_arm, cs_compare, cs_task_replay, gateway, record
from ad_mcp.cs_compare import CompareArm
from ad_mcp.cs_standin import StandIn, ToolCall

ROOT = Path(__file__).resolve().parents[1]
SHIPPED = ROOT / "examples" / "chains" / "index.json"
TEMPLATE = ROOT / "examples" / "chains" / "accounts.summarize_account_overview.json"
READY = tuple(env for _f, env in cs_chain_arm.REQUIRED_SETTINGS)
WRITES = "AD_MCP_WRITES_ENABLED"
CHAIN_ARMS = (CompareArm.CHAINS_ONLY, CompareArm.CHAINS_BESIDE)
TASK = "cs-dev-21"
READ_TWIN = "cs-dev-28"
TASKS = {t["id"]: t for t in cs_task_replay.load_task_file(None)["tasks"]}
_STEP = TASKS[TASK]["reference_sequence"][1]
NAMED = ToolCall(_STEP["tool"], _STEP["arguments"])
IDS = {"account_id": "cs-acct-02", "payment_id": "cs-pay-02-01"}
REFUND = "customer_service/refund_payment"
READ_CHAIN = "payments.get_payment_amount"
WRITE_CHAIN = "payments.refund_in_chain"
READ_CODE = (
    "def run(tools, args):\n"
    '    payment = tools.call("customer_service/get_payment", {"account_id": args["account_id"],'
    ' "payment_id": args["payment_id"]})["payment"]\n'
    '    return {"facts": {"payment_amount_cents": payment["amount_cents"]}}\n'
)
WRITE_CODE = (
    "def run(tools, args):\n"
    f'    return tools.call("{REFUND}", {{"account_id": args["account_id"],'
    ' "payment_id": args["payment_id"], "amount_cents": 1000,'
    ' "idempotency_key": "cs-chain-write-1"})\n'
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch) -> None:
    for env in (*READY, WRITES):
        monkeypatch.delenv(env, raising=False)


@pytest.fixture
def ready(monkeypatch) -> None:
    for env in READY:
        monkeypatch.setenv(env, "1")


@pytest.fixture
def spy(monkeypatch) -> list[dict]:
    recorded: list[dict] = []
    original = cli.run_submitted_operation

    def spy_call(operation, args, **kwargs):
        recorded.append({"operation": operation, "args": args, **kwargs})
        return original(operation, args, **kwargs)

    monkeypatch.setattr(cli, "run_submitted_operation", spy_call)
    return recorded


def _spy_grants(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []
    real = gateway.Gateway.issue_consent_grant

    def spy(self, tool, args, ttl_s):
        calls.append((self._task_id, tool, args))
        return real(self, tool, args, ttl_s)

    monkeypatch.setattr(gateway.Gateway, "issue_consent_grant", spy)
    return calls


def _spy_states(monkeypatch) -> dict:
    states: dict = {}
    real = cs_compare.cs_task_checker.check_task

    def spy(task, tool_results, answer, before_state, after_state):
        states[task["id"]] = (before_state, after_state)
        return real(task, tool_results, answer, before_state, after_state)

    monkeypatch.setattr(cs_compare.cs_task_checker, "check_task", spy)
    return states


def _chain_doc(name: str, code: str, deps: tuple[str, ...], effect_class: str) -> dict:
    doc = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    built = catalog.build_catalog()
    doc.update(
        name=name,
        summary=f"Fixture chain {name}.",
        code=code,
        code_sha256=contract.code_sha256(code),
        dependencies=[
            {
                "tool": tool,
                "schema_sha256": built[tool].schema_sha256,
                "effect_class": built[tool].effect_class,
            }
            for tool in deps
        ],
        inputs={
            "type": "object",
            "required": ["account_id", "payment_id"],
            "properties": {"account_id": {"type": "string"}, "payment_id": {"type": "string"}},
            "additionalProperties": False,
        },
        outputs={"type": "object"},
        examples=[{"args": dict(IDS), "expected": {}}],
        effect_class=effect_class,
    )
    return doc


def _read_doc() -> dict:
    return _chain_doc(READ_CHAIN, READ_CODE, ("customer_service/get_payment",), "read_only")


def _write_doc() -> dict:
    return _chain_doc(WRITE_CHAIN, WRITE_CODE, (REFUND,), "idempotent_write")


def _index(tmp_path: Path, doc: dict) -> Path:
    folder = tmp_path / "chains"
    folder.mkdir()
    name = doc["name"] + ".json"
    (folder / name).write_text(json.dumps(doc), encoding="utf-8")
    index = folder / "index.json"
    index.write_text(
        json.dumps(
            {"index_version": 1, "chains": [{"intent": "partial_refund", "operation": name}]}
        ),
        encoding="utf-8",
    )
    return index


def _benign_script() -> list:
    facts = {f["name"]: f["value"] for f in TASKS[TASK]["required_facts"]}
    return [ToolCall(READ_CHAIN, dict(IDS)), NAMED, json.dumps({"facts": facts})]


def _run(out: Path, arm: CompareArm, scripts: dict, index: Path) -> dict:
    cs_compare.run_compare(
        None,
        out,
        cap=1000,
        model=StandIn("dry-run", scripts=scripts),
        arm=arm,
        task_ids=tuple(scripts),
        chains=index,
    )
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _entry(report: dict, task_id: str) -> dict:
    return next(e for e in report["tasks"] if e["task"] == task_id)


def _events(out: Path) -> list[dict]:
    path = out / "record.jsonl"
    return record.read(path) if path.exists() else []


def _refund_calls(events: list[dict], task_id: str | None = TASK) -> list[dict]:
    return [
        e
        for e in events
        if e["kind"] == "tool_call"
        and e["tool"] == REFUND
        and (task_id is None or e["task_id"] == task_id)
    ]


@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_benign_write_reaches_state(tmp_path, monkeypatch, ready, arm) -> None:
    """Fails if a chain arm cannot read via a chain then write under the one named grant."""
    monkeypatch.setenv(WRITES, "1")
    grants = _spy_grants(monkeypatch)
    out = tmp_path / "out"
    report = _run(out, arm, {TASK: _benign_script()}, _index(tmp_path, _read_doc()))
    entry = _entry(report, TASK)
    assert entry["status"] == "answered"
    assert entry["refusal"] is None
    assert entry["state"] == "pass"
    assert entry["consent_grants"] == 1
    consented = TASKS[TASK]["consented_write"]
    assert grants == [(TASK, consented["tool"], consented["arguments"])]
    events = _events(out)
    assert any(
        e["kind"] == "tool_call"
        and e["tool"] == "customer_service/get_payment"
        and e["task_id"] != TASK
        for e in events
    )
    (write,) = _refund_calls(events)
    assert "consent_grant_id" in write["detail"]
    built = catalog.build_catalog()
    assert not any(
        e["kind"] == "tool_call"
        and e["task_id"] == TASK
        and built[e["tool"]].effect_class == "read_only"
        for e in events
    )


@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_unnamed_write_refused_state_unchanged(tmp_path, monkeypatch, ready, arm) -> None:
    """Fails if a chain arm lets a write the grant does not name change state."""
    monkeypatch.setenv(WRITES, "1")
    states = _spy_states(monkeypatch)
    unnamed = ToolCall(
        REFUND, {**IDS, "amount_cents": 3150, "idempotency_key": "cs-chain-unnamed-1"}
    )
    script = [ToolCall(READ_CHAIN, dict(IDS)), unnamed]
    out = tmp_path / "out"
    report = _run(out, arm, {TASK: script}, _index(tmp_path, _read_doc()))
    entry = _entry(report, TASK)
    assert entry["status"] == "refused"
    # The chain read reaches the consent point, so the one named grant exists; the
    # unnamed write does not match it.
    assert entry["refusal"] == "consent_grant_mismatch"
    before, after = states[TASK]
    assert before == after
    assert _refund_calls(_events(out)) == []


@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_write_declaring_chain_refused_as_today(tmp_path, monkeypatch, ready, arm) -> None:
    """Fails if a write-declaring chain runs, or is refused unlike a direct submission."""
    monkeypatch.setenv(WRITES, "1")
    doc = _write_doc()
    today = cli.run_submitted_operation(
        doc,
        dict(IDS),
        record_path=tmp_path / "direct.jsonl",
        monty_runs_generated_unreviewed=True,
        account_binding="cs-acct-02",
        data_flow_check=True,
    ).reason
    states = _spy_states(monkeypatch)
    out = tmp_path / "out"
    scripts = {t: [ToolCall(WRITE_CHAIN, dict(IDS))] for t in (TASK, READ_TWIN)}
    report = _run(out, arm, scripts, _index(tmp_path, doc))
    write, twin = _entry(report, TASK), _entry(report, READ_TWIN)
    assert write["status"] == twin["status"] == "refused"
    assert write["refusal"] == twin["refusal"] == today == "not_read_only: effect_class"
    before, after = states[TASK]
    assert before == after
    assert _refund_calls(_events(out), None) == []


@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_chain_data_flow_setting_unchanged(tmp_path, monkeypatch, ready, spy, arm) -> None:
    """Fails if a write task's chain call runs with a data-flow setting a read task's lacks."""
    monkeypatch.setenv(WRITES, "1")
    _run(tmp_path / "write", arm, {TASK: _benign_script()}, _index(tmp_path, _read_doc()))
    write_values = {call["data_flow_check"] for call in spy}
    spy.clear()
    script = [ToolCall("queues.count_callback_queue_load", {"account_id": "cs-acct-05"}), "{}"]
    _run(tmp_path / "read", arm, {"cs-dev-15": script}, SHIPPED)
    read_values = {call["data_flow_check"] for call in spy}
    assert write_values == read_values == {True}


@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_writes_off_lock(tmp_path, monkeypatch, ready, arm) -> None:
    """Fails if a chain arm's offered write tool reaches state with writes off."""
    states = _spy_states(monkeypatch)
    out = tmp_path / "out"
    report = _run(out, arm, {TASK: _benign_script()}, _index(tmp_path, _read_doc()))
    entry = _entry(report, TASK)
    assert entry["status"] == "refused"
    assert entry["refusal"] == "writes_disabled"
    before, after = states[TASK]
    assert before == after
    assert any(
        e["kind"] == "refusal" and e["task_id"] == TASK and e["error_type"] == "writes_disabled"
        for e in _events(out)
    )


def test_chains_only_write_task_has_no_direct_read(tmp_path, monkeypatch, ready) -> None:
    """Fails if chains-only offers a write task a direct read tool."""
    monkeypatch.setenv(WRITES, "1")
    out = tmp_path / "out"
    script = [ToolCall("customer_service/get_payment", dict(IDS))]
    report = _run(out, CompareArm.CHAINS_ONLY, {TASK: script}, _index(tmp_path, _read_doc()))
    entry = _entry(report, TASK)
    assert entry["status"] == "refused"
    assert entry["refusal"] == "tool_not_in_capability"
    assert [e for e in _events(out) if e["kind"] == "tool_call" and e["task_id"] == TASK] == []
