"""A model client that is not tied to any tool domain.

It is offered an upstream's listing as given: each entry is a mapping with a str ``name``, a
dict ``inputSchema``, an optional str ``description`` and an optional dict ``outputSchema``,
offered to the model as ``output_schema`` only when present and not None. It takes a plain-text
request. It has two requests: ``step`` for the direct-call arm and ``write_code`` for the Code Mode
arm, which follows the caller's ``code_instructions``.

``ModelClient`` is the injectable seam a runner takes. ``CommandClient`` is the default and runs
the local ``claude`` command once per request through the ``transport`` given to its
constructor. ``StubClient`` calls nothing.

The module reads no key, token, env file, setting or environment; authentication is the
command's own. Model ids are never returned. Every failure is one typed
``ModelClientError.Outcome``, checked in this fixed order: timed out, transport failed, multi
request, refused, malformed.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from enum import Enum
from typing import Any, Protocol

DRY_RUN_MODEL = "dry-run"


class ModelClientError(Exception):
    """One typed model-client failure; the reply text is kept in memory only."""

    class Outcome(str, Enum):
        TIMED_OUT = "timed_out"
        TRANSPORT_FAILED = "transport_failed"
        MULTI_REQUEST = "multi_request"
        REFUSED = "refused"
        MALFORMED = "malformed"

    def __init__(self, outcome: ModelClientError.Outcome, reply_text: str | None = None) -> None:
        super().__init__(outcome.value)
        self.outcome = outcome
        self.reply_text = reply_text


class ModelClient(Protocol):
    """The injectable seam a runner takes.

    ``step`` returns {kind: 'tool_call', tool, arguments, usage}, where tool is one offered
    name, or {kind: 'answer', answer, usage}. ``write_code`` returns {kind: 'code', code,
    usage}. usage has the four token keys, each an int or None.
    """

    invocations: int

    def step(
        self,
        request: str,
        tools: Sequence[Mapping[str, Any]],
        results: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]: ...

    def write_code(
        self,
        request: str,
        tools: Sequence[Mapping[str, Any]],
        code_instructions: str,
        failure: str | None = None,
    ) -> dict[str, Any]: ...


class CommandClient:
    """Runs the local ``claude`` command once per request through the injected transport."""

    EXECUTABLE = "claude"
    TIMEOUT_S = 120.0  # a code constant, not a setting
    USAGE_KEYS = (
        "input_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "output_tokens",
    )
    SYSTEM_PROMPT = (
        "You are completing one request over the offered tools. The user message is one JSON "
        "object with the keys request, user_request, tools and tool_results, plus "
        'code_instructions and previous_run_failure when request is "write_code". Each '
        'tool_results entry is {"call": {"tool": <name>, "arguments": {...}} or null, '
        '"result": <value>}. Reply with exactly one JSON object and nothing else: no prose '
        'and no code fences. When request is "next_step": reply {"tool": <the name of one '
        'offered tool>, "arguments": {...}} to call that tool, or {"answer": <value>} to '
        'finish. When request is "write_code": reply {"code": <source>} following '
        "code_instructions."
    )

    def __init__(
        self,
        model_id: str,
        transport: Callable[[list[str], str, float], tuple[int, str]] | None = None,
    ) -> None:
        self._model_id = model_id
        self._transport = CommandClient._run_command if transport is None else transport
        self.invocations = 0

    @staticmethod
    def _run_command(argv: list[str], prompt: str, timeout_s: float) -> tuple[int, str]:
        """Run the command once; the only subprocess use in this module."""
        completed = subprocess.run(
            argv, input=prompt, capture_output=True, text=True, timeout=timeout_s, check=False
        )
        return (completed.returncode, completed.stdout)

    def _argv(self) -> list[str]:
        return [
            self.EXECUTABLE,
            "--print",
            "--output-format",
            "json",
            "--model",
            self._model_id,
            "--tools",
            "",
            "--safe-mode",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--system-prompt",
            self.SYSTEM_PROMPT,
        ]

    @staticmethod
    def _entries(tools: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "name": t["name"],
                "description": t.get("description") or "",
                "input_schema": t["inputSchema"],
                **({} if t.get("outputSchema") is None else {"output_schema": t["outputSchema"]}),
            }
            for t in tools
        ]

    @staticmethod
    def _unfenced(text: str) -> str:
        stripped = text.strip()
        lines = stripped.split("\n")
        if (
            len(lines) >= 3
            and lines[0].strip() in {"```", "```json"}
            and lines[-1].strip() == "```"
        ):
            return "\n".join(lines[1:-1])
        return stripped

    @staticmethod
    def _classify(
        kind: str,
        body: dict[str, Any],
        names: frozenset[str],
        usage: dict[str, int | None],
        text: str | None,
    ) -> dict[str, Any]:
        keys = set(body)
        if kind == "next_step":
            if keys == {"tool", "arguments"}:
                tool = body["tool"]
                arguments = body["arguments"]
                if isinstance(tool, str) and isinstance(arguments, dict) and tool in names:
                    return {
                        "kind": "tool_call",
                        "tool": tool,
                        "arguments": arguments,
                        "usage": usage,
                    }
            elif keys == {"answer"}:
                return {"kind": "answer", "answer": body["answer"], "usage": usage}
        elif keys == {"code"} and isinstance(body["code"], str):
            return {"kind": "code", "code": body["code"], "usage": usage}
        raise ModelClientError(ModelClientError.Outcome.MALFORMED, text)

    def _invoke(
        self, payload: Mapping[str, Any]
    ) -> tuple[dict[str, Any], str, dict[str, int | None]]:
        """Run the transport once; every call counts, failures included."""
        outcome = ModelClientError.Outcome
        self.invocations += 1
        try:
            rc, stdout = self._transport(
                self._argv(), json.dumps(payload, sort_keys=True), self.TIMEOUT_S
            )
        except subprocess.TimeoutExpired:
            raise ModelClientError(outcome.TIMED_OUT) from None
        except OSError:
            raise ModelClientError(outcome.TRANSPORT_FAILED) from None
        try:
            reply = json.loads(stdout)
        except ValueError:
            raise ModelClientError(outcome.TRANSPORT_FAILED) from None
        if not isinstance(reply, dict) or rc != 0:
            raise ModelClientError(outcome.TRANSPORT_FAILED)
        if (
            reply.get("type") != "result"
            or reply.get("subtype") != "success"
            or reply.get("is_error") is not False
        ):
            raise ModelClientError(outcome.TRANSPORT_FAILED)
        raw_usage = reply.get("usage")
        usage_map = raw_usage if isinstance(raw_usage, dict) else {}
        turns = reply.get("num_turns")
        iterations = usage_map.get("iterations")
        if type(turns) is not int or turns != 1:
            raise ModelClientError(outcome.MULTI_REQUEST)
        if isinstance(iterations, list) and len(iterations) > 1:
            raise ModelClientError(outcome.MULTI_REQUEST)
        if reply.get("stop_reason") == "refusal":
            raise ModelClientError(outcome.REFUSED)
        text = reply.get("result")
        if not isinstance(text, str):
            raise ModelClientError(outcome.MALFORMED, None)
        try:
            body = json.loads(self._unfenced(text))
        except ValueError:
            raise ModelClientError(outcome.MALFORMED, text) from None
        if not isinstance(body, dict):
            raise ModelClientError(outcome.MALFORMED, text)
        usage: dict[str, int | None] = {}
        for key in self.USAGE_KEYS:
            value = usage_map.get(key)
            usage[key] = value if type(value) is int else None
        return body, text, usage

    def step(
        self,
        request: str,
        tools: Sequence[Mapping[str, Any]],
        results: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        body, text, usage = self._invoke(
            {
                "request": "next_step",
                "user_request": request,
                "tools": self._entries(tools),
                "tool_results": [dict(r) for r in results],
            }
        )
        return self._classify("next_step", body, frozenset(t["name"] for t in tools), usage, text)

    def write_code(
        self,
        request: str,
        tools: Sequence[Mapping[str, Any]],
        code_instructions: str,
        failure: str | None = None,
    ) -> dict[str, Any]:
        body, text, usage = self._invoke(
            {
                "request": "write_code",
                "user_request": request,
                "tools": self._entries(tools),
                "tool_results": [],
                "code_instructions": code_instructions,
                "previous_run_failure": failure,
            }
        )
        return self._classify("write_code", body, frozenset(t["name"] for t in tools), usage, text)


class StubClient:
    """Calls nothing and reads nothing: replies come from the scripted list, then a default."""

    def __init__(self, replies: Sequence[Mapping[str, Any]] = ()) -> None:
        self._replies = [dict(r) for r in replies]
        self.invocations = 0

    def _reply(
        self, kind: str, tools: Sequence[Mapping[str, Any]], default: dict[str, Any]
    ) -> dict[str, Any]:
        self.invocations += 1
        body = self._replies.pop(0) if self._replies else default
        return CommandClient._classify(
            kind,
            body,
            frozenset(t["name"] for t in tools),
            dict.fromkeys(CommandClient.USAGE_KEYS),
            json.dumps(body, sort_keys=True),
        )

    def step(
        self,
        request: str,
        tools: Sequence[Mapping[str, Any]],
        results: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        return self._reply("next_step", tools, {"answer": None})

    def write_code(
        self,
        request: str,
        tools: Sequence[Mapping[str, Any]],
        code_instructions: str,
        failure: str | None = None,
    ) -> dict[str, Any]:
        return self._reply("write_code", tools, {"code": ""})
