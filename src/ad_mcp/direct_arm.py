"""The direct tool call arm of a real-upstream task file.

For each task a model is asked for one step at a time over the read-only tools of the task's
upstream; each tool call it asks for goes through ``gateway.Gateway.call`` and its result goes
back to the model, until the model answers. Runs no model-written code and reads no setting: the
caller passes everything in. The cap is the total number of model calls of the whole run, failed
calls included, not a number per task.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Mapping, Sequence
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import catalog, discovered_admission, model_client, store, tool_pins
from ad_mcp.external_admission import ExternalCallError
from ad_mcp.gateway import Capability, Gateway, Refused


class DirectArmError(Exception):
    """The run cannot start or go on; the message is the reason's value only."""

    class Reason(str, Enum):
        NO_ADMITTED_TOOLS = "no_admitted_tools"
        OUTPUT_UNWRITABLE = "output_unwritable"
        RECORD_UNWRITABLE = "record_unwritable"

    def __init__(self, reason: DirectArmError.Reason) -> None:
        super().__init__(reason.value)
        self.reason = reason


class CallBudget:
    """The model calls a run may make; arms given the same budget share its one cap."""

    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.spent = 0

    @property
    def exhausted(self) -> bool:
        return self.spent >= self.cap


class DirectArmRun:
    """One run of the direct arm over loaded tasks and already opened, listed upstreams.

    ``listed`` maps an upstream to its listed tools, ``recorded`` is ``tool_pins.recorded_pins``
    output and ``limits`` is ``cli.run_limits`` output. Without ``budget`` the run has its own budget
    of ``cap`` model calls.
    """

    class Status(str, Enum):
        ANSWERED = "answered"
        CAP_REACHED = "unfinished_cap_reached"
        MODEL_FAILED = "model_failed"
        NOT_RUN = "not_run"

    def __init__(
        self,
        *,
        client: model_client.ModelClient,
        cap: int,
        out: Path,
        tasks: Sequence[Any],
        specs: Mapping[str, Any],
        sessions: Mapping[str, Any],
        listed: Mapping[str, Sequence[Any]],
        recorded: Mapping[str, Any],
        pin_path: Path | None,
        limits: Mapping[str, Any],
        budget: CallBudget | None = None,
    ) -> None:
        self._client = client
        self._budget = CallBudget(cap) if budget is None else budget
        self._out = out
        self._tasks = tasks
        self._specs = specs
        self._sessions = sessions
        self._listed = listed
        self._recorded = recorded
        self._pin_path = pin_path
        self._limits = limits
        self._session_id = f"session-{uuid.uuid4()}"
        self._model_calls = 0
        self.answers: dict[str, Any] = {}
        self._entries: list[dict[str, Any]] = []
        self._admitted_tools: dict[str, list[Any]] = {}

    def run(self) -> dict[str, Any]:
        """Run the tasks in order and return the value-free report, also kept in report.json.

        Raises ``DirectArmError``; NO_ADMITTED_TOOLS comes before any write or model call."""
        self.start()
        for index in range(len(self._tasks)):
            if not self.run_at(index):
                break
        return self.report()

    def start(self) -> None:
        """Admit the tools and create the output; calls no model."""
        admitted = {name: self._admitted(name) for name in {t.upstream for t in self._tasks}}
        if not all(admitted.values()):
            raise DirectArmError(DirectArmError.Reason.NO_ADMITTED_TOOLS)
        self._admitted_tools = admitted
        try:
            self._out.mkdir(mode=0o700, parents=True, exist_ok=False)
        except OSError:
            raise DirectArmError(DirectArmError.Reason.OUTPUT_UNWRITABLE) from None
        self._entries = [
            {
                "task": task.id,
                "upstream": task.upstream,
                "status": self.Status.NOT_RUN.value,
                "model_calls": 0,
                "tool_calls": 0,
                "input_tokens_total": 0,
                "model_outcome": None,
            }
            for task in self._tasks
        ]
        self._write_outputs()

    def run_at(self, index: int) -> bool:
        """Run the task at ``index``; False, with no model call, when the budget is used up."""
        if self._budget.exhausted:
            return False
        task = self._tasks[index]
        try:
            self._run_task(
                index + 1, task, self._entries[index], self._admitted_tools[task.upstream]
            )
        finally:
            # Also when the run stops here: the report keeps the model calls already spent.
            self._write_outputs()
        return True

    def _count_model_call(self, entry: dict[str, Any]) -> None:
        """Count one model call, before it is made, on the budget, the run and the task."""
        self._budget.spent += 1
        self._model_calls += 1
        entry["model_calls"] += 1

    def _admitted(self, upstream: str) -> list[Any]:
        """The listed tools that are pinned, usable and declared read-only by the operator's
        config; a tool read-only only by its own annotation is left out."""
        tools = self._listed[upstream]
        overrides = self._specs[upstream].read_only_overrides
        decisions = discovered_admission.decide_all(
            upstream, tools, self._recorded[upstream], overrides
        )
        names = {d.tool for d in decisions if d.refusal is None}
        return [
            t
            for t in tools
            if t.name in names
            and discovered_admission.operation_read_only_refusal(t, overrides) is None
        ]

    def _run_task(self, index: int, task: Any, entry: dict[str, Any], tools: list[Any]) -> None:
        """Step the model until it answers, fails or the run's cap is reached."""
        offered = [
            {"name": t.name, "description": t.description or "", "inputSchema": t.input_schema}
            for t in tools
        ]
        results: list[dict[str, Any]] = []
        gateway = self._gateway(index, task.upstream)
        try:
            while True:
                self._count_model_call(entry)
                try:
                    reply = self._client.step(task.question, offered, results)
                except model_client.ModelClientError as failed:
                    entry["status"] = self.Status.MODEL_FAILED.value
                    entry["model_outcome"] = failed.outcome.value
                    entry["input_tokens_total"] = None
                    return
                self._add_tokens(entry, reply["usage"])
                if reply["kind"] == "answer":
                    self.answers[task.id] = reply["answer"]
                    entry["status"] = self.Status.ANSWERED.value
                    return
                if self._budget.exhausted:
                    # No model call is left to read the result, so the tool call is not sent.
                    entry["status"] = self.Status.CAP_REACHED.value
                    return
                call = {"tool": reply["tool"], "arguments": reply["arguments"]}
                entry["tool_calls"] += 1
                results.append(
                    {"call": call, "result": self._call(gateway, task.upstream, tools, call)}
                )
        finally:
            gateway.close()

    @staticmethod
    def _add_tokens(entry: dict[str, Any], usage: Mapping[str, int | None]) -> None:
        """Add one step's three input counts; one missing count makes the task's total null."""
        counts = [
            usage[key]
            for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        ]
        total = entry["input_tokens_total"]
        entry["input_tokens_total"] = (
            None if total is None or any(c is None for c in counts) else total + sum(counts)
        )

    def _gateway(self, index: int, upstream: str) -> Gateway:
        spec = self._specs[upstream]
        return Gateway(
            catalog.build_catalog(),
            self._out / "record.jsonl",
            self._session_id,
            f"task-{index}",
            "local",
            max_result_bytes=self._limits["max_result_bytes"],
            max_calls_per_execution=self._limits["max_calls_per_execution"],
            discovered_sessions={upstream: self._sessions[upstream]},
            discovered_overrides={upstream: spec.read_only_overrides},
            tool_pin_path=self._pin_path,
            discovered_credentials=tuple(self._specs[n].credential for n in self._sessions),
            discovered_identities={upstream: tool_pins.identity_digest(spec)},
        )

    def _call(
        self, gateway: Gateway, upstream: str, tools: list[Any], call: dict[str, Any]
    ) -> dict[str, Any]:
        """Forward one tool call under its own capability, so time spent in the model never
        counts against the call's deadline. A failed or refused call is returned to the model as
        an ``isError`` result; only an unwritable record stops the run."""
        capability = Capability(
            execution_id=str(uuid.uuid4()),
            allowed_tools={f"{upstream}/{t.name}": t.input_schema_sha256 for t in tools},
            allowed_effects=frozenset({"read_only"}),
            deadline=time.monotonic() + self._limits["timeout_s"],
        )
        try:
            return gateway.call_direct(capability, f"{upstream}/{call['tool']}", call["arguments"])
        except Refused as exc:
            return {"isError": True, "error": exc.text}
        except ExternalCallError as exc:
            return {"isError": True, "error": exc.kind.value}
        except OSError:
            raise DirectArmError(DirectArmError.Reason.RECORD_UNWRITABLE) from None
        except Exception as exc:  # noqa: BLE001 - any tool failure goes back to the model
            return {"isError": True, "error": "tool_error: " + type(exc).__name__}
        finally:
            gateway.release_execution(capability.execution_id)

    def report(self) -> dict[str, Any]:
        return {"cap": self._budget.cap, "model_calls": self._model_calls, "tasks": self._entries}

    def _write_outputs(self) -> None:
        """Replace answers.json (answered tasks only) and report.json (value-free)."""
        documents = {"answers.json": self.answers, "report.json": self.report()}
        try:
            for name, document in documents.items():
                data = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")
                store._replace_atomically(self._out / name, data, mode=0o600)
        except OSError:
            raise DirectArmError(DirectArmError.Reason.OUTPUT_UNWRITABLE) from None
