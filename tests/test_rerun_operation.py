"""Tests for ``ad-mcp rerun-operation``: a model-free rerun of one promoted_reviewed operation.

Hermetic: the store and record live under ``tmp_path``, the promotion ledger is redirected to
``tmp_path`` by conftest, and the model transport is replaced by a stub that fails if called.
"""

import json
from collections import Counter
from pathlib import Path

import pytest

from ad_mcp import cli, cs_model_client, promotion_events, record, store
from ad_mcp.rerun_operation import RerunCompleted, RerunRefusal, RerunRefused, rerun

_REPO = Path(__file__).resolve().parents[1]
_EXAMPLE = _REPO / "examples" / "operations" / "customers.summarize_open_invoices.json"
_ARGS = {"customer_id": "c-001"}
_UPSTREAM = {"tool": "external/read_thing", "schema_sha256": "0" * 64, "effect_class": "read_only"}
_SETTINGS_ENV = (
    "AD_MCP_MONTY_EXECUTOR",
    "AD_MCP_CONTAINER_EXECUTOR",
    "AD_MCP_RETURN_SIZE_LIMIT_BYTES",
    "AD_MCP_DATA_FLOW_CHECK",
)


@pytest.fixture(autouse=True)
def model_calls(monkeypatch):
    calls: list = []

    def refuse(*args, **kwargs):
        calls.append(args)
        raise AssertionError("rerun-operation must not call a model")

    monkeypatch.setattr(cs_model_client, "_run_transport", refuse)
    yield calls
    assert calls == []


def _drift(op: dict) -> None:
    op["dependencies"][0]["schema_sha256"] = "0" * 64


def _upstream(op: dict) -> None:
    op["dependencies"].append(dict(_UPSTREAM))


def _both(op: dict) -> None:
    _drift(op)
    _upstream(op)


def _store(tmp_path: Path, *, tier="promoted_reviewed", promote_event=True, mutate=None):
    op = json.loads(_EXAMPLE.read_text())
    op["trust_tier"] = tier
    if mutate is not None:
        mutate(op)
    root = tmp_path / "store"
    store.put(root, op)
    if promote_event:
        promotion_events.append(
            record.make_event(
                kind="promotion",
                session_id="s-test",
                task_id="t-test",
                caller="local",
                provenance_ref="ref-test",
                operation={k: op[k] for k in ("name", "version", "code_sha256")},
                outcome="ok",
                detail={"to_trust_tier": "promoted_reviewed"},
            )
        )
    return root, op


def _kinds(record_path: Path) -> Counter:
    if not record_path.exists():
        return Counter()
    return Counter(event["kind"] for event in record.read(record_path))


def _rerun(tmp_path: Path, **store_kwargs):
    root, op = _store(tmp_path, **store_kwargs)
    record_path = tmp_path / "record.jsonl"
    return rerun(root, record_path, op["name"], op["version"], dict(_ARGS)), record_path


def test_reviewed_rerun_succeeds_one_reuse_hit(tmp_path):
    outcome, record_path = _rerun(tmp_path)
    assert isinstance(outcome, RerunCompleted)
    assert outcome.result.ok, outcome.result.error_type
    kinds = _kinds(record_path)
    assert kinds["reuse_hit"] == 1
    assert kinds["refusal"] == 0


def test_primitive_refused_not_reviewed(tmp_path):
    outcome, record_path = _rerun(tmp_path, tier="primitive")
    assert outcome == RerunRefused(RerunRefusal.NOT_REVIEWED)
    events = record.read(record_path)
    kinds = Counter(event["kind"] for event in events)
    assert kinds["reuse_hit"] == 0
    assert kinds["refusal"] == 1
    assert kinds["attempt"] == 0
    (refusal,) = [e for e in events if e["kind"] == "refusal"]
    assert refusal["error_type"] == "not_reviewed"


def test_reviewed_without_ledger_event_refused_not_reviewed(tmp_path):
    outcome, record_path = _rerun(tmp_path, promote_event=False)
    assert outcome == RerunRefused(RerunRefusal.NOT_REVIEWED)
    assert _kinds(record_path)["reuse_hit"] == 0


def test_drifted_tool_refused(tmp_path):
    outcome, record_path = _rerun(tmp_path, mutate=_drift)
    assert outcome == RerunRefused(RerunRefusal.TOOL_DRIFTED, "ledger/get_customer")
    assert _kinds(record_path)["reuse_hit"] == 0


def test_upstream_tool_refused(tmp_path):
    outcome, record_path = _rerun(tmp_path, mutate=_upstream)
    assert outcome == RerunRefused(RerunRefusal.UPSTREAM_TOOL, "external/read_thing")
    assert _kinds(record_path)["reuse_hit"] == 0


def test_gate_order_tier_first(tmp_path):
    outcome, _ = _rerun(tmp_path, tier="primitive", mutate=_both)
    assert isinstance(outcome, RerunRefused)
    assert outcome.reason is RerunRefusal.NOT_REVIEWED


def test_gate_order_upstream_before_drift(tmp_path):
    outcome, _ = _rerun(tmp_path, mutate=_both)
    assert isinstance(outcome, RerunRefused)
    assert outcome.reason is RerunRefusal.UPSTREAM_TOOL


def test_no_model_client_called(tmp_path, model_calls):
    cases = [
        {},
        {"tier": "primitive"},
        {"mutate": _drift},
        {"mutate": _upstream},
    ]
    for index, kwargs in enumerate(cases):
        case_dir = tmp_path / f"case-{index}"
        case_dir.mkdir()
        _rerun(case_dir, **kwargs)
    assert model_calls == []


def _cli_env(monkeypatch):
    for name in _SETTINGS_ENV:
        monkeypatch.delenv(name, raising=False)


def _cli_argv(root: Path, record_path: Path, name: str, version: str) -> list[str]:
    return [
        "rerun-operation",
        "--store",
        str(root),
        "--record",
        str(record_path),
        "--name",
        name,
        "--version",
        version,
        "--arg",
        'customer_id="c-001"',
    ]


def test_cli_success(tmp_path, monkeypatch, capsys):
    _cli_env(monkeypatch)
    root, op = _store(tmp_path)
    record_path = tmp_path / "record.jsonl"
    cli.main(_cli_argv(root, record_path, op["name"], op["version"]))
    out = capsys.readouterr().out
    json.loads(out)
    assert _kinds(record_path)["reuse_hit"] == 1


@pytest.mark.parametrize(
    ("store_kwargs", "reason"),
    [
        ({"tier": "primitive"}, "not_reviewed"),
        ({"mutate": _upstream}, "upstream_tool"),
        ({"mutate": _drift}, "tool_drifted"),
    ],
)
def test_cli_refused_exits_1_with_reason(tmp_path, monkeypatch, capsys, store_kwargs, reason):
    _cli_env(monkeypatch)
    root, op = _store(tmp_path, **store_kwargs)
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as exc_info:
        cli.main(_cli_argv(root, record_path, op["name"], op["version"]))
    assert exc_info.value.code == 1
    assert f"refused: {reason}" in capsys.readouterr().err
    assert _kinds(record_path)["reuse_hit"] == 0


def test_cli_not_found_exits_2(tmp_path, monkeypatch, capsys):
    _cli_env(monkeypatch)
    root, op = _store(tmp_path)
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as exc_info:
        cli.main(_cli_argv(root, record_path, "customers.no_such_operation", op["version"]))
    assert exc_info.value.code == 2
    assert "not_found" in capsys.readouterr().err


def test_cli_record_inside_repository_refused(tmp_path, monkeypatch, capsys):
    _cli_env(monkeypatch)
    root, op = _store(tmp_path)
    record_path = _REPO / "rerun-test-record-must-not-exist.jsonl"
    assert not record_path.exists()
    with pytest.raises(SystemExit) as exc_info:
        cli.main(_cli_argv(root, record_path, op["name"], op["version"]))
    assert exc_info.value.code == 2
    assert "output_inside_repository" in capsys.readouterr().err
    assert not record_path.exists()
