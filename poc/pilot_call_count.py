"""Rehearsed model-call count of the approved Stage 0 pilot shape on a scripted model (B28).

The pilot shape is: conditions B, C, C+v and D, 12 tasks,
2 replays and the 60-call cap (harness.DEFAULT_MAX_MODEL_CALLS). Here the 12 tasks are the
three pilot_families.PILOT_FAMILIES round-robin; each replay starts with empty stores (as
--independent-replays does); B gets the uniform request; C and C+v look up with the lexical
retriever; D runs as one session, so its session boundaries are not modelled. The real
condition functions run unchanged. measure swaps run_cli, at the three names the conditions
look it up by, and synthetic_tools._FIXTURE_PATH for its run and restores them afterwards;
no model, network or subprocess is reached, and snippets run in Monty in-process.

A pattern fixes how many replies of each task run fail (a reply with no code block) before
the scripted model replies with working code; None means every reply fails. The count is
measured without the cap; fits_cap reports whether it fits, and not fitting is a finding.
"""

from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parent))

import condition_d
import harness
import lexical_retriever
import pilot_families
import scale_harness
import scale_tasks

from ad_mcp import synthetic_tools


@dataclass(frozen=True)
class CallCountPattern:
    name: str
    failing_replies: int | None


ALL_HIT = CallCountPattern("all_hit", 0)
MISS_ONE_RETRY = CallCountPattern("miss_one_retry", 1)
MISS_RETRIES_EXHAUSTED = CallCountPattern("miss_retries_exhausted", None)
PATTERNS = (ALL_HIT, MISS_ONE_RETRY, MISS_RETRIES_EXHAUSTED)
PILOT_CONDITIONS = ("B", "C", "C+v", "D")
PILOT_TASKS = 12
PILOT_REPLAYS = 2


@dataclass(frozen=True)
class PilotCallCount:
    pattern: str
    failing_replies: int | None
    retry_limit: int
    per_condition: tuple[tuple[str, int], ...]
    model_calls: int
    cap: int
    fits_cap: bool


class ScriptedModel:
    FAILED_REPLY = "No code block in this reply."
    SNIPPETS: ClassVar[dict[str, str]] = {
        "pilot_largest_invoice": (
            "def run(tools, args):\n"
            '    r = tools.call("ledger/list_invoices", {"customer_id": args["customer_id"]})\n'
            "    best = None\n"
            '    for i in r["invoices"]:\n'
            '        key = (-i["amount_cents"], i["invoice_id"])\n'
            '        if best is None or key < (-best["amount_cents"], best["invoice_id"]):\n'
            "            best = i\n"
            '    return {"invoice_id": best["invoice_id"], "amount_cents": best["amount_cents"]}\n'
        ),
        "pilot_status_counts": (
            "def run(tools, args):\n"
            "    counts = {}\n"
            '    for status in ("open", "paid"):\n'
            '        query = {"customer_id": args["customer_id"], "status": status}\n'
            '        counts[status] = len(tools.call("ledger/list_invoices", query)["invoices"])\n'
            '    return {"open_invoice_count": counts["open"], "paid_invoice_count": counts["paid"]}\n'
        ),
        "pilot_customer_emails": (
            "def run(tools, args):\n"
            "    emails = {}\n"
            '    for cid in args["customer_ids"]:\n'
            '        reply = tools.call("ledger/get_customer", {"customer_id": cid})\n'
            '        emails[cid] = reply["customer"]["email"]\n'
            '    return {"emails": emails}\n'
        ),
    }
    OPERATION_NAMES: ClassVar[dict[str, str]] = {
        "pilot_largest_invoice": "invoices.find_largest_invoice",
        "pilot_status_counts": "invoices.count_invoices_by_status",
        "pilot_customer_emails": "customers.list_customer_emails",
    }

    def __init__(self, failing_replies: int | None):
        self.failing_replies = failing_replies
        self.calls: list[tuple[str, str]] = []
        self._unit, self._task, self._in_unit = "", None, 0

    def begin(self, unit: str, task: dict) -> None:
        self._unit, self._task, self._in_unit = unit, task, 0

    def __call__(self, prompt, system_prompt, extra, model, env=None) -> dict:
        self._in_unit += 1
        failed = self.failing_replies is None or self._in_unit <= self.failing_replies
        self.calls.append((self._unit, "failed" if failed else "working"))
        if failed:
            text = self.FAILED_REPLY
        else:
            family = self._task["family"]
            code = self.SNIPPETS[family]
            if system_prompt == condition_d.system_prompt(scale_harness.PROMPT_C):
                fields = {
                    "name": self.OPERATION_NAMES[family],
                    "summary": "Pilot rehearsal operation.",
                    "docstring": self._task["text"],
                    "code": code,
                    "inputs": {"type": "object"},
                    "outputs": {"type": "object"},
                }
                text = "```json\n" + json.dumps(fields) + "\n```"
            else:
                text = "```python\n" + code + "```"
        return {"result": text, "usage": {}, "_wall_ms": 0.0}


def measure(pattern: CallCountPattern, model: ScriptedModel | None = None) -> PilotCallCount:
    model = ScriptedModel(pattern.failing_replies) if model is None else model
    families = pilot_families.PILOT_FAMILIES
    tasks = [
        scale_tasks._task(family, rnd % 3)
        for rnd in range(PILOT_TASKS // len(families))
        for family in families
    ]
    counts = dict.fromkeys(PILOT_CONDITIONS, 0)
    saved = (
        harness.run_cli,
        scale_harness.run_cli,
        condition_d.run_cli,
        synthetic_tools._FIXTURE_PATH,
    )
    harness.run_cli = scale_harness.run_cli = condition_d.run_cli = model
    synthetic_tools._FIXTURE_PATH = pilot_families.FIXTURE_PATH
    try:
        with tempfile.TemporaryDirectory(prefix="pilot_call_count_") as tmp:
            out = Path(tmp)
            record_path = out / "execution_record.jsonl"
            for rep in range(PILOT_REPLAYS):
                cache, cv_cache = {}, {}
                library = condition_d.Library(out / f"operations_r{rep}", f"pilot-count-r{rep}")
                for position, task in enumerate(tasks):
                    request = scale_harness._family_prompt(task)
                    for cond in PILOT_CONDITIONS:
                        run_id = f"{cond}-p{position}-r{rep}"
                        before = len(model.calls)
                        model.begin(run_id, task)
                        if cond == "B":
                            harness.condition_b(
                                task, "scripted", record_path, run_id, request=request,
                                system_prompt=scale_harness.PROMPT_B_UNIFORM,
                                params=task["params"],
                            )
                        elif cond == "D":
                            condition_d.condition_d(
                                task, "scripted", record_path, run_id, library,
                                scale_harness.PROMPT_C, request,
                            )
                        else:
                            scale_harness.condition_c(
                                task, "scripted", record_path, run_id,
                                cache if cond == "C" else cv_cache,
                                verify=cond == "C+v", retriever=lexical_retriever.select,
                            )
                        counts[cond] += len(model.calls) - before
    finally:
        (
            harness.run_cli,
            scale_harness.run_cli,
            condition_d.run_cli,
            synthetic_tools._FIXTURE_PATH,
        ) = saved
    total = sum(counts.values())
    return PilotCallCount(
        pattern=pattern.name,
        failing_replies=pattern.failing_replies,
        retry_limit=harness.MAX_ATTEMPTS_B,
        per_condition=tuple(counts.items()),
        model_calls=total,
        cap=harness.DEFAULT_MAX_MODEL_CALLS,
        fits_cap=total <= harness.DEFAULT_MAX_MODEL_CALLS,
    )
