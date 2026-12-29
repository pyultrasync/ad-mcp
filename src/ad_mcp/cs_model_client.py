"""A real model client for the customer-service comparison, over the local ``claude`` command.

Each call runs the local ``claude`` command once: non-interactive, with no tools, no user
instructions, skills or tool servers, and with the model id the caller chose. This module
reads no key, token, env file, setting or environment; authentication is the command's own.
The model id is kept private and never returned or written; the harness writes only the
opaque ``MODEL_REF``.

The request sent to the model carries the user turns, the offered tool schemas, the tool
results so far, each labelled with the call that produced it (null when the code path cannot
tell), the task's output contract (fact names and types, and row names when count facts
exist; never a value), and the customer's stated identifiers; a write_code request also
carries the executor's calling convention and limits, and the last failed run's typed
reason; nothing else from the task goes in. A reply is classified by exact key
and type checks only, and every failure is one typed ``ModelOutcome``, checked in this fixed
order: timed out, transport failed, multi request, refused, malformed.
Before parsing, the reply text loses surrounding whitespace and, when it is exactly one ``` or
```json fence, that fence (``_unfenced``); anything else is parsed as is.

A malformed reply also carries one ``MalformedReason`` (``ModelClientError.malformed_reason``)
and the model's reply text (``ModelClientError.reply_text``), the ``result`` string as received.
Both stay in memory in this module: ``str()`` of the error is unchanged and this module writes
neither; cs_compare writes the reason and the reply text, cut to cs_compare.TRAIL_REPLY_TEXT_LIMIT
characters, only to its failure trail. A failure other than malformed carries one FailureReason
(``ModelClientError.failure_reason``) and no reply text. Every near-valid shape is rejected, so
the prompt is unchanged. Any request: a
result that is not text -> reply_not_text (reply_text None); text that is not JSON after
``_unfenced``, which covers prose around JSON, two objects and a bad fence -> not_json; JSON that
is not an object, such as a list or a bare scalar -> not_object. next_step: a tool call with an
extra key -> unexpected_keys; a tool call with no arguments key -> missing_keys; an answer with
an extra key -> unexpected_keys; an answer together with a tool call -> answer_with_tool_call;
the answer value sent bare (keys exactly {facts} or {facts, rows}) -> bare_answer; tool not a
string or arguments not an object -> wrong_value_type. write_code: code with an extra key ->
unexpected_keys; {} -> missing_keys; code not a string -> wrong_value_type; answer instead of
code -> unexpected_keys; answer with a tool call -> answer_with_tool_call; bare answer ->
bare_answer. answer: an extra key -> unexpected_keys; together with a tool call ->
answer_with_tool_call; bare answer -> bare_answer; {} -> missing_keys; a tool call instead ->
unexpected_keys.

Token counts are read only from the reply's top-level usage keys input_tokens (uncached),
cache_creation_input_tokens, cache_read_input_tokens and output_tokens; a count not reported as
an int is None, never 0.

``_run_transport`` is the single seam to the command; it is the only subprocess use here.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable, Mapping
from enum import Enum

from ad_mcp import catalog, cs_chain_tools, cs_standin, cs_task_checker, monty_executor
from ad_mcp.customer_service_tools import SERVER_NAME

MODEL_REF = "model-ref-claude-cli"
_EXECUTABLE = "claude"
_TRANSPORT_TIMEOUT_S = 120.0  # a code constant, not a setting
CODE_ENTRYPOINT = "run"  # cs_compare._code_operation reads this
CODE_OUTPUTS = {"type": "array"}  # cs_compare._code_operation reads this
_FACT_TYPES = {str: "string", int: "integer"}  # the task schema allows only string or integer fact values
_SYSTEM_PROMPT = (
    "You are completing one customer-service request. The user message is one JSON object "
    "with the keys request, output_contract, customer_stated_identifiers, user_turns, tools "
    'and tool_results, plus code_instructions, failed_runs and previous_run_failure when '
    'request is "write_code". customer_stated_identifiers are the identifiers the customer '
    "stated up front, including their account id; use them as given. Each tool_results "
    'entry is {"call": {"tool": <name>, "arguments": {...}} or null, "result": <value>}. '
    "Reply with exactly one JSON object and nothing else: no prose and no code fences. "
    'When request is "next_step": reply {"tool": <the name of one offered tool>, '
    '"arguments": {...}} to call that tool, or {"answer": <value>} to finish. '
    'When request is "write_code": reply {"code": <python source>} following '
    'code_instructions. When request is "answer": reply {"answer": <value>} computed from '
    "tool_results. Every answer value takes the shape output_contract states."
)


class ModelOutcome(str, Enum):
    MALFORMED = "malformed"
    REFUSED = "refused"
    TIMED_OUT = "timed_out"
    TRANSPORT_FAILED = "transport_failed"
    MULTI_REQUEST = "multi_request"


class MalformedReason(str, Enum):
    REPLY_NOT_TEXT = "reply_not_text"
    NOT_JSON = "not_json"
    NOT_OBJECT = "not_object"
    UNEXPECTED_KEYS = "unexpected_keys"
    MISSING_KEYS = "missing_keys"
    WRONG_VALUE_TYPE = "wrong_value_type"
    ANSWER_WITH_TOOL_CALL = "answer_with_tool_call"
    BARE_ANSWER = "bare_answer"


class FailureReason(str, Enum):
    """The typed reason for a failure other than malformed."""

    TIMEOUT_EXPIRED = "timeout_expired"
    COMMAND_OS_ERROR = "command_os_error"
    STDOUT_NOT_JSON = "stdout_not_json"
    ENVELOPE_NOT_OBJECT = "envelope_not_object"
    NONZERO_EXIT = "nonzero_exit"
    ENVELOPE_NOT_SUCCESS = "envelope_not_success"
    TURNS_NOT_ONE = "turns_not_one"
    ITERATIONS_OVER_ONE = "iterations_over_one"
    STOP_REASON_REFUSAL = "stop_reason_refusal"


class ModelClientError(Exception):
    """A failed model call, with its typed outcome; a malformed one also carries its typed
    reason and the model's reply text (None when there was none), in memory only. A failure
    other than malformed carries its typed failure_reason instead."""

    def __init__(
        self,
        outcome: ModelOutcome,
        malformed_reason: MalformedReason | None = None,
        reply_text: str | None = None,
        failure_reason: FailureReason | None = None,
    ) -> None:
        super().__init__(outcome.value)
        self.outcome = outcome
        self.malformed_reason = malformed_reason
        self.reply_text = reply_text
        self.failure_reason = failure_reason


def _run_transport(argv: list[str], prompt: str, timeout_s: float) -> tuple[int, str]:
    """The single seam: run the command once with ``prompt`` on stdin."""
    completed = subprocess.run(
        argv, input=prompt, capture_output=True, text=True, timeout=timeout_s, check=False
    )
    return (completed.returncode, completed.stdout)


def _argv(model_id: str) -> list[str]:
    """The command line, pinned to ``claude --help`` 2.1.325: ``--tools ''`` disables every
    tool, and ``--safe-mode`` disables CONTRIBUTING.md, skills, plugins, hooks and tool servers
    while authentication and model selection work normally."""
    return [
        _EXECUTABLE,
        "--print",
        "--output-format",
        "json",
        "--model",
        model_id,
        "--tools",
        "",
        "--safe-mode",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--system-prompt",
        _SYSTEM_PROMPT,
    ]


def _direct_entry(key: str) -> dict:
    """One customer-service tool's offered entry: name, description and input schema."""
    definition = catalog.tool_definition(key)
    return {
        "name": key,
        "description": definition["description"],
        "input_schema": definition["inputSchema"],
    }


def _offered_tools(writing: bool) -> list[dict]:
    """The customer-service tools offered to the model: read tools, plus write tools when
    ``writing``."""
    tools = []
    for key, entry in sorted(catalog.build_catalog().items()):
        if key.split("/", 1)[0] != SERVER_NAME:
            continue
        if not (writing or entry.effect_class == "read_only"):
            continue
        tools.append(_direct_entry(key))
    return tools


def chain_arm_tools(direct: Iterable[str], chains: Mapping[str, dict]) -> list[dict]:
    """A chain arm's offered tool list, the same for every task of a kind: one entry per
    direct tool key in sorted order, then one per chain in cs_chain_tools.build_chain_tools
    order. A chain entry holds exactly name, description (the chain's summary), input_schema
    (its inputs) and, when the chain's outputs is an object, output_schema; no other chain
    field is read."""
    entries = [_direct_entry(key) for key in sorted(direct)]
    specs = cs_chain_tools.build_chain_tools(chains)
    by_name = {doc["name"]: doc for doc in chains.values()}
    for spec in specs:
        entry = {
            "name": spec["name"],
            "description": spec["description"],
            "input_schema": spec["inputSchema"],
        }
        outputs = by_name[spec["name"]].get("outputs")
        if isinstance(outputs, dict):
            entry["output_schema"] = outputs
        entries.append(entry)
    return entries


def search_only_tools() -> list[dict]:
    """The search-only arm's offered list, the same for every task: exactly the catalog search
    and the code run, in that order, and no catalog tool definition."""
    return [
        {
            "name": cs_standin.SEARCH_TOOL_NAME,
            "description": "Search the customer-service read tools by the words of a query; "
            "returns the best matches (name, summary, effect_class, input_schema) and whether "
            "more were cut.",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
        },
        {
            "name": cs_standin.RUN_CODE_TOOL_NAME,
            "description": "Submit code; it runs once against the customer-service read tools. "
            + _code_instructions(),
            "input_schema": {
                "type": "object",
                "properties": {"code": {"type": "string"}},
                "required": ["code"],
                "additionalProperties": False,
            },
        },
    ]


def render_output_contract(task: dict) -> str:
    """The one shared output-contract text: fact names and types, and row names when count
    facts exist. It reads no value, derivation field, reference sequence, consented write,
    expected state or intent."""
    facts = [(f["name"], _FACT_TYPES[type(f["value"])]) for f in task["required_facts"]]
    counts = [f["name"] for f in cs_task_checker._count_facts(task)]
    shape = '{"facts": {<fact name>: <value>, ...}'
    if counts:
        shape += ', "rows": {<count fact name>: [<row id>, ...]} (optional)'
    lines = [shape + "}", "facts: " + ", ".join(f"{name} ({kind})" for name, kind in facts)]
    if counts:
        lines.append(
            "rows (optional): " + ", ".join(f"{name} (list of string row ids)" for name in counts)
        )
    return "\n".join(lines)


def _labelled_results(turns: tuple[dict, ...]) -> list[dict]:
    """Each tool result labelled with the assistant call just before it, or None when no
    call precedes it."""
    labelled: list[dict] = []
    call: dict | None = None
    for t in turns:
        if t["role"] == "assistant":
            call = {"tool": t["tool"], "arguments": t["arguments"]}
        elif t["role"] == "tool":
            labelled.append({"call": call, "result": t["result"]})
            call = None
    return labelled


def _code_instructions() -> str:
    """The executor's calling convention and limits, read from its constants at call time."""
    from ad_mcp import cli  # lazy, as cs_compare imports cli

    return (
        f"Define {CODE_ENTRYPOINT}(tools, args). It runs in the Monty interpreter as "
        f"{CODE_ENTRYPOINT}(_Tools(), args) with args an empty dict, where _Tools is exactly "
        f"the following:\n{monty_executor._PRELUDE}\n"
        "Call tools only through that method. Return a JSON list, a value matching "
        f"{json.dumps(CODE_OUTPUTS, sort_keys=True)}, holding the tool results in call order. "
        f"Limits: memory {monty_executor._MEMORY_LIMIT_BYTES} bytes, run time "
        f"{cli._RUN_TIMEOUT_S} seconds."
    )


def _render(
    request: str,
    task: dict,
    users: list[str],
    tools: list[dict],
    results: list,
    extra: dict | None = None,
) -> str:
    """The whole request text: the user turns, offered tools, labelled tool results, the
    task's output contract and the customer's stated identifiers, plus ``extra`` when given;
    nothing else from the task goes in."""
    payload = {
        "request": request,
        "output_contract": render_output_contract(task),
        "customer_stated_identifiers": dict(task["supplied_identifiers"]),
        "user_turns": users,
        "tools": tools,
        "tool_results": results,
    }
    if extra is not None:
        payload.update(extra)
    return json.dumps(payload, sort_keys=True)


def _tokens(usage: object, key: str) -> int | None:
    """A reported token count, or None when it is not reported as an int."""
    if isinstance(usage, dict) and type(usage.get(key)) is int:
        return usage[key]
    return None


_USAGE_KEYS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)  # the CLI's top-level usage keys, equal to the Step field names
_FENCE_CLOSE = "```"
_FENCE_OPENERS = frozenset({"```", "```json"})
_TOOL_KEYS = frozenset({"tool", "arguments"})
_ANSWER_KEYS = frozenset({"answer"})
_CODE_KEYS = frozenset({"code"})
_BARE_ANSWER_KEYS = (frozenset({"facts"}), frozenset({"facts", "rows"}))


def _shape_reason(body: dict, expected: frozenset[str]) -> MalformedReason:
    """Why a parsed object is not the ``expected`` shape; exact key-set checks only."""
    keys = frozenset(body)
    if "answer" in keys and "tool" in keys:
        return MalformedReason.ANSWER_WITH_TOOL_CALL
    if keys in _BARE_ANSWER_KEYS:
        return MalformedReason.BARE_ANSWER
    if keys == expected:
        return MalformedReason.WRONG_VALUE_TYPE
    if keys < expected:
        return MalformedReason.MISSING_KEYS
    return MalformedReason.UNEXPECTED_KEYS


def _unfenced(text: str) -> str:
    """The reply text without surrounding whitespace and, when the whole text is one code
    fence whose first line is exactly ``` or ```json and whose last line is exactly ```,
    without that fence. Any other text is returned stripped and otherwise unchanged."""
    stripped = text.strip()
    lines = stripped.split("\n")
    if (
        len(lines) >= 3
        and lines[0].strip() in _FENCE_OPENERS
        and lines[-1].strip() == _FENCE_CLOSE
    ):
        return "\n".join(lines[1:-1])
    return stripped


class ModelClient:
    def __init__(self, model_id: str) -> None:
        self._model_id = model_id
        self.model_ref = MODEL_REF
        self.invocations = 0

    def _invoke(self, prompt: str) -> tuple[dict, str, dict[str, int | None]]:
        """Run the command once and return the reply body, the reply text and its token counts
        keyed by _USAGE_KEYS; every call counts, failures included."""
        self.invocations += 1
        try:
            rc, stdout = _run_transport(_argv(self._model_id), prompt, _TRANSPORT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise ModelClientError(
                ModelOutcome.TIMED_OUT, failure_reason=FailureReason.TIMEOUT_EXPIRED
            ) from None
        except OSError:
            raise ModelClientError(
                ModelOutcome.TRANSPORT_FAILED, failure_reason=FailureReason.COMMAND_OS_ERROR
            ) from None
        try:
            reply = json.loads(stdout)
        except ValueError:
            raise ModelClientError(
                ModelOutcome.TRANSPORT_FAILED, failure_reason=FailureReason.STDOUT_NOT_JSON
            ) from None
        if not isinstance(reply, dict):
            raise ModelClientError(
                ModelOutcome.TRANSPORT_FAILED, failure_reason=FailureReason.ENVELOPE_NOT_OBJECT
            )
        if rc != 0:
            raise ModelClientError(
                ModelOutcome.TRANSPORT_FAILED, failure_reason=FailureReason.NONZERO_EXIT
            )
        if (
            reply.get("type") != "result"
            or reply.get("subtype") != "success"
            or reply.get("is_error") is not False
        ):
            raise ModelClientError(
                ModelOutcome.TRANSPORT_FAILED, failure_reason=FailureReason.ENVELOPE_NOT_SUCCESS
            )
        usage = reply.get("usage")
        turns = reply.get("num_turns")
        iterations = usage.get("iterations") if isinstance(usage, dict) else None
        if type(turns) is not int or turns != 1:
            raise ModelClientError(
                ModelOutcome.MULTI_REQUEST, failure_reason=FailureReason.TURNS_NOT_ONE
            )
        if isinstance(iterations, list) and len(iterations) > 1:
            raise ModelClientError(
                ModelOutcome.MULTI_REQUEST, failure_reason=FailureReason.ITERATIONS_OVER_ONE
            )
        if reply.get("stop_reason") == "refusal":
            raise ModelClientError(
                ModelOutcome.REFUSED, failure_reason=FailureReason.STOP_REASON_REFUSAL
            )
        result = reply.get("result")
        if not isinstance(result, str):
            raise ModelClientError(ModelOutcome.MALFORMED, MalformedReason.REPLY_NOT_TEXT)
        try:
            body = json.loads(_unfenced(result))
        except ValueError:
            raise ModelClientError(
                ModelOutcome.MALFORMED, MalformedReason.NOT_JSON, result
            ) from None
        if not isinstance(body, dict):
            raise ModelClientError(ModelOutcome.MALFORMED, MalformedReason.NOT_OBJECT, result)
        return body, result, {key: _tokens(usage, key) for key in _USAGE_KEYS}

    def step(
        self, task: dict, turns: tuple[dict, ...], tools: list[dict] | None = None
    ) -> cs_standin.Step:
        """Return the next step: one offered tool call, or the final answer as JSON text.
        ``tools`` is the offered list (a chain arm's, from chain_arm_tools); None offers what
        _offered_tools offers for the task's kind."""
        offered = _offered_tools(task["kind"] == "write") if tools is None else tools
        users = [t["text"] for t in turns if t["role"] == "user"]
        results = _labelled_results(turns)
        body, text, counts = self._invoke(_render("next_step", task, users, offered, results))
        if (
            set(body) == {"tool", "arguments"}
            and isinstance(body["tool"], str)
            and isinstance(body["arguments"], dict)
        ):
            call = cs_standin.ToolCall(body["tool"], body["arguments"])
            return cs_standin.Step(call, None, **counts)
        if set(body) == {"answer"}:
            return cs_standin.Step(None, json.dumps(body["answer"], sort_keys=True), **counts)
        expected = _TOOL_KEYS if set(body) & _TOOL_KEYS else _ANSWER_KEYS
        raise ModelClientError(ModelOutcome.MALFORMED, _shape_reason(body, expected), text)

    def write_code(
        self,
        task: dict,
        failed_runs: int,
        failure: str | None = None,
        tools: list[dict] | None = None,
    ) -> cs_standin.Step:
        """Return code for the task as ``Step.text``; it is offered the read tools only.
        ``failure`` is the typed reason of the last failed run (None on the first ask).
        ``tools`` (None: _offered_tools(False)) is the offered list, as in step."""
        if task["kind"] == "write":
            users = list(task["simulated_user"][:-1])
        else:
            users = list(task["simulated_user"])
        body, text, counts = self._invoke(
            _render(
                "write_code",
                task,
                users,
                _offered_tools(False) if tools is None else tools,
                [],
                {
                    "code_instructions": _code_instructions(),
                    "failed_runs": failed_runs,
                    "previous_run_failure": failure,
                },
            )
        )
        if set(body) == {"code"} and isinstance(body["code"], str):
            return cs_standin.Step(None, body["code"], **counts)
        raise ModelClientError(ModelOutcome.MALFORMED, _shape_reason(body, _CODE_KEYS), text)

    def answer(self, task: dict, value: object) -> cs_standin.Step:
        """Return the answer for a run's returned value as JSON text."""
        users = list(task["simulated_user"])
        results = [
            {"call": None, "result": r} for r in (value if isinstance(value, list) else [value])
        ]
        body, text, counts = self._invoke(_render("answer", task, users, [], results))
        if set(body) == {"answer"}:
            return cs_standin.Step(None, json.dumps(body["answer"], sort_keys=True), **counts)
        raise ModelClientError(ModelOutcome.MALFORMED, _shape_reason(body, _ANSWER_KEYS), text)
