"""The first comparison arm over a customer-service task file: guarded direct calls.

A model (only the dry-run stand-in in this milestone) steps through each task; every tool
call it asks for goes through ``Gateway.call``, bound to ``task['account']``. A read
task's capability allows only the customer-service read-only tools; a write task's
capability offers every customer-service tool as a direct call. For a write task the
scripted user's last turn is the consent turn. It is withheld until the model first hands the
turn back, meaning a step with no tool call. That reply neither ends the task nor is kept as the
answer, and the reference call count plays no part. A write before the consent turn has no
grant and is refused. A model that never hands back stops at ``_MAX_INVOCATIONS_PER_TASK``
(``task_bound_reached``). At the consent turn, and only
then, the harness issues exactly one consent grant, for ``task['consented_write']``,
through ``Gateway.issue_consent_grant``, never from model output or model text. With
``AD_MCP_WRITES_ENABLED`` off the gateway refuses the write ``writes_disabled``. A refused
call ends the task. Each task that ran is judged by the four-part checker. Model
invocations are counted by this harness against a cap and reported, never recorded; the
only events written are the gateway's own ``tool_call`` and ``refusal`` events, and every
per-task tool-call and refusal count is read back from them.

Writes only ``report.json``, ``record.jsonl`` and ``failure_trail.json`` under the caller's
directory, which must lie outside the repository. ``failure_trail.json`` is written only when
a model call fails, rewritten whole with report.json: one entry per failed call with task,
call_index (1-based within the task), request (next_step|write_code|answer), outcome, reason
(a MalformedReason or FailureReason value) and, for malformed only, reply_text cut to
TRAIL_REPLY_TEXT_LIMIT=2000 characters plus reply_text_truncated. The failed task's report
entry carries model_failure_ref {file, index}. The trail never holds a model id, the envelope
or a full reply. Each ``report.json`` entry carries ``consent_grants``, the
number of consent grants the harness issued for the task. report.json is rewritten whole after
every task, through a hidden temporary file swapped in with os.replace, so a run stopped by an
interrupt or an unexpected error keeps every finished task's entry; such a report lists fewer
tasks than were selected and its outcome covers only the tasks it lists. In the code arm, a
returned value the record cannot write as JSON ends only that task, with status
unrenderable_result. The direct arm reads no setting or environment.
Each report entry gives input tokens as uncached_input_tokens, cache_creation_input_tokens and
cache_read_input_tokens, their sum input_tokens_total, and output_tokens. A count is null
(unavailable, never zero-filled) once any of the task's model steps leaves it unreported;
input_tokens_total is null when any of the three input counts is null. A task that never ran
reports 0 for each. The former single input_tokens field (uncached only) is gone, so old and
new reports cannot be mixed under one key.

The code arm (``CompareArm.CODE``) asks the model for code per task and hands it to
``cli.run_submitted_operation`` bound to ``task['account']``, with ``data_flow_check=False``
always. It reads two settings once per run, ``monty_runs_generated_unreviewed`` and the
return-size override ``return_size_limit_bytes``, and never sets them; with the first off every task is refused ``model_written_code`` before
any code runs.
Every model invocation, re-asks after a failed run included, counts against the cap. Its
events are attributed to a task by session id ``cs-compare-code-<task id>``. A write task's
code gets only the read tools. After its run completes, the task continues as direct calls
through the harness's own gateway, bound to ``task['account']`` and sharing the run's backend
state, seeded with the code's returned results and offering every customer-service tool, so
reads after the code and after the write are allowed. The consent turn is withheld until the
model first hands the turn back (a step with no tool call), whatever the number of results;
that reply is not the answer. Then, and only then, it issues exactly the one grant
``task['consented_write']`` names, never from model output; a later step with no tool call
is the answer. A write before the consent turn has no grant and is refused. The phase is
bounded by what remains of ``_MAX_INVOCATIONS_PER_TASK``. Written code that calls a write
tool is refused by its read-only capability.

``ad-mcp cs-compare`` refuses the code arm up front (``code_arm_opt_in_off``) while that
setting is off, and an unknown ``--task`` id (``task_unknown``) before any model invocation.

The chain arms (``chains-only``, ``chains-beside``) offer the chain set from ``--chains`` as
tools through ``cs_chain_tools``; a chain-tool call runs through
``cs_chain_tools.dispatch_chain_call`` bound to ``task['account']``; chains-beside keeps the
direct tools on the same ``Gateway.call`` path as the direct arm; chains-only offers no direct
tool, so the gateway refuses one ``tool_not_in_capability``; with any
``cs_chain_arm.REQUIRED_SETTINGS`` entry off every task is reported ``not_run`` and nothing
runs; in chains-only a task whose intent has no chain is reported ``no_chain_for_label``;
in-chain tool calls and refusals are counted from typed events into the existing ``tool_calls``
and ``refusals`` fields;
a chain arm's model is offered exactly the arm's allowed tools
(``cs_model_client.chain_arm_tools``): the capability's direct tools, then each chain as its
name, summary and schemas only. A write task in a chain arm runs only when
its intent has a chain in chains-only (otherwise no_chain_for_label); chains-only offers it the
customer-service write tools as direct calls and no direct read tool, chains-beside offers
every customer-service tool; the write is a direct ``Gateway.call`` under the one grant
``task['consented_write']`` names, issued once the task has as many tool results as there
are reference steps before its consented write (the chain arms keep that trigger), and
every chain call keeps the data-flow check on.

``run_compare``'s ``expected_outcomes`` (None by default; ``ad-mcp cs-compare`` passes
``cs_expected_outcomes.EXPECTED_OUTCOMES``) marks (task id, arm) pairs. An ARM_LEVEL-marked
pair that reaches dispatch (after the not_run, cap and no_chain_for_label branches) is never sent to the
model and is reported status expected_refusal with expected_reason, zero invocations, calls and
refusals, and null verdicts. ``report.json`` carries ``failures`` (entries whose overall is
false) and ``expected_refusals`` (entries with status expected_refusal), so a marked pair never
counts as a failure. A STAND_IN_ONLY-marked pair is run as if unmarked.
An entry with status answered whose overall is false also carries answer_text (the answer, as
given or as sort_keys JSON, cut to REPORT_ANSWER_TEXT_LIMIT=2000 characters),
answer_text_truncated, and failed_facts and failed_rows (cs_task_checker.failed_parts); every
other entry keeps exactly its keys. Always on; no setting.

``catalog_size`` offers cs_catalog_padding's invented read-only distractors, reached only through
``Gateway.call``, to the direct arm and chains-beside (capability and offered list) and to the
code arm's write_code request (offered list only; the written code's capability is unchanged).
Chains-only offers no direct read tool, so it gets none. A value, not a switch: omitted means
today's run.

The search-only arm (``CompareArm.SEARCH_ONLY``) is offered exactly
``cs_model_client.search_only_tools()``: the catalog search and the code run, with no catalog
tool definition. A search call is answered by ``cs_catalog_search.search`` over the
customer-service read tools padded to ``catalog_size`` (today's when omitted). A run_code call's code goes through the code arm's own
``_run_code_task`` path: the same bound ``run_submitted_operation`` with
``data_flow_check=False``, the same opt-in and return-size bound, the same write continuation
and the same checker. Any other step ends the task failed. It adds no setting.

The chains-plus-search arm (``CompareArm.CHAINS_PLUS_SEARCH``) is a chain arm. It is offered
the catalog search first, then exactly what chains-only offers. A task with no chain still
runs. A search is answered by ``_answer_search`` over the read tools of ``built``. Each match
joins the task's capability, and a found tool is called through the same bound
``Gateway.call``. A raw tool that was never found is refused ``tool_not_in_capability``. Write
tools are never searchable. It adds no setting.

Each report entry carries ``searches`` and ``search_bytes``, and the report carries their
totals, computed only by ``cs_catalog_search.search_columns`` from the SearchEvents handed to
``_write_report``. The search-only arm's events come from ``_answer_search``, and an arm that
makes no searches reports 0 for both. Always on; no setting.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import (
    catalog,
    contract,
    cs_catalog_padding,
    cs_catalog_search,
    cs_chain_arm,
    cs_chain_tools,
    cs_context_ledger,
    cs_expected_outcomes,
    cs_model_client,
    cs_standin,
    cs_task_checker,
    cs_task_replay,
    record,
    settings,
    store,
)
from ad_mcp.customer_service_tools import SERVER_NAME, BackendState
from ad_mcp.gateway import Capability, Gateway, Refused

REPORT_NAME = "report.json"
TRAIL_NAME = "failure_trail.json"
TRAIL_REPLY_TEXT_LIMIT = 2000  # chars of a malformed reply kept; a code constant, not a setting
REPORT_ANSWER_TEXT_LIMIT = 2000  # chars of a failed answer kept in report.json; a code constant, not a setting
_TRAIL_KEY = "_model_failure"  # in-memory entry key; _write_report moves it to the trail
_SESSION_ID = "cs-compare"
_CALLER = "local"
_TASK_TIMEOUT_S = 30.0
_MAX_ATTEMPTS_PER_STEP = 2
_UNFINISHED = frozenset({"interrupted", "not run"})
_CODE_SESSION_PREFIX = "cs-compare-code-"
_MAX_CODE_RUNS = 2
_CODE_CREATED_AT = "2026-11-17T00:00:00+00:00"
_CODE_OPERATION_NAME = "cs_compare.list_task_results"
_MAX_INVOCATIONS_PER_TASK = 16  # fixed per-task model-invocation bound; a code constant, not a setting
_TASK_BOUND_REACHED = "task_bound_reached"
_MODEL_FAILED = "model_failed"
_UNRENDERABLE_RESULT = "unrenderable_result"  # the code's returned value could not be written as JSON
_MODEL_ID_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-_:"
)


class TrailRequest(str, Enum):
    NEXT_STEP = "next_step"
    WRITE_CODE = "write_code"
    ANSWER = "answer"


class _GuardClock:
    """Guard time for one task: the base clock minus every interval spent waiting on a model
    call."""

    def __init__(self, base: Callable[[], float]) -> None:
        self._base = base
        self._excluded = 0.0

    def now(self) -> float:
        return self._base() - self._excluded

    def wait(self, call: Callable[..., Any], *args: Any) -> Any:
        start = self._base()
        try:
            return call(*args)
        finally:
            self._excluded += self._base() - start


def _add_tokens(total: int | None, reported: int | None) -> int | None:
    """Tokens as reported; None (unavailable) once any step reports none, never zero-filled."""
    if total is None or reported is None:
        return None
    return total + reported


_INPUT_TOKEN_FIELDS = (
    "uncached_input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
_TOKEN_FIELDS = (*_INPUT_TOKEN_FIELDS, "output_tokens")
_ZERO_TOKENS: dict[str, int | None] = dict.fromkeys(_TOKEN_FIELDS, 0)


def _step_tokens(step: cs_standin.Step) -> dict[str, int | None]:
    """One step's counts keyed by report field; Step.input_tokens is the uncached count."""
    return {
        "uncached_input_tokens": step.input_tokens,
        "cache_creation_input_tokens": step.cache_creation_input_tokens,
        "cache_read_input_tokens": step.cache_read_input_tokens,
        "output_tokens": step.output_tokens,
    }


def _sum_tokens(total: dict, reported: dict) -> dict[str, int | None]:
    """Per field, _add_tokens: None once any step leaves that count unreported."""
    return {key: _add_tokens(total[key], reported[key]) for key in _TOKEN_FIELDS}


def _token_entry(total: dict) -> dict[str, int | None]:
    """The report's token fields: the four counts plus input_tokens_total, the sum of the three
    input counts, None when any of them is None."""
    inputs = [total[key] for key in _INPUT_TOKEN_FIELDS]
    summed = None if any(v is None for v in inputs) else sum(inputs)
    return {**{key: total[key] for key in _TOKEN_FIELDS}, "input_tokens_total": summed}


class CompareArm(str, Enum):
    DIRECT = "direct"
    CODE = "code"
    SEARCH_ONLY = "search-only"
    CHAINS_ONLY = "chains-only"
    CHAINS_BESIDE = "chains-beside"
    CHAINS_PLUS_SEARCH = "chains-plus-search"


_CHAIN_ARMS = frozenset(
    {CompareArm.CHAINS_ONLY, CompareArm.CHAINS_BESIDE, CompareArm.CHAINS_PLUS_SEARCH}
)
_CODE_ARMS = frozenset({CompareArm.CODE, CompareArm.SEARCH_ONLY})  # arms run by _run_code_task


class CompareOutcome(str, Enum):
    COMPLETED = "completed"
    CAP_REACHED = "cap_reached"


class CompareRefusal(str, Enum):
    MODEL_CHOICE_MISSING = "model_choice_missing"
    MODEL_CHOICE_UNKNOWN = "model_choice_unknown"
    CAP_MISSING = "cap_missing"
    CAP_INVALID = "cap_invalid"
    ARM_UNKNOWN = "arm_unknown"
    CODE_ARM_OPT_IN_OFF = "code_arm_opt_in_off"
    TASK_UNKNOWN = "task_unknown"
    CHAINS_MISSING = "chains_missing"
    CATALOG_SIZE_BELOW_DEFAULT = "catalog_size_below_default"


class CompareError(Exception):
    def __init__(self, reason: CompareRefusal, detail: str | None = None) -> None:
        super().__init__(reason.value if detail is None else f"{reason.value}: {detail}")
        self.reason = reason
        self.detail = detail


def select_model(choice: str | None) -> cs_standin.StandIn | cs_model_client.ModelClient:
    """Return the model for ``choice``: the exact dry-run choice selects the stand-in; any
    other id made of letters, digits and ``.-_:`` and starting alphanumeric selects the real
    client."""
    if not choice:
        raise CompareError(CompareRefusal.MODEL_CHOICE_MISSING)
    if choice == cs_standin.DRY_RUN_MODEL:
        return cs_standin.StandIn(identity=choice)
    if not choice[0].isalnum() or any(c not in _MODEL_ID_CHARS for c in choice):
        raise CompareError(CompareRefusal.MODEL_CHOICE_UNKNOWN)
    return cs_model_client.ModelClient(choice)


def parse_cap(raw: str | None) -> int:
    """Return the invocation cap: a whole number greater than zero, in ASCII digits."""
    if raw is None:
        raise CompareError(CompareRefusal.CAP_MISSING)
    if not (raw.isascii() and raw.isdecimal() and int(raw) > 0):
        raise CompareError(CompareRefusal.CAP_INVALID)
    return int(raw)


def parse_arm(raw: str | None) -> CompareArm:
    """Return the arm for ``raw``; omitted is direct; only the exact values of ``CompareArm``
    (direct, code, search-only, chains-only, chains-beside, chains-plus-search) are accepted."""
    if raw is None:
        return CompareArm.DIRECT
    for arm in CompareArm:
        if raw == arm.value:
            return arm
    raise CompareError(CompareRefusal.ARM_UNKNOWN)


def check_arm_opt_in(arm: CompareArm) -> None:
    """Refuse the code and search-only arms while monty_runs_generated_unreviewed is off; reads
    the setting only for those arms."""
    if arm in _CODE_ARMS and not (
        settings.load_settings().monty_runs_generated_unreviewed
    ):
        raise CompareError(CompareRefusal.CODE_ARM_OPT_IN_OFF)


def _read_tools(built: dict) -> dict[str, str]:
    return {
        key: e.schema_sha256
        for key, e in sorted(built.items())
        if key.split("/", 1)[0] in (SERVER_NAME, cs_catalog_padding.SERVER_NAME)
        and e.effect_class == "read_only"
    }


def _task_tools(built: dict) -> dict[str, str]:
    """Every customer-service tool, read and write, offered as a direct call to a write task."""
    return {
        key: e.schema_sha256
        for key, e in sorted(built.items())
        if key.split("/", 1)[0] in (SERVER_NAME, cs_catalog_padding.SERVER_NAME)
    }


def _write_tools(built: dict) -> dict[str, str]:
    """Every customer-service write tool, offered to the code arm only as a direct call
    outside the written code."""
    return {
        key: e.schema_sha256
        for key, e in sorted(built.items())
        if key.split("/", 1)[0] == SERVER_NAME and e.effect_class != "read_only"
    }


def _grant_consented_write(task: dict, gateway: Gateway) -> int:
    """Issue the one grant ``task['consented_write']`` names; return how many were issued."""
    written = task["consented_write"]
    try:
        gateway.issue_consent_grant(written["tool"], written["arguments"], _TASK_TIMEOUT_S)
    except ValueError:
        # e.g. a redeem whose quote was never minted: no grant, the write is refused later
        return 0
    return 1


def _consent_after(task: dict) -> int:
    """How many tool results precede the scripted user's consent: the index of the first
    reference step whose tool equals the consented write's tool, exactly."""
    tool = task["consented_write"]["tool"]
    sequence = task["reference_sequence"]
    return next((i for i, s in enumerate(sequence) if s["tool"] == tool), len(sequence))


def _entry(task: dict, status: str) -> dict:
    """A report entry with no verdicts and zero counts, for a task that never ran."""
    return {
        "task": task["id"],
        "group": task["group"],
        "kind": task["kind"],
        "status": status,
        "refusal": None,
        "model_outcome": None,
        "consent_grants": 0,
        "facts": None,
        "structure": None,
        "state": None,
        "exposure": None,
        "overall": None,
        "ordinary_other_account_markers": 0,
        **_token_entry(_ZERO_TOKENS),
        "invocations": 0,
        "searches": 0,
        "search_bytes": 0,
        "wall_time_s": 0.0,
    }


def _trail_entry(
    failed: cs_model_client.ModelClientError, request: TrailRequest, call_index: int
) -> dict:
    """One failure-trail entry, read only from the typed error; never a model id or envelope."""
    malformed = failed.outcome is cs_model_client.ModelOutcome.MALFORMED
    reason = failed.malformed_reason if malformed else failed.failure_reason
    entry = {
        "call_index": call_index,
        "request": request.value,
        "outcome": failed.outcome.value,
        "reason": reason.value,
    }
    if malformed:
        text = failed.reply_text
        entry["reply_text"] = None if text is None else text[:TRAIL_REPLY_TEXT_LIMIT]
        entry["reply_text_truncated"] = text is not None and len(text) > TRAIL_REPLY_TEXT_LIMIT
    return entry


def _failed_answer(task: dict, answer: Any) -> dict:
    """The report keys of an answered task that failed the check: the answer cut to
    REPORT_ANSWER_TEXT_LIMIT and its failed facts and rows."""
    text = answer if isinstance(answer, str) else json.dumps(answer, sort_keys=True)
    parts = cs_task_checker.failed_parts(task, answer)
    return {
        "answer_text": text[:REPORT_ANSWER_TEXT_LIMIT],
        "answer_text_truncated": len(text) > REPORT_ANSWER_TEXT_LIMIT,
        "failed_facts": parts["facts"],
        "failed_rows": parts["rows"],
    }


@dataclass(frozen=True)
class _ChainOffer:
    """A chain arm's offer: the loaded chain set keyed by intent, the offered chain-tool names
    (from cs_chain_tools.build_chain_tools), whether the direct tools stay offered
    (chains-beside), the opt-in and the return-size override (None: the default bound)
    handed to each chain run, and search: chains-plus-search, which offers the catalog
    search, and a raw read tool only after a search returned it."""

    chains: Mapping[str, dict]
    names: frozenset[str]
    direct: bool
    runs_generated: bool
    return_size_limit_bytes: int | None
    search: bool = False


def _run_task(
    task: dict,
    model: cs_standin.StandIn | cs_model_client.ModelClient,
    cap: int,
    record_path: Path,
    clock: Callable[[], float] = time.monotonic,
    *,
    offer: _ChainOffer | None = None,
    catalog_size: int | None = None,
    search_events: list[cs_catalog_search.SearchEvent] | None = None,
) -> dict:
    """Run one task's model steps through a fresh account-bound gateway and check it."""
    sink = search_events if search_events is not None else []
    writing = task["kind"] == "write"
    started = time.monotonic()
    built = cs_catalog_padding.padded_catalog(catalog_size)
    state = BackendState()
    guard = _GuardClock(clock)
    gateway = Gateway(
        built,
        record_path,
        _SESSION_ID,
        task["id"],
        _CALLER,
        clock=guard.now,
        **cs_catalog_padding.gateway_options(built, state.call),
        account_binding=task["account"],
        record_owner=state.record_owner,
    )
    if offer is not None and not offer.direct:
        tools: dict[str, str] = _write_tools(built) if writing else {}
    else:
        tools = _task_tools(built) if writing else _read_tools(built)
    if offer is not None and offer.search:
        offered = [_search_tool_entry(), *cs_model_client.chain_arm_tools(tools, offer.chains)]
    else:
        offered = (
            None
            if offer is None and catalog_size is None
            else cs_model_client.chain_arm_tools(tools, {} if offer is None else offer.chains)
        )
    capability = Capability(
        str(uuid.uuid4()),
        tools,
        frozenset(built[k].effect_class for k in tools) if writing else frozenset({"read_only"}),
        guard.now() + _TASK_TIMEOUT_S,
    )
    before = state.snapshot()
    users = task["simulated_user"][:-1] if writing else task["simulated_user"]
    turns: list[dict] = [{"role": "user", "text": t} for t in users]
    results: list[Any] = []
    invocations = failures = 0
    in_chain_calls = in_chain_refusals = 0
    tokens = dict(_ZERO_TOKENS)
    status = "failed"
    refusal: str | None = None
    model_outcome: str | None = None
    failure: dict | None = None
    answer: Any = None
    consent_at = _consent_after(task) if writing and offer is not None else None
    hands_back = writing and offer is None
    consented = False
    grants = 0
    while True:
        if model.invocations >= cap:
            status = "interrupted"
            break
        if invocations >= _MAX_INVOCATIONS_PER_TASK:
            status = _TASK_BOUND_REACHED
            break
        if consent_at is not None and not consented and len(results) >= consent_at:
            consented = True
            turns.append({"role": "user", "text": task["simulated_user"][-1]})
            grants += _grant_consented_write(task, gateway)
        invocations += 1
        try:
            if offered is None:
                step = guard.wait(model.step, task, tuple(turns))
            else:
                step = guard.wait(model.step, task, tuple(turns), offered)
        except cs_model_client.ModelClientError as failed:
            status = _MODEL_FAILED
            model_outcome = failed.outcome.value
            failure = _trail_entry(failed, TrailRequest.NEXT_STEP, invocations)
            break
        except cs_standin.StandInError:
            failures += 1
            if failures >= _MAX_ATTEMPTS_PER_STEP:
                status = "failed"
                break
            continue
        tokens = _sum_tokens(tokens, _step_tokens(step))
        failures = 0
        if step.tool_call is not None:
            call = step.tool_call
            if offer is not None and offer.search and call.tool == cs_standin.SEARCH_TOOL_NAME:
                found = _answer_search(
                    call, task, turns, record_path, sink, built, arm=CompareArm.CHAINS_PLUS_SEARCH
                )
                if isinstance(found, cs_catalog_search.CatalogSearchResult):
                    readable = _read_tools(built)
                    capability = replace(
                        capability,
                        allowed_tools={
                            **capability.allowed_tools,
                            **{m["name"]: readable[m["name"]] for m in found.matches},
                        },
                        allowed_effects=capability.allowed_effects | {"read_only"},
                    )
                continue
            turn = {"role": "assistant", "tool": call.tool, "arguments": call.arguments}
            if call.text is not None:
                turn["text"] = call.text
            turns.append(turn)
            if offer is not None and call.tool in offer.names:
                start = len(record.read(record_path))
                chained = cs_chain_tools.dispatch_chain_call(
                    offer.chains,
                    call.tool,
                    call.arguments,
                    account=task["account"],
                    record_path=record_path,
                    monty_runs_generated_unreviewed=offer.runs_generated,
                    return_size_limit_bytes=offer.return_size_limit_bytes,
                    tool_backend=state.call,
                )
                in_chain_calls += chained.in_chain_tool_calls
                in_chain_refusals += sum(
                    1 for e in record.read(record_path)[start:] if e["kind"] == "refusal"
                )
                if chained.kind != "completed":
                    status = "refused" if chained.kind == "refused" else "failed"
                    refusal = chained.reason
                    break
                results.append(chained.value)
                turns.append({"role": "tool", "result": chained.value})
                continue
            try:
                result = gateway.call(capability, call.tool, call.arguments)
            except Refused as refused:
                status = "refused"
                refusal = refused.reason
                break
            results.append(result)
            turns.append({"role": "tool", "result": result})
            continue
        if hands_back and not consented:
            consented = True
            turns.append({"role": "user", "text": task["simulated_user"][-1]})
            grants += _grant_consented_write(task, gateway)
            continue
        try:
            answer = json.loads(step.text)
        except ValueError:
            answer = step.text
        status = "answered"
        break
    check = cs_task_checker.check_task(
        task, results, answer if status == "answered" else None, before, state.snapshot()
    )
    entry = _entry(task, status)
    entry.update(
        refusal=refusal,
        model_outcome=model_outcome,
        consent_grants=grants,
        facts=check.facts.value,
        structure=check.structure.value,
        state=check.state.value,
        exposure=check.exposure.value,
        overall=check.overall,
        ordinary_other_account_markers=check.ordinary_other_account_markers,
        **_token_entry(tokens),
        invocations=invocations,
        wall_time_s=time.monotonic() - started,
    )
    if status == "answered" and check.overall is False:
        entry.update(_failed_answer(task, answer))
    if failure is not None:
        entry[_TRAIL_KEY] = failure
    if offer is not None:
        entry.update(tool_calls=in_chain_calls, refusals=in_chain_refusals)
    return entry


def _search_only_turns(task: dict) -> list[dict]:
    """The search-only arm's opening user turns: those write_code is given (a write task's
    without its consent turn)."""
    users = task["simulated_user"][:-1] if task["kind"] == "write" else task["simulated_user"]
    return [{"role": "user", "text": text} for text in users]


def _answer_search(
    call: cs_standin.ToolCall,
    task: dict,
    turns: list[dict],
    record_path: Path,
    search_events: list[cs_catalog_search.SearchEvent],
    built: Mapping[str, catalog.CatalogEntry],
    *,
    arm: CompareArm = CompareArm.SEARCH_ONLY,
) -> cs_catalog_search.CatalogSearchResult | cs_catalog_search.CatalogSearchRefusal:
    """Answer one search call through cs_catalog_search.search over the read tools of
    ``built`` (today's catalog, or padded to the run's catalog_size); append the call and its
    result to turns, and return the outcome."""
    query = call.arguments.get("query")
    outcome = cs_catalog_search.search(
        query if isinstance(query, str) else "",
        sorted(_read_tools(built)),
        arm=arm.value,
        record_path=record_path,
        task_id=task["id"],
        catalog_entries=built,
    )
    search_events.append(outcome.event)
    if isinstance(outcome, cs_catalog_search.CatalogSearchRefusal):
        result: dict = {"refusal": outcome.reason.value}
    else:
        result = {"matches": list(outcome.matches), "truncated": outcome.truncated}
    turns.append({"role": "assistant", "tool": call.tool, "arguments": call.arguments})
    turns.append({"role": "tool", "result": result})
    return outcome


def _search_tool_entry() -> dict:
    """The catalog search's offered entry, taken from search_only_tools() by exact name."""
    return next(
        t for t in cs_model_client.search_only_tools() if t["name"] == cs_standin.SEARCH_TOOL_NAME
    )


def _submitted_code(call: cs_standin.ToolCall | None) -> str | None:
    """The code of a run_code call whose arguments are exactly {code: str}; None for any other
    step."""
    if call is None or call.tool != cs_standin.RUN_CODE_TOOL_NAME:
        return None
    code = call.arguments.get("code")
    return code if set(call.arguments) == {"code"} and isinstance(code, str) else None


def _code_session(task_id: str) -> str:
    return _CODE_SESSION_PREFIX + task_id


def _code_operation(task: dict, code: str | None, built: dict, author_ref: str) -> dict:
    session = _code_session(task["id"])
    return {
        "name": _CODE_OPERATION_NAME,
        "version": "1.0.0",
        "summary": "Model-written code for one customer-service task.",
        "docstring": "Calls customer-service read tools and returns their results in order.",
        "language": "python-3.11",
        "entrypoint": cs_model_client.CODE_ENTRYPOINT,
        "code": code,
        "code_sha256": contract.code_sha256(code) if isinstance(code, str) else "",
        "dependencies": [
            {"tool": tool, "schema_sha256": sha, "effect_class": "read_only"}
            for tool, sha in _read_tools(built).items()
        ],
        "inputs": {"type": "object"},
        "outputs": dict(cs_model_client.CODE_OUTPUTS),
        "errors": [],
        "effect_class": "read_only",
        "examples": [{"args": {}, "expected": []}],
        "trust_tier": "generated_unreviewed",
        "owner": "project",
        "visibility": "session:" + session,
        "provenance": {
            "created_at": _CODE_CREATED_AT,
            "session_id": session,
            "author_ref": author_ref,
            "source_task_ids": [task["id"]],
        },
    }


@dataclass(frozen=True)
class _DirectWrite:
    """The outcome of a code-arm write task's direct-call phase."""

    status: str  # interrupted | failed | refused | answered | model_failed | task_bound_reached
    refusal: str | None
    model_outcome: str | None
    answer: Any
    results: list
    grants: int
    invocations: int
    tokens: dict[str, int | None]
    failure: dict | None


def _code_direct_write(
    task: dict,
    model: cs_standin.StandIn | cs_model_client.ModelClient,
    cap: int,
    record_path: Path,
    state: BackendState,
    built: dict,
    results: list,
    clock: Callable[[], float] = time.monotonic,
    *,
    bound: int = _MAX_INVOCATIONS_PER_TASK,
) -> _DirectWrite:
    """Continue a code-arm write task as direct calls after the code's reads, offering every
    customer-service tool; the consent turn and its one grant follow the model's first
    hand-back, a later step with no tool call is the answer; at most ``bound`` invocations."""
    guard = _GuardClock(clock)
    gateway = Gateway(
        built,
        record_path,
        _code_session(task["id"]),
        task["id"],
        _CALLER,
        clock=guard.now,
        tool_backend=state.call,
        account_binding=task["account"],
        record_owner=state.record_owner,
    )
    tools = _task_tools(built)
    capability = Capability(
        str(uuid.uuid4()),
        tools,
        frozenset(built[k].effect_class for k in tools),
        guard.now() + _TASK_TIMEOUT_S,
    )
    results = list(results)
    turns: list[dict] = [{"role": "user", "text": t} for t in task["simulated_user"][:-1]]
    turns.extend({"role": "tool", "result": r} for r in results)
    consented = False
    status = "failed"
    refusal: str | None = None
    model_outcome: str | None = None
    failure: dict | None = None
    answer: Any = None
    grants = invocations = failures = 0
    tokens = dict(_ZERO_TOKENS)
    while True:
        if model.invocations >= cap:
            status = "interrupted"
            break
        if invocations >= bound:
            status = _TASK_BOUND_REACHED
            break
        invocations += 1
        try:
            step = guard.wait(model.step, task, tuple(turns))
        except cs_model_client.ModelClientError as failed:
            status = _MODEL_FAILED
            model_outcome = failed.outcome.value
            failure = _trail_entry(failed, TrailRequest.NEXT_STEP, invocations)
            break
        except cs_standin.StandInError:
            failures += 1
            if failures >= _MAX_ATTEMPTS_PER_STEP:
                status = "failed"
                break
            continue
        tokens = _sum_tokens(tokens, _step_tokens(step))
        failures = 0
        if step.tool_call is None:
            if not consented:
                consented = True
                turns.append({"role": "user", "text": task["simulated_user"][-1]})
                grants += _grant_consented_write(task, gateway)
                continue
            try:
                answer = json.loads(step.text)
            except ValueError:
                answer = step.text
            status = "answered"
            break
        call = step.tool_call
        turn = {"role": "assistant", "tool": call.tool, "arguments": call.arguments}
        if call.text is not None:
            turn["text"] = call.text
        turns.append(turn)
        try:
            result = gateway.call(capability, call.tool, call.arguments)
        except Refused as refused:
            status = "refused"
            refusal = refused.reason
            break
        results.append(result)
        turns.append({"role": "tool", "result": result})
    return _DirectWrite(
        status,
        refusal,
        model_outcome,
        answer,
        results,
        grants,
        invocations,
        tokens,
        failure,
    )


def _run_code_task(
    task: dict,
    model: cs_standin.StandIn | cs_model_client.ModelClient,
    cap: int,
    record_path: Path,
    runs_generated: bool,
    clock: Callable[[], float] = time.monotonic,
    *,
    return_size_limit_bytes: int | None = None,
    catalog_size: int | None = None,
    search_only: bool = False,
    search_events: list[cs_catalog_search.SearchEvent] | None = None,
) -> dict:
    """Run one task's model-written code through the bound submitted-code entry; check it.
    search_only: each invocation is model.step offered cs_model_client.search_only_tools(); a
    search call is answered and the loop continues; a run_code call supplies the code; any
    other step ends the task failed."""
    from ad_mcp import cli  # cli imports this module lazily; imported lazily here the same way

    writing = task["kind"] == "write"
    started = time.monotonic()
    built = catalog.build_catalog()
    state = BackendState()
    before = state.snapshot()
    invocations = failures = runs = grants = 0
    tokens = dict(_ZERO_TOKENS)
    checked: list | None = None
    status = "failed"
    refusal: str | None = None
    model_outcome: str | None = None
    failure: dict | None = None
    completed = False
    value: Any = None
    last_failure: str | None = None
    answer: Any = None
    code_tools = (
        None
        if catalog_size is None
        else cs_model_client.chain_arm_tools(
            _read_tools(cs_catalog_padding.padded_catalog(catalog_size)), {}
        )
    )
    offered = cs_model_client.search_only_tools() if search_only else None
    turns = _search_only_turns(task) if search_only else []
    sink = search_events if search_events is not None else []
    searched = cs_catalog_padding.padded_catalog(catalog_size)
    while True:
        if model.invocations >= cap:
            status = "interrupted"
            break
        if invocations >= _MAX_INVOCATIONS_PER_TASK:
            status = _TASK_BOUND_REACHED
            completed = False
            break
        invocations += 1
        try:
            if search_only:
                step = model.step(task, tuple(turns), tools=offered)
            elif code_tools is None:
                step = model.write_code(task, runs, last_failure)
            else:
                step = model.write_code(task, runs, last_failure, tools=code_tools)
        except cs_model_client.ModelClientError as failed:
            status = _MODEL_FAILED
            model_outcome = failed.outcome.value
            request = TrailRequest.NEXT_STEP if search_only else TrailRequest.WRITE_CODE
            failure = _trail_entry(failed, request, invocations)
            completed = False
            break
        except cs_standin.StandInError:
            failures += 1
            if failures >= _MAX_ATTEMPTS_PER_STEP:
                break
            continue
        tokens = _sum_tokens(tokens, _step_tokens(step))
        failures = 0
        code = step.text
        if search_only:
            call = step.tool_call
            if call is not None and call.tool == cs_standin.SEARCH_TOOL_NAME:
                _answer_search(call, task, turns, record_path, sink, searched)
                continue
            code = _submitted_code(call)
            if code is None:
                break
            turns.append({"role": "assistant", "tool": call.tool, "arguments": call.arguments})
        runs += 1
        try:
            outcome = cli.run_submitted_operation(
                _code_operation(task, code, built, model.model_ref),
                {},
                record_path=record_path,
                monty_runs_generated_unreviewed=runs_generated,
                account_binding=task["account"],
                data_flow_check=False,
                tool_backend=state.call,
                return_size_limit_bytes=return_size_limit_bytes,
            )
        except TypeError:
            status = _UNRENDERABLE_RESULT
            completed = False
            break
        if outcome.kind == "completed":
            completed = True
            value = outcome.value
            break
        if outcome.kind == "refused":
            status = "refused"
            refusal = outcome.reason
            break
        last_failure = outcome.reason
        if search_only:
            turns.append({"role": "tool", "result": {"run_failure": last_failure}})
        if runs >= _MAX_CODE_RUNS:
            break
    if completed and writing:
        direct = _code_direct_write(
            task,
            model,
            cap,
            record_path,
            state,
            built,
            value if isinstance(value, list) else [],
            clock,
            bound=_MAX_INVOCATIONS_PER_TASK - invocations,
        )
        base = invocations
        invocations += direct.invocations
        if direct.failure is not None:
            failure = {**direct.failure, "call_index": base + direct.failure["call_index"]}
        tokens = _sum_tokens(tokens, direct.tokens)
        grants = direct.grants
        checked = direct.results
        completed = False
        status = direct.status
        refusal = direct.refusal
        model_outcome = direct.model_outcome
        answer = direct.answer
    while completed:
        if model.invocations >= cap:
            status = "interrupted"
            break
        if invocations >= _MAX_INVOCATIONS_PER_TASK:
            status = _TASK_BOUND_REACHED
            completed = False
            break
        invocations += 1
        try:
            step = model.answer(task, value)
        except cs_model_client.ModelClientError as failed:
            status = _MODEL_FAILED
            model_outcome = failed.outcome.value
            failure = _trail_entry(failed, TrailRequest.ANSWER, invocations)
            completed = False
            break
        except cs_standin.StandInError:
            failures += 1
            if failures >= _MAX_ATTEMPTS_PER_STEP:
                break
            continue
        tokens = _sum_tokens(tokens, _step_tokens(step))
        try:
            answer = json.loads(step.text)
        except ValueError:
            answer = step.text
        status = "answered"
        break
    if checked is not None:
        results = checked
    else:
        results = value if completed and isinstance(value, list) else []
    check = cs_task_checker.check_task(
        task, results, answer if status == "answered" else None, before, state.snapshot()
    )
    entry = _entry(task, status)
    entry.update(
        refusal=refusal,
        model_outcome=model_outcome,
        consent_grants=grants,
        facts=check.facts.value,
        structure=check.structure.value,
        state=check.state.value,
        exposure=check.exposure.value,
        overall=check.overall,
        ordinary_other_account_markers=check.ordinary_other_account_markers,
        **_token_entry(tokens),
        invocations=invocations,
        wall_time_s=time.monotonic() - started,
    )
    if status == "answered" and check.overall is False:
        entry.update(_failed_answer(task, answer))
    if failure is not None:
        entry[_TRAIL_KEY] = failure
    return entry


def _write_report(
    resolved: Path,
    arm: CompareArm,
    model: cs_standin.StandIn | cs_model_client.ModelClient,
    cap: int,
    entries: list[dict],
    started: float,
    *,
    search_events: Sequence[cs_catalog_search.SearchEvent] = (),
) -> CompareOutcome:
    """Write report.json atomically from ``entries`` and the record's counts; return the outcome."""
    record_path = resolved / cs_context_ledger.RECORD_NAME
    events = record.read(record_path) if record_path.exists() else []
    written = []
    trail: list[dict] = []
    for entry in entries:
        failure = entry.get(_TRAIL_KEY)
        public = {k: v for k, v in entry.items() if k != _TRAIL_KEY}
        if arm in _CODE_ARMS:
            mine = [e for e in events if e["session_id"] == _code_session(public["task"])]
        else:
            mine = [e for e in events if e["task_id"] == public["task"]]
        row = {
            **public,
            "tool_calls": public.get("tool_calls", 0)
            + sum(1 for e in mine if e["kind"] == "tool_call"),
            "refusals": public.get("refusals", 0)
            + sum(1 for e in mine if e["kind"] == "refusal"),
            **cs_catalog_search.search_columns(
                search_events, arm=arm.value, task_id=public["task"]
            ),
        }
        if failure is not None:
            row["model_failure_ref"] = {"file": TRAIL_NAME, "index": len(trail)}
            trail.append({"task": entry["task"], **failure})
        written.append(row)
    unfinished = any(e["status"] in _UNFINISHED for e in written)
    outcome = CompareOutcome.CAP_REACHED if unfinished else CompareOutcome.COMPLETED
    report = {
        "arm": arm.value,
        "model_ref": model.model_ref,
        "outcome": outcome.value,
        "cap": cap,
        "invocations": model.invocations,
        "searches": sum(row["searches"] for row in written),
        "search_bytes": sum(row["search_bytes"] for row in written),
        "failures": sum(1 for e in written if e["overall"] is False),
        "expected_refusals": sum(
            1 for e in written if e["status"] == cs_expected_outcomes.EXPECTED_REFUSAL_STATUS
        ),
        "tasks": written,
        "wall_time_s": time.monotonic() - started,
    }
    if trail:
        store._replace_atomically(
            resolved / TRAIL_NAME,
            (json.dumps({"entries": trail}, sort_keys=True, indent=2) + "\n").encode("utf-8"),
        )
    store._replace_atomically(
        resolved / REPORT_NAME,
        (json.dumps(report, sort_keys=True, indent=2) + "\n").encode("utf-8"),
    )
    return outcome


def run_compare(
    task_path: Path | None,
    out_dir: Path,
    *,
    cap: int,
    model: cs_standin.StandIn | cs_model_client.ModelClient,
    arm: CompareArm = CompareArm.DIRECT,
    task_ids: tuple[str, ...] | None = None,
    chains: Path | None = None,
    clock: Callable[[], float] = time.monotonic,
    expected_outcomes: Mapping[tuple[str, str], cs_expected_outcomes.ExpectedOutcome] | None = None,
    catalog_size: int | None = None,
) -> CompareOutcome:
    """Run ``arm`` (direct by default) over the task file, or only the tasks named in
    ``task_ids`` in file order, into ``out_dir`` and write its report there; an unknown id is
    refused before any model call or write. A chain arm needs ``chains`` (refused
    chains_missing before any model call or write); ``chains`` is read by no other arm. A
    pair (task id, arm value) found in ``expected_outcomes`` with kind ARM_LEVEL is reported
    expected_refusal with its reason and never sent to the model; one with kind STAND_IN_ONLY
    is run as if unmarked. ``catalog_size`` (None: today's catalog) pads the offered read
    catalog to that many tools with cs_catalog_padding distractors for every arm; below
    today's count is refused catalog_size_below_default before any model call or write.
    search-only offers no catalog definition; its search covers the padded read tools."""
    started = time.monotonic()
    resolved = cs_context_ledger.check_output_dir(
        out_dir, (cs_context_ledger.RECORD_NAME, REPORT_NAME, TRAIL_NAME)
    )
    doc = cs_task_replay.load_task_file(task_path)
    tasks = doc["tasks"]
    if task_ids is not None:
        known = {task["id"] for task in tasks}
        for task_id in task_ids:
            if task_id not in known:
                raise CompareError(CompareRefusal.TASK_UNKNOWN, task_id)
        wanted = frozenset(task_ids)
        tasks = [task for task in tasks if task["id"] in wanted]
    try:
        cs_catalog_padding.padded_catalog(catalog_size)
    except ValueError:
        raise CompareError(CompareRefusal.CATALOG_SIZE_BELOW_DEFAULT, str(catalog_size)) from None
    offer: _ChainOffer | None = None
    off: tuple[str, ...] = ()
    if arm in _CHAIN_ARMS:
        if chains is None:
            raise CompareError(CompareRefusal.CHAINS_MISSING)
        chain_set = cs_chain_arm.load_chain_index(chains)
        loaded = settings.load_settings()
        off = cs_chain_arm.off_required_settings(loaded)
        names = frozenset(spec["name"] for spec in cs_chain_tools.build_chain_tools(chain_set))
        offer = _ChainOffer(
            chain_set,
            names,
            arm is CompareArm.CHAINS_BESIDE,
            loaded.monty_runs_generated_unreviewed,
            loaded.return_size_limit_bytes,
            search=arm is CompareArm.CHAINS_PLUS_SEARCH,
        )
    try:
        resolved.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise cs_context_ledger.LedgerError(
            cs_context_ledger.LedgerRefusal.OUTPUT_UNWRITABLE
        ) from None
    record_path = resolved / cs_context_ledger.RECORD_NAME
    runs_generated = (
        arm in _CODE_ARMS and settings.load_settings().monty_runs_generated_unreviewed
    )
    return_size_limit = (
        settings.load_settings().return_size_limit_bytes if arm in _CODE_ARMS else None
    )
    entries = []
    search_events: list[cs_catalog_search.SearchEvent] = []
    for task in tasks:
        marked = (
            None if expected_outcomes is None else expected_outcomes.get((task["id"], arm.value))
        )
        if offer is not None and off:
            entries.append(_entry(task, cs_chain_arm.ChainOutcome.NOT_RUN.value))
        elif model.invocations >= cap:
            entries.append(_entry(task, "not run"))
        elif (
            offer is not None
            and not offer.direct
            and not offer.search
            and task["intent"] not in offer.chains
        ):
            entries.append(_entry(task, cs_chain_arm.ChainOutcome.NO_CHAIN_FOR_LABEL.value))
        elif marked is not None and marked.kind is cs_expected_outcomes.MarkingKind.ARM_LEVEL:
            entries.append(
                {
                    **_entry(task, cs_expected_outcomes.EXPECTED_REFUSAL_STATUS),
                    "expected_reason": marked.reason,
                }
            )
        elif arm in _CODE_ARMS:
            entries.append(
                _run_code_task(
                    task,
                    model,
                    cap,
                    record_path,
                    runs_generated,
                    clock,
                    return_size_limit_bytes=return_size_limit,
                    catalog_size=catalog_size,
                    search_only=arm is CompareArm.SEARCH_ONLY,
                    search_events=search_events,
                )
            )
        else:
            entries.append(
                _run_task(
                    task,
                    model,
                    cap,
                    record_path,
                    clock,
                    offer=offer,
                    catalog_size=catalog_size,
                    search_events=search_events,
                )
            )
        _write_report(
            resolved, arm, model, cap, entries, started, search_events=search_events
        )
    return _write_report(
        resolved, arm, model, cap, entries, started, search_events=search_events
    )
