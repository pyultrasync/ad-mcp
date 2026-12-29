"""POC harness: condition A (direct MCP tool calls) vs condition B (generated code run in Monty).

Both conditions use the same headless model CLI, the same model, the same minimal system prompt
base, the same tasks and the same synthetic tools reached through ad-mcp's Gateway. Token, cost,
turn and API-duration numbers are the CLI's own reported usage; tool-call counts come from the
Gateway's typed tool_call events in the execution record; correctness is the harness's exact
comparison against reference functions over the fixture.

Usage: POC_MODEL=<alias> python poc/harness.py --out DIR [--reps N]

The model alias is read from POC_MODEL and never written to a committed file (CONTRIBUTING.md rule 6);
record which alias a run used in the gitignored .provenance/ folder.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import fixture_override
import task_events
from tasks import TASKS

from ad_mcp import catalog, executor, monty_executor, record, synthetic_tools
from ad_mcp.gateway import Capability, Gateway

fixture_override.apply()

# POC evaluation default and only choice: model-written code runs in the Monty sandbox, never in
# the unconfined process executor.
EXECUTOR = "monty"
MAX_ATTEMPTS_B = 2
# The scale harness's per-invocation model-call cap, always on.
DEFAULT_MAX_MODEL_CALLS = 60


class ModelCallCapReached(Exception):
    def __init__(self, cap: int, calls: int, unit: str):
        self.cap = cap
        self.calls = calls
        self.unit = unit
        super().__init__(f"model-call cap {cap} reached after {calls} calls")


class ModelCallCap:
    """Counts model calls across one invocation. take() is called before every model call, so
    call cap+1 is refused and never spent."""

    def __init__(self, cap: int):
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
            raise ValueError("cap must be an integer of at least 1")
        self.cap = cap
        self.calls = 0
        self.unit = ""

    def take(self) -> None:
        if self.calls >= self.cap:
            raise ModelCallCapReached(self.cap, self.calls, self.unit)
        self.calls += 1

RUN_TIMEOUT_S = 10.0
CLI_BUDGET_USD = "0.50"

DOMAIN = (
    "You answer questions about a synthetic invoicing ledger. The ledger server has two "
    "read-only tools:\n"
    + "\n".join(
        f"- {t['name']}: {t['description']} inputSchema={json.dumps(t['inputSchema'])} "
        f"outputSchema={json.dumps(t['outputSchema'])}"
        for t in synthetic_tools.TOOLS.values()
    )
    + "\nAmounts are integers in cents. Never guess data; get it from the tools.\n"
)

PROMPT_A = DOMAIN + (
    "Call the ledger tools directly, as many times as you need. When done, reply with ONLY the "
    "final answer as one JSON object on a single line, no other text."
)

PROMPT_B = DOMAIN + (
    "You cannot call tools directly. Instead write one Python function\n"
    "    def run(tools, args):\n"
    "that computes the answer and returns it as a dict. Inside it, call a tool as\n"
    '    tools.call("ledger/<tool_name>", {...})\n'
    "which returns the tool's output dict; a tool call that fails raises an exception. "
    "args is an empty dict. The code runs in a restricted Python-subset interpreter: no imports, "
    "no class definitions, no file or network access; plain functions, loops, comprehensions, "
    "dicts, lists, sorted, sum, max, min, len and try/except are fine. Reply with ONLY one "
    "```python fenced code block containing the function, no other text."
)


def run_cli(prompt: str, system_prompt: str, extra: list[str], model: str, env=None) -> dict:
    with tempfile.TemporaryDirectory(prefix="poc_cli_") as cwd:
        cmd = [
            "claude",
            "-p",
            prompt,
            "--output-format",
            "json",
            "--model",
            model,
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--system-prompt",
            system_prompt,
            "--max-budget-usd",
            CLI_BUDGET_USD,
            *extra,
        ]
        start = time.monotonic()
        proc = subprocess.run(
            cmd, check=False, cwd=cwd, capture_output=True, text=True, env=env, timeout=600
        )
        wall_ms = (time.monotonic() - start) * 1000
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        out = {"is_error": True, "result": "", "cli_stdout": proc.stdout[-2000:]}
    out["_wall_ms"] = wall_ms
    out["_returncode"] = proc.returncode
    out["_stderr_tail"] = proc.stderr[-1000:]
    return out


def usage_of(out: dict) -> dict:
    u = out.get("usage") or {}
    return {
        "input_tokens": u.get("input_tokens", 0)
        + u.get("cache_creation_input_tokens", 0)
        + u.get("cache_read_input_tokens", 0),
        "output_tokens": u.get("output_tokens", 0),
        "cost_usd": out.get("total_cost_usd", 0.0),
        "turns": out.get("num_turns", 0),
        "api_ms": out.get("duration_api_ms", 0),
        "wall_ms": out["_wall_ms"],
    }


def input_split_of(out: dict) -> dict:
    """Input tokens per cache class from the CLI's usage block; absent, null or empty is 0."""
    u = out.get("usage") or {}
    return {
        "uncached_input_tokens": u.get("input_tokens") or 0,
        "cache_read_input_tokens": u.get("cache_read_input_tokens") or 0,
        "cache_creation_input_tokens": u.get("cache_creation_input_tokens") or 0,
    }


def add(a: dict, b: dict) -> dict:
    return {k: a.get(k, 0) + b.get(k, 0) for k in b}


def last_json_object(text: str):
    for match in reversed(list(re.finditer(r"\{.*\}", text or "", re.DOTALL))):
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            continue
    return None


def extract_code(text: str) -> str | None:
    match = re.search(r"```(?:python)?\n(.*?)```", text or "", re.DOTALL)
    return match.group(1) if match else None


def events_for(record_path: Path, task_run_id: str) -> dict:
    if not record_path.exists():
        return {"tool_calls": 0, "tool_errors": 0, "refusals": 0}
    events = [e for e in record.read(record_path) if e["task_id"] == task_run_id]
    calls = [e for e in events if e["kind"] == "tool_call"]
    return {
        "tool_calls": len(calls),
        "tool_errors": sum(1 for e in calls if e["outcome"] == "error"),
        "refusals": sum(1 for e in events if e["kind"] == "refusal"),
    }


def condition_a(task: dict, model: str, record_path: Path, task_run_id: str, request: str | None = None, cap: ModelCallCap | None = None) -> dict:
    server = {
        "mcpServers": {
            "ledger": {
                "command": sys.executable,
                "args": [str(HERE / "ledger_mcp_server.py")],
                "env": {
                    "POC_RECORD_PATH": str(record_path),
                    "POC_TASK_ID": task_run_id,
                    "POC_FIXTURE": os.environ.get("POC_FIXTURE", ""),
                    "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
                },
            }
        }
    }
    extra = [
        "--tools",
        "",
        "--mcp-config",
        json.dumps(server),
        "--allowedTools",
        "mcp__ledger__list_invoices",
        "mcp__ledger__get_customer",
    ]
    if cap is not None:
        cap.take()
    out = run_cli(task["text"] if request is None else request, PROMPT_A, extra, model)
    answer = last_json_object(out.get("result", ""))
    return {
        "answer": answer,
        "usage": usage_of(out),
        "attempts": 1,
        "errors": [] if not out.get("is_error") else [f"cli_error: {out.get('subtype')}"],
        "raw": [out],
    }


def capability_b(deadline: float) -> Capability:
    """The one-execution capability B, C and C+v issue: every catalog tool, read_only."""
    cat = catalog.build_catalog()
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={k: e.schema_sha256 for k, e in cat.items()},
        allowed_effects=frozenset({"read_only"}),
        deadline=deadline,
    )


def execute_b(
    code: str, gateway: Gateway, params: dict | None, capability: Capability
) -> executor.ExecutionResult:
    refused = gateway.refuse_model_code_run(capability)
    if refused is not None:
        return executor.ExecutionResult(
            outcome="error", error_type=refused.value, tool_refusal_reason=refused.value
        )
    caller = lambda name, args: gateway.call(capability, name, args)
    return monty_executor.run(code, "run", {} if params is None else params, caller, RUN_TIMEOUT_S)


def condition_b(
    task: dict,
    model: str,
    record_path: Path,
    task_run_id: str,
    events=None,
    request: str | None = None,
    system_prompt: str | None = None,
    params: dict | None = None,
    cap: ModelCallCap | None = None,
) -> dict:
    text = task["text"] if request is None else request
    gateway = Gateway(catalog.build_catalog(), record_path, "poc-session", task_run_id, "local")
    usage, raw, errors, exec_ms = {}, [], [], 0.0
    prompt = text
    answer, attempts = None, 0
    for attempts in range(1, MAX_ATTEMPTS_B + 1):
        if cap is not None:
            cap.take()
        out = run_cli(prompt, PROMPT_B if system_prompt is None else system_prompt, ["--tools", ""], model)
        raw.append(out)
        usage = add(usage, usage_of(out))
        code = extract_code(out.get("result", ""))
        if events is not None:
            events.generation(code is not None)
        if code is None:
            errors.append("no_code_block")
            if events is not None:
                events.no_code(attempts)
            prompt = text + "\n\nYour previous reply had no python code block. Try again."
            continue
        start = time.monotonic()
        capability = capability_b(start + RUN_TIMEOUT_S)
        result = execute_b(code, gateway, params, capability)
        elapsed_s = time.monotonic() - start
        exec_ms += elapsed_s * 1000
        refused = task_events.refusal_reason(record_path, capability.execution_id)
        if events is not None:
            events.executed(attempts, result, elapsed_s, capability, refusal_reason=refused)
        raw[-1]["_code"] = code
        raw[-1]["_exec"] = {
            "outcome": result.outcome,
            "error_type": result.error_type,
            "error_message": (result.error_message or "")[:500],
        }
        if refused is None and result.outcome == "ok" and isinstance(result.value, dict):
            answer = result.value
            break
        outcome = result.outcome if refused is None else "refused"
        error_type = result.error_type if refused is None else refused
        errors.append(f"exec_{outcome}:{error_type}")
        # Runtime signal only (EXPERIMENT.md section 5): the error, never the expected answer.
        prompt = (
            text + "\n\nYour previous code:\n```python\n" + code + "```\nfailed with "
            f"{error_type}: {(result.error_message or '')[:400]}\nFix it."
        )
    usage["exec_ms"] = exec_ms
    usage["wall_ms"] = usage.get("wall_ms", 0) + exec_ms
    return {"answer": answer, "usage": usage, "attempts": attempts, "errors": errors, "raw": raw}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--tasks", default="", help="comma-separated task ids (default all)")
    parser.add_argument("--conditions", default="A,B")
    args = parser.parse_args()
    model = os.environ.get("POC_MODEL", "")
    if not model:
        raise SystemExit("set POC_MODEL to the model alias to evaluate")
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    record_path = out_dir / "execution_record.jsonl"
    wanted = set(filter(None, args.tasks.split(",")))
    rows = []
    for rep in range(args.reps):
        for task in TASKS:
            if wanted and task["id"] not in wanted:
                continue
            for cond in args.conditions.split(","):
                task_run_id = f"{cond}-{task['id']}-r{rep}"
                if cond == "A":
                    res = condition_a(task, model, record_path, task_run_id)
                else:
                    res = condition_b(task, model, record_path, task_run_id)
                expected = task["expected"]()
                row = {
                    "task_run_id": task_run_id,
                    "condition": cond,
                    "task": task["id"],
                    "rep": rep,
                    "executor": EXECUTOR if cond == "B" else "mcp_direct",
                    "correct": res["answer"] == expected,
                    "answer": res["answer"],
                    "expected": expected,
                    "attempts": res["attempts"],
                    "errors": res["errors"],
                    **res["usage"],
                    **events_for(record_path, task_run_id),
                }
                rows.append(row)
                with (out_dir / "raw.jsonl").open("a") as fh:
                    fh.write(json.dumps({"task_run_id": task_run_id, "raw": res["raw"]}) + "\n")
                with (out_dir / "rows.jsonl").open("a") as fh:
                    fh.write(json.dumps(row) + "\n")
                print(
                    f"{task_run_id}: correct={row['correct']} turns={row['turns']} "
                    f"tool_calls={row['tool_calls']} in={row['input_tokens']} "
                    f"out={row['output_tokens']} cost=${row['cost_usd']:.4f} "
                    f"wall={row['wall_ms']:.0f}ms errors={row['errors']}",
                    flush=True,
                )


if __name__ == "__main__":
    main()
