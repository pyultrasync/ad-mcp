"""A deterministic, offline, scripted stand-in model for the customer-service comparison.

It calls no model and no network, and reads no setting or environment. By default it
emits a task's reference sequence one tool call per step, then the task's reference
answer as JSON text. On a write task, at the first reference step whose tool is the
consented write's and while the turns hold fewer user turns than ``task['simulated_user']``,
it first hands the turn back with ``HAND_BACK_TEXT``. A per-task script overrides that
default: each entry is a tool call, an answer text, or None for a failed step. A per-task
chain call, when given, is emitted first and the answer is the facts of the last tool result.

Turns, as the harness builds them, are ``{"role": "user", "text": str}``,
``{"role": "assistant", "tool": str, "arguments": dict}`` and
``{"role": "tool", "result": Any}``. An assistant turn also carries ``text`` when the
call has text.

For the code arm, ``write_code`` returns code (as ``Step.text``) that calls the task's
reference sequence (for a write task, only the reference steps before its consented
write's tool) in order and returns the list of results; a per-task ``codes`` script
overrides it (an entry is code text or None for a failed step). ``answer`` returns the
reference answer for a run's returned value. Both count as invocations.

For the search-only arm, ``step`` offered exactly ``SEARCH_ONLY_OFFER`` (by name, in order)
searches once with the user turns' text, then, after any tool result, calls ``run_code`` with
the same reference code ``write_code`` returns.

For chains-plus-search (an offer whose first name is ``SEARCH_TOOL_NAME`` and which holds no
``RUN_CODE_TOOL_NAME``), before each reference step whose tool is not offered by name, the
stand-in searches once with that tool's bare name, its underscores turned to spaces, and then
calls the tool. Search results are left out of the results it replays and answers from.

The identity given to the stand-in is kept private and never returned or written; the
harness writes only the opaque ``MODEL_REF``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ad_mcp import cs_task_checker

DRY_RUN_MODEL = "dry-run"
MODEL_REF = "model-ref-standin"
STEP_INPUT_TOKENS = 100
STEP_OUTPUT_TOKENS = 10
HAND_BACK_TEXT = "Waiting for the customer's go-ahead."
SEARCH_TOOL_NAME = "search_catalog"
RUN_CODE_TOOL_NAME = "run_code"
SEARCH_ONLY_OFFER = (SEARCH_TOOL_NAME, RUN_CODE_TOOL_NAME)  # the search-only arm's offered names, in order


def _searches_beside_chains(tools: list[dict] | None) -> bool:
    """Whether ``tools`` is the chains-plus-search offer: the search first, no code run."""
    return (
        tools is not None
        and bool(tools)
        and tools[0]["name"] == SEARCH_TOOL_NAME
        and all(t["name"] != RUN_CODE_TOOL_NAME for t in tools)
    )


def _split_search_turns(turns: Sequence[dict]) -> tuple[list, bool]:
    """The tool results not answering a search, in order, and whether the last assistant
    turn called the search."""
    results: list = []
    last_tool: str | None = None
    for turn in turns:
        if turn["role"] == "assistant":
            last_tool = turn.get("tool")
        elif turn["role"] == "tool" and last_tool != SEARCH_TOOL_NAME:
            results.append(turn["result"])
    return results, last_tool == SEARCH_TOOL_NAME


@dataclass(frozen=True)
class ToolCall:
    """One tool call; ``text`` is free text sent with it, which the harness only passes on and never reads."""

    tool: str
    arguments: dict
    text: str | None = None


@dataclass(frozen=True)
class Step:
    """One model step; exactly one of ``tool_call`` and ``text`` is not None. ``input_tokens``
    is the uncached input count; the two cache counts default to 0 (the stand-in has no
    cache). None means the count was not reported."""

    tool_call: ToolCall | None
    text: str | None
    input_tokens: int | None
    output_tokens: int | None
    cache_creation_input_tokens: int | None = 0
    cache_read_input_tokens: int | None = 0


class StandInError(Exception):
    """A failed step."""


def _reference_code(task: dict) -> str:
    """Code calling the task's reference sequence in order (a write task's only up to its
    consented write's tool) and returning the list of results."""
    sequence = task["reference_sequence"]
    if task["kind"] == "write":
        tool = task["consented_write"]["tool"]
        end = next((k for k, s in enumerate(sequence) if s["tool"] == tool), len(sequence))
        sequence = sequence[:end]
    lines = ["def run(tools, args):", "    results = []"]
    for call in sequence:
        lines.append(
            f"    results.append(tools.call({call['tool']!r}, {call['arguments']!r}))"
        )
    lines.append("    return results")
    return "\n".join(lines) + "\n"


class StandIn:
    def __init__(
        self,
        identity: str,
        scripts: Mapping[str, Sequence[ToolCall | str | None]] | None = None,
        codes: Mapping[str, Sequence[str | None]] | None = None,
        *,
        chain_calls: Mapping[str, ToolCall] | None = None,
    ) -> None:
        self._identity = identity
        self._scripts = dict(scripts or {})
        self.model_ref = MODEL_REF
        self.invocations = 0
        self._positions: dict[str, int] = {}
        self._codes = dict(codes or {})
        self._code_positions: dict[str, int] = {}
        self._chain_calls = dict(chain_calls or {})

    def step(
        self, task: dict, turns: tuple[dict, ...], tools: list[dict] | None = None
    ) -> Step:
        """Return the next step for ``task`` given the turns so far; a failure counts.
        ``tools`` is ignored, except that an offer whose names equal SEARCH_ONLY_OFFER, in
        order, selects the search-only protocol: one search with the user turns' text, then
        run_code with the reference code after any tool result."""
        self.invocations += 1
        task_id = task["id"]
        if task_id in self._scripts:
            script = self._scripts[task_id]
            pos = self._positions.get(task_id, 0)
            self._positions[task_id] = pos + 1
            if pos >= len(script) or script[pos] is None:
                raise StandInError(task_id)
            entry = script[pos]
            if isinstance(entry, ToolCall):
                return Step(entry, None, STEP_INPUT_TOKENS, STEP_OUTPUT_TOKENS)
            return Step(None, entry, STEP_INPUT_TOKENS, STEP_OUTPUT_TOKENS)
        if tools is not None and tuple(t["name"] for t in tools) == SEARCH_ONLY_OFFER:
            if not any(t["role"] == "tool" for t in turns):
                query = " ".join(t["text"] for t in turns if t["role"] == "user")
                call = ToolCall(SEARCH_TOOL_NAME, {"query": query})
            else:
                call = ToolCall(RUN_CODE_TOOL_NAME, {"code": _reference_code(task)})
            return Step(call, None, STEP_INPUT_TOKENS, STEP_OUTPUT_TOKENS)
        results = [t["result"] for t in turns if t["role"] == "tool"]
        if task_id in self._chain_calls:
            if not results:
                return Step(self._chain_calls[task_id], None, STEP_INPUT_TOKENS, STEP_OUTPUT_TOKENS)
            last = results[-1]
            facts = last.get("facts") if isinstance(last, dict) else None
            text = json.dumps({"facts": facts}, sort_keys=True)
            return Step(None, text, STEP_INPUT_TOKENS, STEP_OUTPUT_TOKENS)
        sequence = task["reference_sequence"]
        searching = _searches_beside_chains(tools)
        just_searched = False
        if searching:
            results, just_searched = _split_search_turns(turns)
        k = len(results)
        if task["kind"] == "write":
            tool = task["consented_write"]["tool"]
            at = next((i for i, s in enumerate(sequence) if s["tool"] == tool), len(sequence))
            users = sum(1 for t in turns if t["role"] == "user")
            if k == at and users < len(task["simulated_user"]):
                return Step(None, HAND_BACK_TEXT, STEP_INPUT_TOKENS, STEP_OUTPUT_TOKENS)
        if k < len(sequence):
            tool = sequence[k]["tool"]
            if searching and not just_searched and tool not in {t["name"] for t in tools}:
                query = tool.split("/", 1)[1].replace("_", " ")
                return Step(
                    ToolCall(SEARCH_TOOL_NAME, {"query": query}),
                    None,
                    STEP_INPUT_TOKENS,
                    STEP_OUTPUT_TOKENS,
                )
            call = ToolCall(sequence[k]["tool"], sequence[k]["arguments"])
            return Step(call, None, STEP_INPUT_TOKENS, STEP_OUTPUT_TOKENS)
        answer = cs_task_checker.reference_answer(task, results)
        return Step(None, json.dumps(answer, sort_keys=True), STEP_INPUT_TOKENS, STEP_OUTPUT_TOKENS)

    def write_code(
        self,
        task: dict,
        failed_runs: int,
        failure: str | None = None,
        tools: list[dict] | None = None,
    ) -> Step:
        """Return code for ``task`` as ``Step.text``; a failure counts.

        ``failure`` and ``tools`` are accepted for interface parity and ignored.
        """
        self.invocations += 1
        task_id = task["id"]
        if task_id in self._codes:
            script = self._codes[task_id]
            pos = self._code_positions.get(task_id, 0)
            self._code_positions[task_id] = pos + 1
            if pos >= len(script) or script[pos] is None:
                raise StandInError(task_id)
            return Step(None, script[pos], STEP_INPUT_TOKENS, STEP_OUTPUT_TOKENS)
        return Step(None, _reference_code(task), STEP_INPUT_TOKENS, STEP_OUTPUT_TOKENS)

    def answer(self, task: dict, value: object) -> Step:
        """Return the reference answer for a run's returned value; it counts."""
        self.invocations += 1
        results = list(value) if isinstance(value, list) else []
        answer = cs_task_checker.reference_answer(task, results)
        return Step(None, json.dumps(answer, sort_keys=True), STEP_INPUT_TOKENS, STEP_OUTPUT_TOKENS)
