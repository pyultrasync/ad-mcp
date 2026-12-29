"""Condition D (a session-private library of contract operations) in poc/condition_d.py.

Hermetic: the model is one stand-in for run_cli, and the operations run through the product
runner under the real pydantic_monty package locally. scale_harness is imported inside the
fixture only, never at collection time, because importing it sets POC_FIXTURE and repoints
synthetic_tools.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ad_mcp import executor, record, store, synthetic_tools

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pydantic_monty") is None,
    reason="live Monty check: the pydantic_monty package is not installed",
)

ROOT = Path(__file__).resolve().parents[1]
POC_DIR = ROOT / "poc"
OPEN_CODE = (
    "def run(tools, args):\n"
    '    r = tools.call("ledger/list_invoices", '
    '{"customer_id": args["customer_id"], "status": "open"})\n'
    '    return {"open_count": len(r.get("invoices", []))}\n'
)
REFUSED_CODE = (
    "def run(tools, args):\n"
    "    try:\n"
    '        tools.call("ledger/not_in_catalog", {})\n'
    "    except Exception:\n"
    "        pass\n"
    '    return {"refused": True}\n'
)


@pytest.fixture
def poc(monkeypatch):
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", synthetic_tools._FIXTURE_PATH)
    monkeypatch.setenv("POC_FIXTURE", "")
    monkeypatch.setattr(sys, "path", [str(POC_DIR), *sys.path])
    for name in ("scale_harness", "scale_tasks", "harness", "condition_d", "lexical_retriever"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module("scale_harness")
    monkeypatch.setattr(synthetic_tools, "_FIXTURE_PATH", module.scale_tasks.FIXTURE_PATH)
    return module


def _task(module, task_id):
    return next(t for t in module.scale_tasks.stream() if t["id"] == task_id)


def _fields(module, code=OPEN_CODE, name="invoices.sum_open_total") -> dict:
    return {
        "name": name,
        "summary": "Total of a customer's open invoices.",
        "docstring": _task(module, "f1_open_total_i0")["text"],
        "code": code,
        "inputs": {"type": "object"},
        "outputs": {"type": "object"},
    }


def _stand_in(monkeypatch, module, fields) -> list:
    calls = []

    def fake(prompt, system_prompt, extra, model, env=None):
        calls.append(prompt)
        reply = "```json\n" + json.dumps(fields) + "\n```"
        return {"result": reply, "usage": {}, "_wall_ms": 0.0}

    monkeypatch.setattr(module.condition_d, "run_cli", fake)
    return calls


def _run_d(module, task_id, record_path, library) -> dict:
    task = _task(module, task_id)
    return module.condition_d.condition_d(
        task,
        "stand-in",
        record_path,
        task_id,
        library,
        module.PROMPT_C,
        module._family_prompt(task),
    )


def _run_pair(poc, monkeypatch, tmp_path, fields=None):
    calls = _stand_in(monkeypatch, poc, fields or _fields(poc))
    library = poc.condition_d.Library(tmp_path / "ops" / "s1", "s1")
    record_path = tmp_path / "record.jsonl"
    first = _run_d(poc, "f1_open_total_i0", record_path, library)
    second = _run_d(poc, "f1_open_total_i1", record_path, library)
    return calls, library, record_path, first, second


def test_import_smoke():
    """Fails if poc/condition_d.py cannot be imported on its own in a fresh interpreter."""
    result = subprocess.run(
        [sys.executable, "-c", "import importlib; importlib.import_module('poc.condition_d')"],
        cwd=ROOT,
        env={
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(ROOT / "src"),
            "POC_FIXTURE": "",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_miss_generates_then_reuse(poc, monkeypatch, tmp_path):
    """Fails if a miss does not generate and store one operation, or a later task re-asks."""
    calls, library, _, first, second = _run_pair(poc, monkeypatch, tmp_path)
    assert (first["generated"], first["reused"]) == (1, False)
    assert (second["generated"], second["reused"]) == (0, True)
    assert isinstance(first["answer"], dict) and isinstance(second["answer"], dict)
    assert len(calls) == 1
    files = list(library.root.glob("*.json"))
    assert len(files) == 1
    stored = json.loads(files[0].read_text())
    assert stored["trust_tier"] == "generated_unreviewed"
    assert stored["visibility"] == "session:s1"
    with pytest.raises(store.OperationNotFound):
        store.get(library.root, stored["name"], stored["version"], "another-session")


def test_typed_events(poc, monkeypatch, tmp_path):
    """Fails if generation, reuse or the Monty attempts stop being typed record events."""
    _, _, record_path, _, _ = _run_pair(poc, monkeypatch, tmp_path)
    events = record.read(record_path)
    generations = [e for e in events if e["kind"] == "generation"]
    reuses = [e for e in events if e["kind"] == "reuse_hit"]
    assert len(generations) == 1 and len(reuses) == 1
    assert generations[0]["outcome"] == "ok"
    assert generations[0]["operation"] == reuses[0]["operation"]
    assert generations[0]["operation"] is not None
    attempts = [e for e in events if e["kind"] == "attempt"]
    assert len(attempts) == 2
    for event in attempts:
        assert event["executor"] == "monty_executor"
        assert event["code_origin"] == "model_written"
    for run_id in ("f1_open_total_i0", "f1_open_total_i1"):
        assert poc.harness.events_for(record_path, run_id)["tool_calls"] == 1


def test_refusal_counted_from_record(poc, monkeypatch, tmp_path):
    """Fails if a tool call outside the catalog is not counted as a typed refusal event."""
    _stand_in(monkeypatch, poc, _fields(poc, code=REFUSED_CODE))
    library = poc.condition_d.Library(tmp_path / "ops" / "s1", "s1")
    record_path = tmp_path / "record.jsonl"
    _run_d(poc, "f1_open_total_i0", record_path, library)
    assert poc.harness.events_for(record_path, "f1_open_total_i0")["refusals"] >= 1
    assert any(
        e["kind"] == "refusal" and e["task_id"] == "f1_open_total_i0"
        for e in record.read(record_path)
    )


def test_runner_monty_and_no_behaviour_check(poc, monkeypatch, tmp_path):
    """Fails if D runs a behaviour check, the process executor, or bypasses runner and Monty."""
    forbidden = []

    def refuse(*args, **kwargs):
        forbidden.append(args)
        raise AssertionError("must not be called")

    monkeypatch.setattr(poc.condition_d.contract, "validate_behaviour", refuse)
    monkeypatch.setattr(executor, "run", refuse)
    run_calls = []
    real_run_task = poc.condition_d.runner.run_task

    def spy(*args, **kwargs):
        run_calls.append(kwargs)
        return real_run_task(*args, **kwargs)

    monkeypatch.setattr(poc.condition_d.runner, "run_task", spy)
    _run_pair(poc, monkeypatch, tmp_path)
    assert forbidden == []
    assert len(run_calls) == 2
    for kwargs in run_calls:
        assert kwargs["use_monty_executor"] is True
        assert kwargs["monty_runs_generated_unreviewed"] is True
        assert kwargs.get("use_container_executor", False) is False


def test_contract_error_is_failed_generation(poc, monkeypatch, tmp_path):
    """Fails if an operation failing the static contract is stored or not typed as an error."""
    _stand_in(monkeypatch, poc, _fields(poc, name="BAD NAME"))
    library = poc.condition_d.Library(tmp_path / "ops" / "s1", "s1")
    record_path = tmp_path / "record.jsonl"
    result = _run_d(poc, "f1_open_total_i0", record_path, library)
    assert not list(library.root.glob("*.json"))
    assert result["generated"] == poc.harness.MAX_ATTEMPTS_B
    assert result["answer"] is None
    generations = [e for e in record.read(record_path) if e["kind"] == "generation"]
    assert len(generations) == poc.harness.MAX_ATTEMPTS_B
    for event in generations:
        assert event["outcome"] == "error"
        # The JSON Schema check (step 1) runs before the naming rule (step 2) and carries
        # the same name pattern, so a bad name is refused as SCHEMA_INVALID.
        assert event["error_type"] == "contract_SCHEMA_INVALID"
        assert event["operation"] is None


def test_d_selectable_through_main(poc, monkeypatch, tmp_path):
    """Fails if D cannot be chosen from the command line or its rows lose generated/reused."""
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(tmp_path), "--conditions", "D"]
    monkeypatch.setattr(sys, "argv", [*argv, "--tasks", "f1_open_total_i0,f1_open_total_i1"])
    _stand_in(monkeypatch, poc, _fields(poc))
    poc.main()
    rows = [json.loads(r) for r in (tmp_path / "rows.jsonl").read_text().splitlines()]
    assert len(rows) == 2
    assert [r["condition"] for r in rows] == ["D", "D"]
    assert [r["generated"] for r in rows] == [1, 0]
    assert [r["reused"] for r in rows] == [False, True]


def test_d_inert_unless_selected(poc, monkeypatch, tmp_path):
    """Fails if D runs, or its operations directory appears, when D was not selected."""
    monkeypatch.setenv("POC_MODEL", "stand-in")
    argv = ["scale_harness", "--out", str(tmp_path), "--conditions", "C"]
    monkeypatch.setattr(sys, "argv", [*argv, "--tasks", "f1_open_total_i0"])
    spy_calls = []
    monkeypatch.setattr(poc.condition_d, "condition_d", lambda *a, **k: spy_calls.append(a))

    def fake(prompt, system_prompt, extra, model, env=None):
        code = 'def run(tools, args):\n    return {"open_amount_cents": -1}\n'
        return {"result": "```python\n" + code + "```", "usage": {}, "_wall_ms": 0.0}

    monkeypatch.setattr(poc, "run_cli", fake)
    poc.main()
    assert spy_calls == []
    assert not (tmp_path / "operations").exists()
    assert poc.DEFAULT_CONDITIONS == "A,B,C"
    assert "D" not in poc.DEFAULT_CONDITIONS.split(",")


PASS_CODE = (
    "def run(tools, args):\n"
    '    r = tools.call("ledger/list_invoices", '
    '{"customer_id": args["customer_id"], "status": "open"})\n'
    '    return {"open_amount_cents": sum(i["amount_cents"] for i in r.get("invoices", []))}\n'
)


def _run_sessions(poc, monkeypatch, tmp_path, code, task_ids, length):
    _stand_in(monkeypatch, poc, _fields(poc, code=code))
    record_path = tmp_path / "record.jsonl"
    sessions = poc.condition_d.Sessions(tmp_path / "ops", "run", length, record_path)
    results, losts = [], []
    for task_id in task_ids:
        task = _task(poc, task_id)
        library, lost = sessions.start(task)
        res = _run_d(poc, task_id, record_path, library)
        sessions.finish(task, task_id, res)
        results.append(res)
        losts.append(lost)
    return sessions, record_path, results, losts


def test_d_session_boundary_promotes_passing_operation(poc, monkeypatch, tmp_path):
    """Fails if a boundary does not promote a passing operation through one typed event."""
    sessions, record_path, results, losts = _run_sessions(
        poc, monkeypatch, tmp_path, PASS_CODE, ["f1_open_total_i0", "f1_open_total_i1"], 1
    )
    events = record.read(record_path)
    generations = [e for e in events if e["kind"] == "generation"]
    promotions = [e for e in events if e["kind"] == "promotion"]
    assert len(generations) == 1 and len(promotions) == 1
    event = promotions[0]
    assert event["operation"] == generations[0]["operation"]
    assert event["session_id"] == "run-s0"
    assert event["detail"]["from_visibility"] == "session:run-s0"
    assert event["detail"]["to_visibility"] == "promoted"
    assert event["detail"]["owner"] == "poc"
    ref = event["operation"]
    stored = store.get(tmp_path / "ops", ref["name"], ref["version"], "run-s1")
    assert stored["trust_tier"] == "promoted_reviewed"
    assert stored["visibility"] == "promoted"
    assert (results[1]["generated"], results[1]["reused"]) == (0, True)
    assert losts == [0, 0]
    assert sessions.session_ids == ["run-s0", "run-s1"]


def test_d_session_failed_acceptance_not_promoted(poc, monkeypatch, tmp_path):
    """Fails if an operation failing its acceptance check is promoted or seen by a later session."""
    _, record_path, results, losts = _run_sessions(
        poc, monkeypatch, tmp_path, OPEN_CODE, ["f1_open_total_i0", "f1_open_total_i1"], 1
    )
    root = tmp_path / "ops"
    assert not [e for e in record.read(record_path) if e["kind"] == "promotion"]
    name = _fields(poc)["name"]
    first = store.get(root, name, "0.1.0", "run-s0")
    assert first["trust_tier"] == "generated_unreviewed"
    assert first["visibility"] == "session:run-s0"
    with pytest.raises(store.OperationNotFound):
        store.get(root, name, "0.1.0", "run-s1")
    assert (results[1]["generated"], results[1]["reused"]) == (1, False)
    second = [r for r in results[1]["raw"] if "_operation" in r][-1]["_operation"]
    assert second["version"] == "0.1.1"
    assert losts == [0, 1]


def test_d_session_one_event_per_promotion(poc, monkeypatch, tmp_path):
    """Fails if an already-promoted operation is promoted again at a later session boundary."""
    _, record_path, _, _ = _run_sessions(
        poc,
        monkeypatch,
        tmp_path,
        PASS_CODE,
        ["f1_open_total_i0", "f1_open_total_i1", "f1_open_total_i2"],
        1,
    )
    assert len([e for e in record.read(record_path) if e["kind"] == "promotion"]) == 1


def test_d_session_length_unset_matches_baseline(poc, monkeypatch, tmp_path):
    """Fails if D without --session-length touches Sessions, promotes, or changes rows or record."""
    monkeypatch.setenv("POC_MODEL", "stand-in")
    task_ids = ["f1_open_total_i0", "f1_open_total_i1"]
    argv = ["scale_harness", "--out", str(tmp_path), "--conditions", "D"]
    monkeypatch.setattr(sys, "argv", [*argv, "--tasks", ",".join(task_ids)])
    _stand_in(monkeypatch, poc, _fields(poc))

    def forbidden(*args, **kwargs):
        raise AssertionError("must not be called when --session-length is unset")

    monkeypatch.setattr(poc.condition_d, "Sessions", forbidden)
    monkeypatch.setattr(poc.condition_d, "_promote", forbidden)
    poc.main()
    rows = [json.loads(r) for r in (tmp_path / "rows.jsonl").read_text().splitlines()]
    assert all("reuse_lost" not in r and "session" not in r for r in rows)
    assert [r["generated"] for r in rows] == [1, 0]
    assert [r["reused"] for r in rows] == [False, True]
    main_events = record.read(tmp_path / "execution_record.jsonl")
    assert not [e for e in main_events if e["kind"] == "promotion"]

    library = poc.condition_d.Library(tmp_path / "b" / "ops", "b")
    baseline_path = tmp_path / "b" / "record.jsonl"
    for task_id in task_ids:
        task = _task(poc, task_id)
        poc.condition_d.condition_d(
            task,
            "stand-in",
            baseline_path,
            f"D-{task_id}-r0",
            library,
            poc.PROMPT_C,
            poc._family_prompt(task),
        )

    def project(events):
        return [
            (e["kind"], e["task_id"], e["operation"], e["outcome"], e["error_type"]) for e in events
        ]

    assert project(main_events) == project(record.read(baseline_path))


def test_d_session_length_through_main(poc, monkeypatch, tmp_path):
    """Fails if --session-length does not reach D's rows and record, or accepts a length of 0."""
    monkeypatch.setenv("POC_MODEL", "stand-in")
    _stand_in(monkeypatch, poc, _fields(poc, code=PASS_CODE))
    out = tmp_path / "l1"
    argv = ["scale_harness", "--out", str(out), "--conditions", "D", "--session-length", "1"]
    monkeypatch.setattr(sys, "argv", [*argv, "--tasks", "f1_open_total_i0,f1_open_total_i1"])
    poc.main()
    rows = [json.loads(r) for r in (out / "rows.jsonl").read_text().splitlines()]
    sessions = [r["session"] for r in rows]
    assert len(sessions) == 2 and all(isinstance(s, str) for s in sessions)
    assert sessions[0].endswith("-s0") and sessions[1].endswith("-s1")
    assert sessions[0].removesuffix("-s0") == sessions[1].removesuffix("-s1")
    assert [r["reuse_lost"] for r in rows] == [0, 0]
    events = record.read(out / "execution_record.jsonl")
    assert len([e for e in events if e["kind"] == "promotion"]) == 1

    argv = ["scale_harness", "--out", str(tmp_path / "l0"), "--conditions", "D"]
    monkeypatch.setattr(sys, "argv", [*argv, "--session-length", "0"])
    with pytest.raises(SystemExit):
        poc.main()
