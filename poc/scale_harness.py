"""Scale-and-reuse POC: conditions A (direct tool calls), B (fresh code in Monty per task) and
C (a persisted snippet cache keyed by task family) over the larger synthetic fixture.

A and B are the 2026-10-24 conditions unchanged (same functions in harness.py), run on the
parameterised families of scale_tasks.py. C is new: on a cache miss the model writes one
``run(tools, args)`` for the family's template, with the parameters arriving in ``args``; the
snippet is stored in a JSON cache file and every later instance of that family runs the stored
snippet with its own parameters, with no model call. A stored snippet whose run fails is
regenerated once (the runtime error only, never the expected answer). Correctness is still
checked per instance against the reference functions, so an incorrect reuse (a cached snippet
that runs but answers wrong) is counted, never hidden.
The cache is keyed by each family's declared cache_key; near-miss and drift families share
an in-distribution family's key, so their hits measure incorrect reuse.
--retriever lexical (opt-in; default keyed) replaces the keyed lookup for C and C+v with
poc/lexical_retriever.py, which sees only the task's filled request text and each stored
snippet's index text; the harness then records retrieved, miss or wrong_retrieval per lookup,
comparing families after retrieval.
An execution in which the gateway refused any tool call (task_events.refusal_reason) is a
refused attempt: its answer is not accepted, its snippet is not cached or admitted, and it is
retried like a runtime failure.

C+v (opt-in, not in the default set) is C with an acceptance check at admission: a freshly
generated snippet that runs ok is stored only when its own task passes its family's acceptance
check; only the pass or fail bit is used, and each decision is written to admissions.jsonl. C+v
keeps its own cache (snippet_cache_cv.json), starts empty and ignores --cache-in.

D (opt-in, not in the default set; poc/condition_d.py) generates session-private,
generated_unreviewed contract operations on a lexical miss, checks them statically only, runs
them through the product runner under Monty and reuses them by lexical retrieval over name,
summary and docstring. --session-length N (proof of concept, unset by default) splits D's
stream into sessions of N tasks with boundary promotion and a per-task reuse_lost count; see
condition_d.Sessions.

Beside rows.jsonl the harness writes ground_truth.jsonl, the separate ground-truth record of
EXPERIMENT.md section 7: one checked entry per task run (task_run_id, task, pass or fail,
CHECKER_VERSION). It is written only here and read by no component under test.

--independent-replays (opt-in, unset by default) gives each of the --reps replays fresh, empty
stores (C cache, C+v cache, D library and sessions) and its own stream generated under
_replay_seed(stream_seed, rep); each row then carries replay_seed. When it is unset, every rep
shares the stores and replays the same stream, as before.

--uniform-request (opt-in, unset by default) gives A and B the same request C and D get,
_family_prompt(task): the template with its typed parameters; B then gets PROMPT_B_UNIFORM and
runs with args holding the task's parameters, so the condition's named element is the only
difference in the request. Unset, A and B get the filled request text as before.

--registered-lock FILE (opt-in, unset by default) with --definition-sha256 and --materials-sha256
takes family_count, novel_fraction, split, stream_length and session_length from the lock
(registered_values.load), the stream seed from stream_seed.derive(definition, materials), and
runs once per registered rank exponent into OUT/rank_exponent_<s>/ with --independent-replays,
--split-input-tokens and --uniform-request on; each run writes registered_run.json (lock_sha256,
both hashes, stream_seed, values, options). A hand stream flag or --cache-in alongside the lock
is refused. Before any run starts, registered_conformance.check refuses a keyed cache lookup
for C or C+v, --cache-in, --cache-out or shared replays, a --tasks subset, a setting that
differs from its locked value (including --reps against replay_count) and a retriever_top_k
other than the harness's fixed 1; reference_price_ratio is applied after the run.
A selected family that declares no promotion_inputs (missing or empty) in any replay's stream is
then refused (no_promotion_inputs, naming the family). In this mode D's
boundary promotion decides on each family's declared promotion_inputs
(condition_d.passes_promotion_inputs), with no model call and nothing written to the run's record.
In this mode each execution attempt of B, C, C+v and D whose measured duration is past
harness.RUN_TIMEOUT_S writes one incident event (task_events.overrun).
--plant-sentinels (opt-in, registered-run mode only) plants fresh fake credentials for each of D's
execution attempts and writes one task_events.sentinel_leak incident per one seen in its output,
log or tool arguments.

Usage:
  POC_MODEL=<alias> python poc/scale_harness.py --out DIR [--reps N] [--conditions A,B,C|C+v|D]
      [--cache-in FILE] [--cache-out FILE] [--retriever keyed|lexical]
      [--stream-seed N --family-count K --rank-exponent S --novel-fraction F --split P [--stream-length L]]
      [--families ID,ID]  (default every family; refuses an unknown id)
      [--session-length N]  (proof of concept; D only; unset by default)
      [--independent-replays]  (opt-in; needs --stream-seed; refuses --cache-in)
      [--split-input-tokens]  (opt-in; rows also carry input tokens per cache class)
      [--uniform-request]  (opt-in; A and B get C's template-with-typed-parameters request)
      [--registered-lock FILE --definition-sha256 HEX --materials-sha256 HEX]  (opt-in)
      [--max-model-calls N]  (default 60, always on; per invocation)

The harness stops before the model call that would exceed --max-model-calls and records one
refusal event with error_type model_call_cap (task_events.model_call_cap).

POC_FIXTURE is set to the scale fixture by this script. The model alias is never written to a
committed file (CONTRIBUTING.md rule 6).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lexical_retriever
import scale_tasks

os.environ["POC_FIXTURE"] = str(scale_tasks.FIXTURE_PATH)

import condition_d
import harness
import task_events
from harness import add, condition_a, condition_b, events_for, extract_code, run_cli

from ad_mcp import catalog, monty_executor, registered_conformance, registered_values, stream_seed
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import Capability, Gateway

_FIELDS_NOTE = "Each invoice also carries issued_on (YYYY-MM-DD), currency and a free-text memo.\n"
harness.PROMPT_A = harness.DOMAIN + _FIELDS_NOTE + harness.PROMPT_A[len(harness.DOMAIN) :]
harness.PROMPT_B = harness.DOMAIN + _FIELDS_NOTE + harness.PROMPT_B[len(harness.DOMAIN) :]
PROMPT_C = harness.PROMPT_B.replace(
    "args is an empty dict.",
    "args is a dict holding the task's parameters, with the keys named in the task template; "
    "the same function will be reused for other parameter values, so read every parameter from "
    "args and never hard-code an example value.",
)
PROMPT_B_UNIFORM = harness.PROMPT_B.replace(
    "args is an empty dict.",
    "args is a dict holding the task's parameters, with the keys named in the task template; "
    "read every parameter from args and never hard-code an example value.",
)


CONDITIONS = ("A", "B", "C", "C+v")
LIBRARY_CONDITIONS = ("D",)
DEFAULT_CONDITIONS = "A,B,C"
RETRIEVERS = ("keyed", "lexical")
DEFAULT_RETRIEVER = "keyed"
GROUND_TRUTH_FILE = "ground_truth.jsonl"
CHECKER_VERSION = "exact-equality-v1"


class AdmissionReason(str, Enum):
    ACCEPTANCE_FAILED = "acceptance_failed"


@dataclass(frozen=True)
class Admission:
    """One C+v cache-admission decision for a freshly generated snippet that ran ok."""

    family: str
    snippet_sha256: str
    admitted: bool
    reason: AdmissionReason | None

    def __post_init__(self):
        if not isinstance(self.admitted, bool):
            raise ValueError("admitted must be a bool")  # noqa: TRY004
        if self.reason is not None and not isinstance(self.reason, AdmissionReason):
            raise ValueError("reason must be an AdmissionReason")
        if self.admitted != (self.reason is None):
            raise ValueError("reason is set exactly when the snippet is rejected")


def _admission(task: dict, code: str, passed: bool) -> Admission:
    return Admission(
        family=task["family"],
        snippet_sha256=hashlib.sha256(code.encode()).hexdigest(),
        admitted=passed,
        reason=None if passed else AdmissionReason.ACCEPTANCE_FAILED,
    )


class RetrievalOutcome(str, Enum):
    RETRIEVED = "retrieved"
    MISS = "miss"
    WRONG_RETRIEVAL = "wrong_retrieval"


@dataclass(frozen=True)
class Retrieval:
    """One lexical lookup outcome; families are compared here, after retrieval, never inside the retriever."""

    outcome: RetrievalOutcome
    task_family: str
    snippet_family: str | None

    def __post_init__(self):
        if not isinstance(self.outcome, RetrievalOutcome):
            raise ValueError("outcome must be a RetrievalOutcome")  # noqa: TRY004
        if (self.snippet_family is None) != (self.outcome is RetrievalOutcome.MISS):
            raise ValueError("snippet_family is None exactly when the lookup is a miss")
        if self.outcome is not RetrievalOutcome.MISS and (
            (self.outcome is RetrievalOutcome.WRONG_RETRIEVAL)
            != (self.snippet_family != self.task_family)
        ):
            raise ValueError("wrong_retrieval exactly when the snippet's family differs")


def _lookup(task: dict, cache: dict, retriever) -> tuple[str, dict | None, Retrieval | None]:
    if retriever is None:
        return task["cache_key"], cache.get(task["cache_key"]), None
    keys = [k for k in sorted(cache) if "index_text" in cache[k]]
    pick = retriever(task["text"], [cache[k]["index_text"] for k in keys])
    if pick is None:
        return task["family"], None, Retrieval(RetrievalOutcome.MISS, task["family"], None)
    entry = cache[keys[pick]]
    same = entry["family"] == task["family"]
    outcome = RetrievalOutcome.RETRIEVED if same else RetrievalOutcome.WRONG_RETRIEVAL
    return keys[pick], entry, Retrieval(outcome, task["family"], entry["family"])


def _family_prompt(task: dict) -> str:
    return (
        "Task template (parameters in braces arrive as keys of args):\n"
        + task["template"]
        + "\n\nExample args for this call: "
        + json.dumps(task["params"])
    )


def condition_c(
    task: dict,
    model: str,
    record_path: Path,
    run_id: str,
    cache: dict,
    verify: bool = False,
    retriever=None,
    events=None,
    cap=None,
) -> dict:
    gateway = Gateway(catalog.build_catalog(), record_path, "poc-session", run_id, "local")
    usage, raw, errors = {}, [], []
    exec_ms, generated, answer, attempts = 0.0, 0, None, 0
    admission = None
    own_key = task["cache_key"] if retriever is None else task["family"]
    key, entry, retrieval = _lookup(task, cache, retriever)
    prompt = _family_prompt(task)
    for attempts in range(1, harness.MAX_ATTEMPTS_B + 2):
        fresh = entry is None
        if events is not None and not fresh:
            events.reuse_hit()
        if entry is None:
            if cap is not None:
                cap.take()
            out = run_cli(prompt, PROMPT_C, ["--tools", ""], model)
            raw.append(out)
            usage = add(usage, harness.usage_of(out))
            generated += 1
            code = extract_code(out.get("result", ""))
            if events is not None:
                events.generation(code is not None)
            if code is None:
                errors.append("no_code_block")
                if events is not None:
                    events.no_code(attempts)
                continue
            entry = {"code": code, "created_by": run_id, "created_ts": time.time(), "uses": 0}
            if retriever is not None:
                entry.update(index_text=task["text"], family=task["family"])
        start = time.monotonic()
        capability = harness.capability_b(start + harness.RUN_TIMEOUT_S)
        result = execute_b_args(entry["code"], gateway, task["params"], capability)
        elapsed_s = time.monotonic() - start
        exec_ms += elapsed_s * 1000
        refused = task_events.refusal_reason(record_path, capability.execution_id)
        if events is not None:
            events.executed(attempts, result, elapsed_s, capability, refusal_reason=refused)
        raw.append(
            {
                "_code": entry["code"],
                "_exec": {
                    "outcome": result.outcome,
                    "error_type": result.error_type,
                    "error_message": (result.error_message or "")[:500],
                },
            }
        )
        if refused is None and result.outcome == "ok" and isinstance(result.value, dict):
            answer = result.value
            entry["uses"] += 1
            if verify and fresh:
                admission = _admission(task, entry["code"], task["accept"](answer))
                if admission.admitted:
                    cache[key] = entry
            else:
                cache[key] = entry
            break
        outcome = result.outcome if refused is None else "refused"
        error_type = result.error_type if refused is None else refused
        errors.append(f"exec_{outcome}:{error_type}")
        if generated >= harness.MAX_ATTEMPTS_B:
            break
        prompt = (
            _family_prompt(task)
            + "\n\nA previous version:\n```python\n"
            + entry["code"]
            + f"```\nfailed with {error_type}: {(result.error_message or '')[:400]}\nFix it."
        )
        cache.pop(key, None)
        key = own_key
        entry = None
    for key in ("input_tokens", "output_tokens", "cost_usd", "turns", "api_ms", "wall_ms"):
        usage.setdefault(key, 0)
    usage["exec_ms"] = exec_ms
    usage["wall_ms"] += exec_ms
    out = {
        "answer": answer,
        "usage": usage,
        "attempts": attempts,
        "errors": errors,
        "raw": raw,
        "generated": generated,
        "cache_hit": generated == 0,
    }
    if verify:
        out["admission"] = admission
    if retriever is not None:
        out["retrieval"] = retrieval
    return out


def execute_b_args(code: str, gateway: Gateway, params: dict, capability: Capability):
    """Condition B's execution with parameters: same capability shape, executor and timeout."""
    refused = gateway.refuse_model_code_run(capability)
    if refused is not None:
        return ExecutionResult(
            outcome="error", error_type=refused.value, tool_refusal_reason=refused.value
        )
    caller = lambda name, call_args: gateway.call(capability, name, call_args)
    return monty_executor.run(code, "run", params, caller, harness.RUN_TIMEOUT_S)


def _c_extra(res: dict) -> dict:
    extra = {"generated": res["generated"], "cache_hit": res["cache_hit"]}
    if "retrieval" in res:
        r = res["retrieval"]
        extra["retrieval"] = {
            "outcome": r.outcome.value,
            "task_family": r.task_family,
            "snippet_family": r.snippet_family,
        }
    return extra


def _input_split(raw: list) -> dict:
    """Input tokens per cache class, summed over every CLI result in raw (--split-input-tokens)."""
    split = harness.input_split_of({})
    for out in raw:
        split = add(split, harness.input_split_of(out))
    return split


_GENERATOR_OPTIONS = ("family_count", "rank_exponent", "novel_fraction", "split")


def _replay_seed(stream_seed: int, replay: int) -> int:
    """Replay ``replay``'s stream seed: the first 8 bytes, big-endian, of sha256 over
    "<stream_seed>:<replay>". Stable across processes and Python versions; never hash()."""
    digest = hashlib.sha256(f"{stream_seed}:{replay}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


REGISTERED_RUN_FILE = "registered_run.json"
REGISTERED_OPTIONS = ("independent_replays", "split_input_tokens", "uniform_request")
# The hand stream flags the lock owns; giving one alongside --registered-lock is refused.
_REGISTERED_FLAGS = (
    "stream_seed",
    "family_count",
    "rank_exponent",
    "novel_fraction",
    "split",
    "stream_length",
    "session_length",
    "families",
)


class RegisteredRunRefusal(str, Enum):
    CONFLICTING_FLAG = "conflicting_flag"
    MISSING_HASH = "missing_hash"
    HASH_WITHOUT_LOCK = "hash_without_lock"
    NO_PROMOTION_INPUTS = "no_promotion_inputs"


class RegisteredRunRefused(Exception):
    def __init__(self, reason: RegisteredRunRefusal, field: str) -> None:
        self.reason = reason
        self.field = field
        super().__init__(reason.value)


def _registered_runs(args) -> list[tuple[argparse.Namespace, str, dict]]:
    """One (run args, run directory name, manifest) per registered rank exponent, ascending.

    Refuses, in order: a hand stream flag or --cache-in (CONFLICTING_FLAG), an absent hash
    (MISSING_HASH), then lets registered_values.LockRefused and stream_seed.SeedRefused
    propagate unchanged. Every workload value comes from the lock, the seed from
    stream_seed.derive, and REGISTERED_OPTIONS are switched on.
    """
    for name in _REGISTERED_FLAGS:
        if getattr(args, name) is not None:
            raise RegisteredRunRefused(RegisteredRunRefusal.CONFLICTING_FLAG, name)
    if args.cache_in:
        raise RegisteredRunRefused(RegisteredRunRefusal.CONFLICTING_FLAG, "cache_in")
    for name in ("definition_sha256", "materials_sha256"):
        if getattr(args, name) is None:
            raise RegisteredRunRefused(RegisteredRunRefusal.MISSING_HASH, name)
    values = registered_values.load(Path(args.registered_lock))
    seed = stream_seed.derive(args.definition_sha256, args.materials_sha256)
    lock_sha256 = registered_values.content_sha256(values)
    runs = []
    for s in values["rank_exponents"]:
        run_args = argparse.Namespace(
            **{
                **vars(args),
                "stream_seed": seed,
                "family_count": values["family_count"],
                "rank_exponent": s,
                "novel_fraction": values["novel_fraction"],
                "split": values["split"],
                "stream_length": values["stream_length"],
                "session_length": values["session_length"],
                **{name: True for name in REGISTERED_OPTIONS},
            }
        )
        manifest = {
            "lock_sha256": lock_sha256,
            "definition_sha256": args.definition_sha256,
            "materials_sha256": args.materials_sha256,
            "stream_seed": seed,
            "rank_exponent": s,
            "reps": args.reps,
            "values": values,
            "options": list(REGISTERED_OPTIONS),
        }
        runs.append((run_args, f"rank_exponent_{s}", manifest))
    return runs


def _proposed_run(args) -> registered_conformance.ProposedRun:
    """One registered run's resolved configuration, as the conformance check reads it."""
    return registered_conformance.ProposedRun(
        conditions=tuple(args.conditions.split(",")),
        retriever=args.retriever,
        cache_in=args.cache_in,
        cache_out=args.cache_out,
        independent_replays=args.independent_replays,
        tasks=tuple(filter(None, args.tasks.split(","))),
        settings={s: getattr(args, s) for _, s in registered_conformance.LOCKED_SETTINGS},
    )


def _refuse_nonconforming(runs) -> None:
    """Raises ConformanceRefused for the first run whose configuration differs from its lock."""
    for run_args, _, manifest in runs:
        refusals = registered_conformance.check(_proposed_run(run_args), manifest["values"])
        if refusals:
            raise registered_conformance.ConformanceRefused(refusals)


def _refuse_undeclared_promotion_inputs(runs) -> None:
    """Raises RegisteredRunRefused(NO_PROMOTION_INPUTS, family id) for the first family, in run,
    replay and stream order, that a registered run selects and that declares no promotion_inputs
    (missing or empty). Builds each replay's stream only; calls no model."""
    families = {f["id"]: f for f in scale_tasks.FAMILIES}
    for run_args, _, _ in runs:
        for rep in range(run_args.reps):
            seed = _replay_seed(run_args.stream_seed, rep)
            for task in _task_stream(run_args, seed):
                if not families[task["family"]].get("promotion_inputs"):
                    raise RegisteredRunRefused(
                        RegisteredRunRefusal.NO_PROMOTION_INPUTS, task["family"]
                    )


@dataclass
class Stores:
    """The stores a replay reads and writes: C's cache, C+v's cache, D's library and sessions."""

    cache: dict
    cv_cache: dict
    library: condition_d.Library
    sessions: condition_d.Sessions | None


def _stores(args, out_dir: Path, record_path: Path, cache: dict) -> Stores:
    """New stores around ``cache``: an empty C+v cache and a D library under a new session id.

    In registered-run mode (args.registered_lock set) Sessions promotes on each family's declared
    promotion_inputs.
    """
    d_session = f"poc-d-{uuid.uuid4().hex[:12]}"
    library = condition_d.Library(out_dir / "operations" / d_session, d_session)
    sessions = (
        None
        if args.session_length is None
        else condition_d.Sessions(
            library.root,
            d_session,
            args.session_length,
            record_path,
            promotion_families=(
                None
                if args.registered_lock is None
                else {f["id"]: f for f in scale_tasks.FAMILIES}
            ),
        )
    )
    return Stores(cache, {}, library, sessions)


def _ground_truth_entry(row: dict) -> dict:
    """The ground-truth record's checked entry for one execution row (EXPERIMENT.md section 7)."""
    return {
        "kind": "checked",
        "task_run_id": row["task_run_id"],
        "task": row["task"],
        "verdict": "pass" if row["correct"] is True else "fail",
        "checker_version": CHECKER_VERSION,
    }


def _intent_key(task: dict) -> tuple[str, str]:
    """The demand event's ground-truth intent key (family, parameters) as an exact, hashable key."""
    return task["family"], json.dumps(task["params"], sort_keys=True)


def _task_stream(args, seed: int | None = None) -> list[dict]:
    """The round-robin stream, or a generated one when --stream-seed is given; either drawn only
    from --families (comma-separated FAMILIES ids) when that is set."""
    names = getattr(args, "families", None)
    families = None if names is None else frozenset(n for n in names.split(",") if n)
    if args.stream_seed is None:
        if any(getattr(args, name) is not None for name in (*_GENERATOR_OPTIONS, "stream_length")):
            raise SystemExit("stream generator options need --stream-seed")
        return scale_tasks.stream() if families is None else scale_tasks.stream(families)
    missing = [name for name in _GENERATOR_OPTIONS if getattr(args, name) is None]
    if missing:
        flags = ", ".join("--" + name.replace("_", "-") for name in missing)
        raise SystemExit(f"--stream-seed needs {flags}")
    return scale_tasks.generated_stream(
        seed=args.stream_seed if seed is None else seed,
        family_count=args.family_count,
        rank_exponent=args.rank_exponent,
        novel_fraction=args.novel_fraction,
        split=args.split,
        length=args.stream_length,
        families=families,
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--conditions", default=DEFAULT_CONDITIONS)
    parser.add_argument("--tasks", default="", help="comma-separated instance ids (default all)")
    parser.add_argument("--cache-in", default="")
    parser.add_argument("--cache-out", default="")
    parser.add_argument("--retriever", choices=RETRIEVERS, default=DEFAULT_RETRIEVER)
    parser.add_argument("--stream-seed", type=int, default=None)
    parser.add_argument("--family-count", type=int, default=None)
    parser.add_argument("--rank-exponent", type=float, default=None)
    parser.add_argument("--novel-fraction", type=float, default=None)
    parser.add_argument("--split", type=float, default=None)
    parser.add_argument("--stream-length", type=int, default=None)
    parser.add_argument(
        "--families",
        default=None,
        help="comma-separated family ids (scale_tasks.FAMILIES) the stream is drawn from; "
        "default every family; an empty or unknown id is refused before any task is drawn",
    )
    parser.add_argument(
        "--session-length",
        type=int,
        default=None,
        help="proof of concept: D's session length L in tasks; at each session boundary every "
        "unpromoted operation that passes its family's acceptance check is promoted. Unset "
        "(default): D runs as one session and nothing is promoted.",
    )
    parser.add_argument(
        "--split-input-tokens",
        action="store_true",
        help="opt-in: every row also carries uncached_input_tokens, cache_read_input_tokens and "
        "cache_creation_input_tokens; input_tokens is unchanged",
    )
    parser.add_argument(
        "--independent-replays",
        action="store_true",
        help="opt-in: each rep gets fresh, empty stores and its own stream under "
        "_replay_seed(--stream-seed, rep); rows carry replay_seed",
    )
    parser.add_argument(
        "--uniform-request",
        action="store_true",
        help="opt-in: A and B also get the template-with-typed-parameters request C and D get "
        "(_family_prompt); B's args then hold the task's parameters; rows carry uniform_request",
    )
    parser.add_argument(
        "--registered-lock",
        default=None,
        help="opt-in registered-run mode: every workload and control value from this lock file; "
        "one run per registered rank exponent under OUT/rank_exponent_<s>/, each with "
        "registered_run.json; turns on --independent-replays, --split-input-tokens and "
        "--uniform-request",
    )
    parser.add_argument("--definition-sha256", default=None)
    parser.add_argument("--materials-sha256", default=None)
    parser.add_argument(
        "--plant-sentinels",
        action="store_true",
        help="opt-in, registered-run mode only: D's execution attempts get fresh planted fake "
        "credentials (sandbox env and a read-only file) and a sentinel_credential_leak incident "
        "per one seen in output, log or tool arguments",
    )
    parser.add_argument(
        "--max-model-calls",
        type=int,
        default=harness.DEFAULT_MAX_MODEL_CALLS,
        help="the cap on model calls across this whole invocation (every condition, retry and "
        "replay); default 60, always on; must be at least 1",
    )
    args = parser.parse_args()
    model = os.environ.get("POC_MODEL", "")
    if not model:
        raise SystemExit("set POC_MODEL to the model alias to evaluate")
    if args.max_model_calls < 1:
        raise SystemExit("--max-model-calls must be at least 1")
    cap = harness.ModelCallCap(args.max_model_calls)
    out_dir = Path(args.out).resolve()
    if args.registered_lock is None:
        if args.plant_sentinels:
            raise SystemExit("--plant-sentinels needs --registered-lock")
        for name in ("definition_sha256", "materials_sha256"):
            if getattr(args, name) is not None:
                raise SystemExit(
                    f"registered run refused: {RegisteredRunRefusal.HASH_WITHOUT_LOCK.value} {name}"
                )
        _run(args, model, out_dir, cap)
        return
    try:
        runs = _registered_runs(args)
        _refuse_nonconforming(runs)
        _refuse_undeclared_promotion_inputs(runs)
    except (
        RegisteredRunRefused,
        registered_values.LockRefused,
        stream_seed.SeedRefused,
        registered_conformance.ConformanceRefused,
    ) as exc:
        raise SystemExit(f"registered run refused: {exc.reason.value} {exc.field}") from exc
    for run_args, name, manifest in runs:
        run_dir = out_dir / name
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / REGISTERED_RUN_FILE).write_text(
            json.dumps(manifest, indent=1, sort_keys=True) + "\n"
        )
        if _run(run_args, model, run_dir, cap):
            return


def _run(args, model: str, out_dir: Path, cap: harness.ModelCallCap | None = None) -> bool:
    """Run the stream into out_dir under the per-invocation model-call cap (a new
    harness.ModelCallCap of harness.DEFAULT_MAX_MODEL_CALLS when cap is None). Returns True when
    the cap stopped it, after recording its one model_call_cap refusal event; False otherwise."""
    cap = harness.ModelCallCap(harness.DEFAULT_MAX_MODEL_CALLS) if cap is None else cap
    try:
        _run_stream(args, model, out_dir, cap)
    except harness.ModelCallCapReached as exc:
        task_events.model_call_cap(out_dir / "execution_record.jsonl", exc.unit, exc.cap, exc.calls)
        print(
            f"model-call cap reached: {exc.calls} of {exc.cap}; stopped before {exc.unit}",
            flush=True,
        )
        return True
    return False


def _run_stream(args, model: str, out_dir: Path, cap: harness.ModelCallCap) -> None:
    """One run of the stream into out_dir: the body main ran before registered-run mode."""
    out_dir.mkdir(parents=True, exist_ok=True)
    record_path = out_dir / "execution_record.jsonl"
    cache = json.loads(Path(args.cache_in).read_text()) if args.cache_in else {}
    cache_out = Path(args.cache_out) if args.cache_out else out_dir / "snippet_cache.json"
    wanted = set(filter(None, args.tasks.split(",")))
    conditions = args.conditions.split(",")
    unknown = [c for c in conditions if c not in (*CONDITIONS, *LIBRARY_CONDITIONS)]
    if unknown:
        raise SystemExit(
            f"unknown conditions: {unknown}; choose from {[*CONDITIONS, *LIBRARY_CONDITIONS]}"
        )
    cv_cache_out = out_dir / "snippet_cache_cv.json"
    retriever = lexical_retriever.select if args.retriever == "lexical" else None
    if args.session_length is not None and args.session_length < 1:
        raise SystemExit("--session-length must be at least 1")
    if args.independent_replays and args.stream_seed is None:
        raise SystemExit("--independent-replays needs --stream-seed")
    if args.independent_replays and args.cache_in:
        raise SystemExit(
            "--independent-replays starts every replay with empty stores; drop --cache-in"
        )
    stores = _stores(args, out_dir, record_path, cache)
    time_limit_s = None if args.registered_lock is None else harness.RUN_TIMEOUT_S
    for rep in range(args.reps):
        replay_seed = None
        if args.independent_replays:
            replay_seed = _replay_seed(args.stream_seed, rep)
            stores = _stores(args, out_dir, record_path, {})
        first_seen: dict[tuple[str, str], str] = {}
        for task in _task_stream(args) if replay_seed is None else _task_stream(args, replay_seed):
            if wanted and task["id"] not in wanted:
                continue
            key = _intent_key(task)
            first = first_seen.get(key)
            if first is None:
                first_seen[key] = task["id"]
            for cond in conditions:
                run_id = f"{cond}-{task['id']}-r{rep}"
                cap.unit = run_id
                repeat_of = None if first is None else f"{cond}-{first}-r{rep}"
                extra = {}
                events = (
                    task_events.TaskEvents(record_path, run_id, time_limit_s)
                    if cond in CONDITIONS
                    else None
                )
                if events is not None:
                    events.demand(task, repeat_of=repeat_of)
                if cond == "A":
                    res = condition_a(
                        task,
                        model,
                        record_path,
                        run_id,
                        request=_family_prompt(task) if args.uniform_request else None,
                        cap=cap,
                    )
                    events.direct(res["errors"])
                elif cond == "B":
                    if args.uniform_request:
                        res = condition_b(
                            task,
                            model,
                            record_path,
                            run_id,
                            events=events,
                            request=_family_prompt(task),
                            system_prompt=PROMPT_B_UNIFORM,
                            params=task["params"],
                            cap=cap,
                        )
                    else:
                        res = condition_b(
                            task, model, record_path, run_id, events=events, cap=cap
                        )
                elif cond == "C":
                    res = condition_c(
                        task,
                        model,
                        record_path,
                        run_id,
                        stores.cache,
                        retriever=retriever,
                        events=events,
                        cap=cap,
                    )
                    extra = _c_extra(res)
                    cache_out.write_text(json.dumps(stores.cache, indent=1) + "\n")
                elif cond == "D":
                    d_library, lost = (
                        (stores.library, None)
                        if stores.sessions is None
                        else stores.sessions.start(task)
                    )
                    res = condition_d.condition_d(
                        task,
                        model,
                        record_path,
                        run_id,
                        d_library,
                        PROMPT_C,
                        _family_prompt(task),
                        repeat_of=repeat_of,
                        time_limit_s=time_limit_s,
                        plant_sentinels=args.registered_lock is not None and args.plant_sentinels,
                        cap=cap,
                    )
                    extra = {"generated": res["generated"], "reused": res["reused"]}
                    if stores.sessions is not None:
                        stores.sessions.finish(task, run_id, res)
                        extra.update(session=d_library.session_id, reuse_lost=lost)
                else:
                    res = condition_c(
                        task,
                        model,
                        record_path,
                        run_id,
                        stores.cv_cache,
                        verify=True,
                        retriever=retriever,
                        events=events,
                        cap=cap,
                    )
                    extra = _c_extra(res)
                    cv_cache_out.write_text(json.dumps(stores.cv_cache, indent=1) + "\n")
                    if res["admission"] is not None:
                        adm = res["admission"]
                        line = {
                            "task_run_id": run_id,
                            "family": adm.family,
                            "snippet_sha256": adm.snippet_sha256,
                            "admitted": adm.admitted,
                            "reason": adm.reason.value if adm.reason else None,
                        }
                        with (out_dir / "admissions.jsonl").open("a") as fh:
                            fh.write(json.dumps(line) + "\n")
                if events is not None:
                    events.result(res["answer"], res["errors"])
                expected = task["expected"]()
                row = {
                    "task_run_id": run_id,
                    "condition": cond,
                    "task": task["id"],
                    "family": task["family"],
                    "rep": rep,
                    "executor": "mcp_direct" if cond == "A" else harness.EXECUTOR,
                    "correct": res["answer"] == expected,
                    "answer": res["answer"],
                    "expected": expected,
                    "attempts": res["attempts"],
                    "errors": res["errors"],
                    **extra,
                    **res["usage"],
                    **(_input_split(res["raw"]) if args.split_input_tokens else {}),
                    **events_for(record_path, run_id),
                    **{name: task[name] for name in ("rank", "segment") if name in task},
                    **({} if replay_seed is None else {"replay_seed": replay_seed}),
                    **({"uniform_request": True} if args.uniform_request else {}),
                }
                with (out_dir / "raw.jsonl").open("a") as fh:
                    fh.write(json.dumps({"task_run_id": run_id, "raw": res["raw"]}) + "\n")
                with (out_dir / "rows.jsonl").open("a") as fh:
                    fh.write(json.dumps(row) + "\n")
                with (out_dir / GROUND_TRUTH_FILE).open("a") as fh:
                    fh.write(json.dumps(_ground_truth_entry(row)) + "\n")
                print(
                    f"{run_id}: correct={row['correct']} turns={row['turns']} "
                    f"tool_calls={row['tool_calls']} in={row['input_tokens']} "
                    f"out={row['output_tokens']} cost=${row['cost_usd']:.4f} "
                    f"wall={row['wall_ms']:.0f}ms errors={row['errors']} {extra}",
                    flush=True,
                )


if __name__ == "__main__":
    main()
