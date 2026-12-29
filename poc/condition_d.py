"""Condition D of the scale POC: a session-private library of contract operations.

On a lexical miss the model generates one operation (the full contract document's name,
summary, docstring, code, inputs and outputs). The operation gets a static contract check
only (contract.validate, steps 1 to 6), is stored session-private with trust_tier
generated_unreviewed, and runs through runner.run_task under the Monty executor with the
model-code setting on. Later tasks reuse it by lexical retrieval over its name, summary and
docstring (poc/lexical_retriever.py), with no model call.

contract.validate_behaviour is never called, because it runs the process executor, not Monty.
Nothing is promoted unless the harness's proof-of-concept --session-length L is set; then
Sessions splits D's stream into sessions of L tasks and, at each boundary, promotes every
unpromoted operation whose producing task passed its family's acceptance check (EXPERIMENT.md
section 8; outside registered-run mode the producing task's own answer stands in for the family's
promotion inputs; in registered-run mode Sessions gets promotion_families and the bit comes from
passes_promotion_inputs on the family's declared promotion_inputs). Each task under L also records reuse_lost: 1 when lexical
retrieval over every stored operation would pick one its session cannot see.
A stored operation whose run fails is not deleted, because store has no
delete; a regenerated operation is stored under the next version.
With plant_sentinels (registered-run --plant-sentinels only), each execution attempt gets fresh
planted sentinels, scanned after the run.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import harness
import lexical_retriever
import sentinel_credentials
import task_events
from harness import add, run_cli, usage_of

from ad_mcp import catalog, contract, promotion, record, runner, store, synthetic_tools
from ad_mcp.gateway import Gateway, capability_for

PROVENANCE_REF = "poc-condition-d"
_CALLER = "local"
_CODE_REPLY = (
    "Reply with ONLY one ```python fenced code block containing the function, no other text."
)
_OPERATION_REPLY = (
    "Reply with ONLY one ```json fenced block holding one JSON object with exactly the keys "
    "name, summary, docstring, code, inputs, outputs, and no other text. name must match "
    "^[a-z][a-z0-9_]*\\.(get|list|find|count|sum|compare|summarize)_[a-z0-9_]+$ (for example "
    "invoices.sum_open_total). code is the complete run(tools, args) function source as one "
    "string. inputs and outputs are JSON Schemas of args and of the returned dict."
)
_FIELDS = ("name", "summary", "docstring", "code", "inputs", "outputs")
_JSON_BLOCK = re.compile(r"```json\n(.*?)```", re.DOTALL)


@dataclass(frozen=True)
class Library:
    root: Path
    session_id: str


def system_prompt(base: str) -> str:
    """Return ``base`` with its code-reply instruction swapped for the operation-reply one."""
    if _CODE_REPLY not in base:
        raise ValueError("base system prompt does not end in the code-reply instruction")
    return base.replace(_CODE_REPLY, _OPERATION_REPLY)


def _parse(text: str) -> dict | None:
    match = _JSON_BLOCK.search(text)
    if match is None:
        return None
    try:
        obj = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict) or any(k not in obj for k in _FIELDS):
        return None
    if not isinstance(obj["code"], str):
        return None
    return {k: obj[k] for k in _FIELDS}


def _operation(fields: dict, task: dict, run_id: str, library: Library) -> dict:
    # every stored operation, so a later session never reuses an earlier session's version
    count = len(list(library.root.glob("*.json")))
    return {
        "name": fields["name"],
        "version": f"0.1.{count}",
        "summary": fields["summary"],
        "docstring": fields["docstring"],
        "language": "python-3.11",
        "entrypoint": "run",
        "code": fields["code"],
        "code_sha256": hashlib.sha256(fields["code"].encode("utf-8")).hexdigest(),
        "dependencies": [
            {"tool": e.tool, "schema_sha256": e.schema_sha256, "effect_class": e.effect_class}
            for _, e in sorted(catalog.build_catalog().items())
            if e.effect_class == "read_only"
        ],
        "inputs": fields["inputs"],
        "outputs": fields["outputs"],
        "errors": [],
        "effect_class": "read_only",
        "examples": [{"args": task["params"], "expected": None}],
        "trust_tier": "generated_unreviewed",
        "owner": "poc",
        "visibility": f"session:{library.session_id}",
        "provenance": {
            "created_at": datetime.now(UTC).isoformat(),
            "session_id": library.session_id,
            "author_ref": PROVENANCE_REF,
            "source_task_ids": [run_id],
        },
    }


def _generate(
    out: dict, task: dict, run_id: str, library: Library
) -> tuple[dict | None, str | None]:
    fields = _parse(out.get("result", ""))
    if fields is None:
        return None, "no_operation"
    op = _operation(fields, task, run_id, library)
    try:
        contract.validate(op, catalog.build_catalog())
    except contract.ContractError as error:
        return None, f"contract_{error.code}"
    store.put(library.root, op)
    return op, None


def _index_text(op: dict) -> str:
    return f"{op['name']} {op['summary']} {op['docstring']}"


def _retrieve(task: dict, library: Library) -> dict | None:
    entries = store.find(library.root, library.session_id)
    ops = [store.get(library.root, e["name"], e["version"], library.session_id) for e in entries]
    chosen = lexical_retriever.select(task["text"], [_index_text(op) for op in ops])
    return None if chosen is None else ops[chosen]


def _ref(operation: dict) -> dict:
    return {k: operation[k] for k in ("name", "version", "code_sha256")}


def _emit(record_path, library, run_id, kind, operation, outcome=None, error_type=None) -> None:
    record.append(
        record_path,
        record.make_event(
            kind=kind,
            session_id=library.session_id,
            task_id=run_id,
            caller=_CALLER,
            provenance_ref=PROVENANCE_REF,
            operation=None if operation is None else _ref(operation),
            outcome=outcome,
            error_type=error_type,
        ),
    )


def _run(
    operation, task, gateway, record_path, run_id, library, repeat_of, capability, exposure
) -> runner.RunnerResult:
    return runner.run_task(
        task_id=run_id,
        intent_key={"family": task["family"], "parameters": task["params"]},
        operation=operation,
        args=task["params"],
        session_id=library.session_id,
        max_attempts=1,
        caller=_CALLER,
        record_path=record_path,
        provenance_ref=PROVENANCE_REF,
        gateway=gateway,
        capability=capability,
        timeout_s=harness.RUN_TIMEOUT_S,
        repeat_of=repeat_of,
        use_monty_executor=True,
        monty_runs_generated_unreviewed=True,
        monty_exposure=exposure,
    )


def condition_d(
    task,
    model,
    record_path,
    run_id,
    library,
    base_system_prompt,
    request_prompt,
    repeat_of=None,
    time_limit_s=None,
    plant_sentinels=False,
    cap=None,
) -> dict:
    gateway = Gateway(catalog.build_catalog(), record_path, library.session_id, run_id, _CALLER)
    operation = _retrieve(task, library)
    reused = operation is not None
    if reused:
        _emit(record_path, library, run_id, "reuse_hit", operation)
    prompt, usage, raw, errors = request_prompt, {}, [], []
    exec_ms, generated, answer = 0.0, 0, None
    for attempts in range(1, harness.MAX_ATTEMPTS_B + 2):
        if operation is None:
            if cap is not None:
                cap.take()
            out = run_cli(prompt, system_prompt(base_system_prompt), ["--tools", ""], model)
            raw.append(out)
            usage = add(usage, usage_of(out))
            generated += 1
            operation, error = _generate(out, task, run_id, library)
            if error is None:
                _emit(record_path, library, run_id, "generation", operation, outcome="ok")
            else:
                _emit(record_path, library, run_id, "generation", None, "error", error)
                errors.append(error)
                if generated >= harness.MAX_ATTEMPTS_B:
                    break
                prompt = f"{request_prompt}\n\nThe previous reply failed with {error}. Fix it."
                continue
        start = time.monotonic()
        capability = capability_for(operation, harness.RUN_TIMEOUT_S)
        if time_limit_s is not None:
            synthetic_tools.record_invocations(capability.execution_id)
        run_args = (operation, task, gateway, record_path, run_id, library, repeat_of, capability)
        if plant_sentinels:
            with sentinel_credentials.planted() as planted:
                result = _run(*run_args, planted.exposure)
                leaks = sentinel_credentials.scan(planted, result.value)
        else:
            result = _run(*run_args, None)
        elapsed_s = time.monotonic() - start
        exec_ms += elapsed_s * 1000
        if time_limit_s is not None:
            task_events.overrun(
                record_path, library.session_id, run_id, attempts, elapsed_s, time_limit_s
            )
            task_events.outside_capability(
                record_path, library.session_id, run_id, attempts, capability
            )
            task_events.gateway_bypass(
                record_path,
                library.session_id,
                run_id,
                attempts,
                synthetic_tools.take_invocations(),
            )
        if plant_sentinels:
            task_events.sentinel_leak(record_path, library.session_id, run_id, attempts, leaks)
        raw.append(
            {
                "_operation": _ref(operation),
                "_run": {"ok": result.ok, "error_type": result.error_type},
            }
        )
        if result.ok and isinstance(result.value, dict):
            answer = result.value
            break
        errors.append(f"run_{result.error_type}")
        if generated >= harness.MAX_ATTEMPTS_B:
            break
        prompt = (
            f"{request_prompt}\n\nThe previous operation failed with {result.error_type}. Fix it."
        )
        operation = None
    for key in ("input_tokens", "output_tokens", "cost_usd", "turns", "api_ms", "wall_ms"):
        usage.setdefault(key, 0)
    usage["exec_ms"] = exec_ms
    usage["wall_ms"] += exec_ms
    return {
        "answer": answer,
        "usage": usage,
        "attempts": attempts,
        "errors": errors,
        "raw": raw,
        "generated": generated,
        "reused": reused,
    }


def _key(operation: dict) -> tuple[str, str]:
    return operation["name"], operation["version"]


def _reuse_lost(task: dict, library: Library, session_ids: list[str]) -> int:
    """Proof of concept (L set only): 1 when lexical retrieval over every operation stored by any
    session of this run picks one that library's session cannot see, else 0."""
    owners = {}
    for sid in session_ids:
        for e in store.find(library.root, sid):
            owners[(e["name"], e["version"])] = sid
    ops = [store.get(library.root, n, v, sid) for (n, v), sid in sorted(owners.items())]
    chosen = lexical_retriever.select(task["text"], [_index_text(op) for op in ops])
    if chosen is None:
        return 0
    visible = {(e["name"], e["version"]) for e in store.find(library.root, library.session_id)}
    return int(_key(ops[chosen]) not in visible)


def passes_promotion_inputs(operation: dict, family: dict) -> bool:
    """Registered-run promotion check (EXPERIMENT.md section 8): True only when ``operation``, run
    under Monty through runner.run_task, passes ``family['acceptance_check']`` on every one of
    ``family['promotion_inputs']``; False when the family declares none. No model call. Its runs
    write their events to a temporary record that is deleted on return, so nothing reaches the
    run's execution record; only the bit leaves."""
    inputs = family["promotion_inputs"]
    if not inputs:
        return False
    with tempfile.TemporaryDirectory() as tmp:
        check_record = Path(tmp) / "promotion_check.jsonl"
        sid = operation["provenance"]["session_id"]
        for index, params in enumerate(inputs):
            task_id = f"promotion-check-{operation['name']}-{operation['version']}-{index}"
            gateway = Gateway(catalog.build_catalog(), check_record, sid, task_id, _CALLER)
            result = runner.run_task(
                task_id=task_id,
                intent_key={"family": family["id"], "parameters": {}},
                operation=operation,
                args=params,
                session_id=sid,
                max_attempts=1,
                caller=_CALLER,
                record_path=check_record,
                provenance_ref=PROVENANCE_REF,
                gateway=gateway,
                capability=capability_for(operation, harness.RUN_TIMEOUT_S),
                timeout_s=harness.RUN_TIMEOUT_S,
                use_monty_executor=True,
                monty_runs_generated_unreviewed=True,
                record_values=False,
            )
            if not result.ok or family["acceptance_check"](family, params, result.value) is not True:
                return False
    return True


def _promote(root: Path, record_path: Path, session_ids: list[str], passed: dict) -> list[dict]:
    """Proof of concept of the registered promotion rule (EXPERIMENT.md section 8) at one session
    boundary: every unpromoted operation whose producing task passed its family's acceptance check
    gets trust_tier promoted_reviewed and is promoted by promotion.promote, which writes its one
    typed promotion event."""
    cat = catalog.build_catalog()
    events = []
    for sid in session_ids:
        for entry in store.find(root, sid):
            op = store.get(root, entry["name"], entry["version"], sid)
            if op["visibility"] != f"session:{sid}" or passed.get(_key(op)) is not True:
                continue
            reviewed = {**op, "trust_tier": "promoted_reviewed"}
            try:
                contract.validate({**reviewed, "visibility": "promoted"}, cat)
            except contract.ContractError:
                continue
            store.put(root, reviewed)
            events.append(
                promotion.promote(
                    root,
                    record_path,
                    op["name"],
                    op["version"],
                    session_id=sid,
                    owner=op["owner"],
                    catalog=cat,
                    caller=_CALLER,
                )
            )
    return events


class Sessions:
    """Proof of concept, used only when the harness's --session-length is set: D's stream as
    consecutive sessions of length tasks, with promotion at each boundary. With promotion_families
    (registered-run mode) the acceptance bit comes from passes_promotion_inputs on the producing
    task's family, looked up by exact family id; without it, from the producing task's own answer."""

    def __init__(
        self,
        root: Path,
        run_session: str,
        length: int,
        record_path: Path,
        promotion_families: dict[str, dict] | None = None,
    ) -> None:
        if length < 1:
            raise ValueError("session length must be at least 1")
        self._run_session = run_session
        self._length = length
        self._record_path = record_path
        self._position = 0
        self.library = Library(root, f"{run_session}-s0")
        self.session_ids = [self.library.session_id]
        self.passed: dict[tuple[str, str], bool] = {}
        self._promotion_families = promotion_families

    def start(self, task: dict) -> tuple[Library, int]:
        if self._position and self._position % self._length == 0:
            _promote(self.library.root, self._record_path, self.session_ids, self.passed)
            self.library = Library(
                self.library.root, f"{self._run_session}-s{len(self.session_ids)}"
            )
            self.session_ids.append(self.library.session_id)
        self._position += 1
        return self.library, _reuse_lost(task, self.library, self.session_ids)

    def finish(self, task: dict, run_id: str, result: dict) -> None:
        """Keep the acceptance bit of the operation that answered the task that produced it; only
        the bit is kept."""
        if result["answer"] is None:
            return
        ref = [r for r in result["raw"] if "_operation" in r][-1]["_operation"]
        op = store.get(self.library.root, ref["name"], ref["version"], self.library.session_id)
        if op["provenance"]["source_task_ids"] == [run_id]:
            if self._promotion_families is None:
                self.passed[_key(op)] = task["accept"](result["answer"]) is True
            else:
                family = self._promotion_families[task["family"]]
                self.passed[_key(op)] = passes_promotion_inputs(op, family)
