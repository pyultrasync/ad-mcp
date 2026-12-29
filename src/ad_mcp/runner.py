"""Runs one task against one operation, across attempts.

Emits exactly the events docs/2026-10-22_stage-0-experiment-definition/
EXPERIMENT.md section 6 counts on: one ``demand``, one ``attempt`` per try
(``attempt_kind`` ``first`` for the first try, ``retry`` for every try
after a runtime failure; this module never emits ``reask``, which is the
serving model retrying after an ``ok`` outcome, a case the runner itself
has no occasion to produce), and one ``result``. Output is validated
against the operation's ``outputs`` schema before an attempt counts as
successful.

Four checks run before or around the sandboxed execution itself:

- ``code_sha256`` is recomputed with ``contract.code_sha256`` before anything
  else; a mismatch is a ``refusal`` (reason ``code_hash_mismatch``) and a
  ``result``, with no attempt made and no executor selected.
- ``args`` is validated against the operation's own ``inputs`` schema
  before the first attempt; invalid args are a ``refusal`` (reason
  ``invalid_args``) and a ``result``, with no attempt ever made.
- ``gateway.pep_execute`` is checked at the start of every attempt; past
  the capability's deadline, the attempt is refused rather than started.
- whatever the child ultimately returns, an attempt during which a tool
  call was refused is recorded with outcome ``refused``:
  ``executor.ExecutionResult.tool_refusal_reason`` carries that fact
  through even when the operation's own code caught the refusal and
  returned a value anyway.

A caller may pass a ``cancel_event``; once set, the run stops retrying and
the ``result`` event's outcome is ``cancelled``.

An operation whose trust_tier is ``generated_unreviewed`` is refused
(``model_written_code``) at the start of every attempt and its code never
runs, whichever executor is selected, with one exception: when
``monty_runs_generated_unreviewed`` is true and the Monty executor is
selected, it runs, and each of its ``attempt`` events carries
``code_origin`` ``model_written``. The process and container executors
refuse it whatever that setting. With ``use_container_executor`` true, each attempt runs through ``container_executor.run``; with
``use_monty_executor`` true, through ``monty_executor.run``; otherwise
through ``executor.run``. Both on together is a ``refusal`` (reason
``executor_conflict``) and a ``result``, with no attempt made and no
executor selected. An ok value larger than a given return-size limit is withheld and refused with a ``refusal`` (reason ``return_size_limit``). With ``data_flow_check`` true, on Monty each tool call passes ``data_flow_check=True`` to ``Gateway.call``; on every executor a ``data_flow_exit.RunValueTracker`` is passed to every tool call and an ok value holding a watched foreign distinctive string is a ``refusal`` (reason ``data_flow_exit_foreign_value``) and an error ``result``. On Monty under an account binding it also captures print output (``print_sink``, or the Exposure's logs) and refuses, by the substring rule, an attempt's error type name, error text or print output, and an ok value about to be written to the record, holding a watched value; the print output is then withheld (cleared).
"""

from __future__ import annotations

import functools
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jsonschema

from ad_mcp import (
    container_executor,
    contract,
    data_flow_exit,
    executor,
    monty_executor,
    record,
)
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import (
    Capability,
    ExposureRefusal,
    Gateway,
    ModelCodeRefusal,
    Refused,
    pep_execute,
)

_EXECUTOR_CONFLICT = (
    "AD_MCP_CONTAINER_EXECUTOR and AD_MCP_MONTY_EXECUTOR are both on; switch one off"
)

_RETURN_SIZE_LIMIT = "return_size_limit"


@dataclass(frozen=True)
class RunnerResult:
    ok: bool
    value: Any = None
    error_type: str | None = None
    attempts: int = 0
    error_line: int | None = None
    error_shape: str | None = None


def failure_text(
    error_type: str | None, error_line: int | None, error_shape: str | None = None
) -> str:
    """The failure as shown to an operator or a model: the typed error type, with the program
    line when there is one. ``error_shape`` is given only for a model's retry prompt."""
    text = str(error_type) if error_line is None else f"{error_type} at line {error_line}"
    return text if error_shape is None else f"{text}: {error_shape}"


def run_task(
    task_id: str,
    intent_key: dict[str, Any],
    operation: dict[str, Any],
    args: dict[str, Any],
    session_id: str,
    max_attempts: int,
    *,
    caller: str,
    record_path: Path,
    provenance_ref: str,
    gateway: Gateway,
    capability: Capability,
    timeout_s: float,
    repeat_of: str | None = None,
    cancel_event: threading.Event | None = None,
    use_container_executor: bool = False,
    use_monty_executor: bool = False,
    monty_runs_generated_unreviewed: bool = False,
    record_values: bool = True,
    monty_exposure: monty_executor.Exposure | None = None,
    demand_detail: dict[str, Any] | None = None,
    return_size_limit_bytes: int | None = None,
    data_flow_check: bool = False,
    code_run_scope: Any = None,
) -> RunnerResult:
    """Run ``operation`` against ``args`` up to ``max_attempts`` times.

    ``intent_key`` is the ground-truth ``{family, parameters}`` object
    EXPERIMENT.md section 6 defines for the ``demand`` event; ``repeat_of``
    is null or the id of the earliest earlier task with the same intent
    key.

    ``record_values`` is forced false whenever ``gateway.upstream_joined`` is true (the predicate
    ``Gateway.refuse_model_code_run`` reads), whatever the caller passed; no setting changes this.

    On Monty with ``gateway.upstream_joined`` true and no Exposure, print output never reaches
    the host's stdout: it goes to the bound data-flow sink when that check captures it, else to
    a discarded ``print_sink``; no setting changes this.

    With ``record_values`` false the record keeps no input or output value: the ``demand``
    event's ``intent_key`` carries empty ``parameters``, an ``invalid_args`` refusal's
    ``detail`` carries only ``invalid`` (each failing top-level argument name and schema
    keyword), and an ``ok`` ``result`` carries an empty ``detail``.

    ``monty_exposure`` is handed to the Monty executor only and is ignored by the others. When ``gateway.upstream_joined`` is true, a run given a ``monty_exposure`` is refused (``exposure_upstream_joined``, one ``refusal`` event via ``Gateway.refuse_exposure_run``) before any executor is selected, whatever the executor; no setting changes this.

    ``demand_detail``, when given, is the ``demand`` event's ``detail``; None leaves it empty.

    ``return_size_limit_bytes``, when given, caps the compact-JSON UTF-8 size of an ok value; a larger value is withheld from the caller and the record, and a ``refusal`` (reason ``return_size_limit``) and an error ``result`` are emitted.

    ``data_flow_check`` is off by default; when on, a ``RunValueTracker(gateway.account_binding)`` records ``args`` after the args check, every tool call passes it to ``Gateway.call``, and an ok value holding a watched foreign distinctive string is refused (``data_flow_exit_foreign_value``), naming only exit and field class. On Monty only, it also admits fully declared multi-account results (``data_flow_check=True`` to ``Gateway.call``); off Monty those stay withheld as when off. On Monty under an account binding it also captures print output (``print_sink``, or the Exposure's logs) and refuses, by the substring rule, an attempt's error type name, error text or print output, and an ok value about to be written to the record, holding a watched value; the print output is then withheld (cleared).

    ``code_run_scope`` (an upstream_code_run_gate.CodeRunScope) is passed only by ``ad-mcp run-attended-code``. With it given, a generated_unreviewed operation on the Monty executor runs whatever ``monty_runs_generated_unreviewed`` says, the model-code upstream guard is not applied, attempts carry code_origin model_written, the record keeps no value, print output is discarded, and every tool call first passes upstream_code_run_gate.decide_call; a refused call writes one refusal event (detail tool, upstream, execution_id, pep) and is never forwarded. A monty_exposure with it raises ValueError.
    """
    if code_run_scope is not None and monty_exposure is not None:
        raise ValueError("code_run_scope takes no monty_exposure")
    # Upstream data never reaches the record: the same predicate the model-code refusal reads.
    record_values = record_values and not gateway.upstream_joined and code_run_scope is None
    op_ref = _operation_ref(operation)
    recorded_key = (
        intent_key if record_values else {"family": intent_key["family"], "parameters": {}}
    )
    emit = _emitter(record_path, session_id, task_id, caller, provenance_ref, recorded_key, op_ref)
    emit("demand", repeat_of=repeat_of, detail=demand_detail)

    if contract.code_sha256(operation["code"]) != operation["code_sha256"]:
        emit(
            "refusal",
            outcome="refused",
            error_type="code_hash_mismatch",
            detail={"error": "code_sha256 does not match code", "pep": "code_hash"},
        )
        emit("result", outcome="error", error_type="code_hash_mismatch")
        return RunnerResult(ok=False, error_type="code_hash_mismatch", attempts=0)
    arg_error = _validate_args(operation["inputs"], args)
    if arg_error is not None:
        arg_detail = (
            {"error": arg_error}
            if record_values
            else {"invalid": _value_free_arg_errors(operation["inputs"], args)}
        )
        emit("refusal", outcome="refused", error_type="invalid_args", detail=arg_detail)
        emit("result", outcome="error", error_type="invalid_args")
        return RunnerResult(ok=False, error_type="invalid_args", attempts=0)
    if use_container_executor and use_monty_executor:
        emit(
            "refusal",
            outcome="refused",
            error_type="executor_conflict",
            detail={"error": _EXECUTOR_CONFLICT, "pep": "executor_select"},
        )
        emit("result", outcome="error", error_type="executor_conflict")
        return RunnerResult(ok=False, error_type="executor_conflict", attempts=0)
    # A planted environment or mount never reaches a run joined to a configured upstream:
    # refused before any executor is selected, whatever the executor. Always on, no setting.
    if monty_exposure is not None:
        planted: ExposureRefusal | None = gateway.refuse_exposure_run(capability)
        if planted is not None:
            emit("result", outcome="error", error_type=planted.value)
            return RunnerResult(ok=False, error_type=planted.value, attempts=0)
    # Only where the code would otherwise start: every other generated_unreviewed run is
    # already refused (model_written_code) before any executor runs it.
    if (
        operation.get("trust_tier") == "generated_unreviewed"
        and use_monty_executor
        and monty_runs_generated_unreviewed
        and code_run_scope is None
    ):
        model_code: ModelCodeRefusal | None = gateway.refuse_model_code_run(capability)
        if model_code is not None:
            emit("result", outcome="error", error_type=model_code.value)
            return RunnerResult(ok=False, error_type=model_code.value, attempts=0)
    executor_name, execute = _select_executor(use_container_executor, use_monty_executor)
    if monty_exposure is not None and executor_name == "monty_executor":
        execute = functools.partial(execute, exposure=monty_exposure)
    runs_generated = (
        (monty_runs_generated_unreviewed or code_run_scope is not None)
        and executor_name == "monty_executor"
        and operation.get("trust_tier") == "generated_unreviewed"
    )
    code_origin = _MODEL_WRITTEN_ORIGIN if runs_generated else None
    exit_tracker = (
        data_flow_exit.RunValueTracker(gateway.account_binding) if data_flow_check else None
    )
    admits_foreign_rows = exit_tracker is not None and executor_name == "monty_executor"
    if exit_tracker is not None:
        exit_tracker.record_inputs(args)
    print_output: list[str] | None = None
    if (
        exit_tracker is not None
        and executor_name == "monty_executor"
        and gateway.account_binding is not None
    ):
        if monty_exposure is not None:
            print_output = monty_exposure.logs
        else:
            print_output = []
            execute = functools.partial(execute, print_sink=print_output)
    elif (
        (gateway.upstream_joined or code_run_scope is not None)
        and executor_name == "monty_executor"
        and monty_exposure is None
    ):
        # Upstream-joined: printed text is captured and dropped, never written to the host's
        # stdout; the same predicate the model-code refusal reads. Always on, no setting.
        execute = functools.partial(execute, print_sink=[])

    last_error_type: str | None = None
    last_error_line: int | None = None
    last_error_shape: str | None = None
    for attempt_no in range(1, max_attempts + 1):
        attempt_kind = "first" if attempt_no == 1 else "retry"
        outcome, value, error_type, latency_ms, error_line, error_shape = _one_attempt(
            operation,
            args,
            gateway,
            capability,
            timeout_s,
            cancel_event,
            emit,
            execute,
            runs_generated,
            admits_foreign_rows,
            exit_tracker,
            print_output,
            code_run_scope,
        )
        emit(
            "attempt",
            attempt_no=attempt_no,
            attempt_kind=attempt_kind,
            outcome=outcome,
            error_type=error_type,
            latency_ms=latency_ms,
            executor=executor_name,
            code_origin=code_origin,
        )
        if outcome == "ok":
            if exit_tracker is not None:
                exit_refusal = exit_tracker.check_value(
                    data_flow_exit.ExitKind.RETURN_VALUE, value
                )
                if exit_refusal is None and record_values and print_output is not None:
                    exit_refusal = exit_tracker.check_text_value(
                        data_flow_exit.ExitKind.RECORD_EVENT, value
                    )
                if exit_refusal is not None:
                    emit(
                        "refusal",
                        outcome="refused",
                        error_type=exit_refusal.reason,
                        detail={**exit_refusal.detail(), "pep": "data_flow_exit"},
                    )
                    emit(
                        "result",
                        outcome="error",
                        error_type=exit_refusal.reason,
                        latency_ms=latency_ms,
                    )
                    return RunnerResult(
                        ok=False, error_type=exit_refusal.reason, attempts=attempt_no
                    )
            if return_size_limit_bytes is not None:
                size = _return_size_bytes(value)
                if size > return_size_limit_bytes:
                    emit(
                        "refusal",
                        outcome="refused",
                        error_type=_RETURN_SIZE_LIMIT,
                        detail={
                            "limit_bytes": return_size_limit_bytes,
                            "size_bytes": size,
                            "pep": "return_size",
                        },
                    )
                    emit(
                        "result",
                        outcome="error",
                        error_type=_RETURN_SIZE_LIMIT,
                        latency_ms=latency_ms,
                    )
                    return RunnerResult(
                        ok=False, error_type=_RETURN_SIZE_LIMIT, attempts=attempt_no
                    )
            emit(
                "result",
                outcome="ok",
                latency_ms=latency_ms,
                detail={"value": value} if record_values else {},
            )
            return RunnerResult(ok=True, value=value, attempts=attempt_no)
        if outcome == "cancelled":
            emit("result", outcome="cancelled", error_type=error_type, latency_ms=latency_ms)
            return RunnerResult(ok=False, error_type="cancelled", attempts=attempt_no)
        last_error_type = error_type
        last_error_line = error_line
        last_error_shape = error_shape
    emit("result", outcome="error", error_type=last_error_type)
    return RunnerResult(
        ok=False,
        error_type=last_error_type,
        attempts=max_attempts,
        error_line=last_error_line,
        error_shape=last_error_shape,
    )


# The one code_origin value; stamped on the attempt and, via Gateway.begin_operation_code, on its
# tool calls.
_MODEL_WRITTEN_ORIGIN = "model_written"


def _validate_args(schema: dict[str, Any], args: dict[str, Any]) -> str | None:
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(args), key=str)
    if errors:
        return "; ".join(str(error.message) for error in errors)
    return None


def _value_free_arg_errors(schema: dict[str, Any], args: dict[str, Any]) -> list[dict[str, Any]]:
    """Each failing check as its top-level argument name (None when the check is on the
    args object itself) and its schema keyword; never a value or a validator message."""
    validator = jsonschema.Draft202012Validator(schema)
    found = {
        (str(error.absolute_path[0]) if error.absolute_path else None, error.validator)
        for error in validator.iter_errors(args)
    }
    ordered = sorted(found, key=lambda pair: (pair[0] or "", pair[1]))
    return [{"arg": arg, "keyword": keyword} for arg, keyword in ordered]


def _operation_ref(operation: dict[str, Any]) -> dict[str, str]:
    return {
        "name": operation["name"],
        "version": operation["version"],
        "code_sha256": operation["code_sha256"],
    }


def _emitter(record_path, session_id, task_id, caller, provenance_ref, intent_key, op_ref):
    def emit(kind: str, **kwargs: Any) -> None:
        record.append(
            record_path,
            record.make_event(
                kind=kind,
                session_id=session_id,
                task_id=task_id,
                caller=caller,
                provenance_ref=provenance_ref,
                intent_key=intent_key if kind == "demand" else None,
                operation=op_ref,
                **kwargs,
            ),
        )

    return emit


def _one_attempt(
    operation: dict[str, Any],
    args: dict[str, Any],
    gateway: Gateway,
    capability: Capability,
    timeout_s: float,
    cancel_event: threading.Event | None,
    emit,
    execute,
    runs_generated: bool,
    data_flow_check: bool,
    exit_tracker: data_flow_exit.RunValueTracker | None,
    print_output: list[str] | None,
    code_run_scope: Any = None,
) -> tuple[str, Any, str | None, float, int | None, str | None]:
    decision = pep_execute(capability, time.monotonic())
    if not decision.allowed:
        emit(
            "refusal",
            outcome="refused",
            error_type=decision.reason,
            detail={"execution_id": capability.execution_id, "pep": "pep_execute"},
        )
        return "refused", None, decision.reason, 0.0, None, None
    if operation.get("trust_tier") == "generated_unreviewed" and not runs_generated:
        emit(
            "refusal",
            outcome="refused",
            error_type="model_written_code",
            detail={"execution_id": capability.execution_id, "pep": "executor_select"},
        )
        return "refused", None, "model_written_code", 0.0, None, None
    # Every tool call this code makes passes the operation rule at call time (always on).
    gateway.begin_operation_code(
        capability.execution_id,
        code_origin=_MODEL_WRITTEN_ORIGIN if runs_generated else None,
    )
    extra: dict[str, Any] = {}
    if data_flow_check:
        extra["data_flow_check"] = True
    if exit_tracker is not None:
        extra["exit_tracker"] = exit_tracker
    tool_caller = (
        functools.partial(gateway.call, capability, **extra)
        if extra
        else (lambda name, call_args: gateway.call(capability, name, call_args))
    )
    if code_run_scope is not None:
        tool_caller = _gated_caller(code_run_scope, tool_caller, capability, emit)
    start = time.monotonic()
    try:
        exec_result = execute(
            code=operation["code"],
            entrypoint=operation["entrypoint"],
            args=args,
            tool_caller=tool_caller,
            timeout_s=timeout_s,
            cancel_event=cancel_event,
        )
    except Exception as error:  # noqa: BLE001 an attempt must always classify, never raise
        latency_ms = (time.monotonic() - start) * 1000
        return "error", None, type(error).__name__, latency_ms, None, None
    latency_ms = (time.monotonic() - start) * 1000
    outcome, value, error_type = _classify(exec_result, operation)
    if exit_tracker is not None and print_output is not None:
        text_refusal = _text_exit_refusal(exit_tracker, exec_result, error_type, print_output)
        if text_refusal is not None:
            print_output.clear()
            emit(
                "refusal",
                outcome="refused",
                error_type=text_refusal.reason,
                detail={**text_refusal.detail(), "pep": "data_flow_exit"},
            )
            return "refused", None, text_refusal.reason, latency_ms, None, None
    return outcome, value, error_type, latency_ms, exec_result.error_line, exec_result.error_shape


def _gated_caller(scope, forward, capability: Capability, emit):
    """Number each call the code attempts from 1 and pass it through
    upstream_code_run_gate.decide_call before ``forward``; a refused call emits one refusal
    event (error_type the GateRefusal value, detail {tool, upstream, execution_id, pep}) and
    raises Refused, never forwarded."""
    # Function-level import: no new top-level import edge from runner.
    from ad_mcp import upstream_code_run_gate

    attempted = [0]

    def call(name, call_args):
        attempted[0] += 1
        decision = upstream_code_run_gate.decide_call(scope, name, attempted[0])
        if decision.refusal is not None:
            emit(
                "refusal",
                outcome="refused",
                error_type=decision.refusal.value,
                detail={
                    "tool": decision.tool,
                    "upstream": decision.upstream,
                    "execution_id": capability.execution_id,
                    "pep": upstream_code_run_gate.PEP,
                },
            )
            raise Refused(decision.refusal.value)
        return forward(name, call_args)

    return call


def _text_exit_refusal(
    tracker: data_flow_exit.RunValueTracker,
    exec_result: ExecutionResult,
    error_type: str | None,
    print_output: list[str],
) -> data_flow_exit.ExitRefusal | None:
    """The text exits in fixed order: classified and raw error type, error text, print output."""
    kind = data_flow_exit.ExitKind
    for exit_kind, text in (
        (kind.ERROR_TYPE, error_type),
        (kind.ERROR_TYPE, exec_result.error_type),
        (kind.ERROR_TEXT, exec_result.error_message),
        (kind.PRINT_OUTPUT, "".join(print_output)),
    ):
        if text is not None:
            refusal = tracker.check_text(exit_kind, text)
            if refusal is not None:
                return refusal
    return None


def _select_executor(use_container_executor: bool, use_monty_executor: bool):
    # Both on never reaches here: run_task returns executor_conflict first.
    if use_container_executor:
        return "container_executor", container_executor.run
    if use_monty_executor:
        return "monty_executor", monty_executor.run
    return "executor", executor.run


def _classify(
    exec_result: ExecutionResult, operation: dict[str, Any]
) -> tuple[str, Any, str | None]:
    if exec_result.tool_refusal_reason is not None:
        # Whatever the child returned, a refusal served during the run makes
        # the attempt's outcome "refused".
        return "refused", None, exec_result.tool_refusal_reason
    if exec_result.outcome != "ok":
        return exec_result.outcome, None, exec_result.error_type or exec_result.outcome
    output_error = _validate_output(exec_result.value, operation["outputs"])
    if output_error is not None:
        return "error", None, "OutputSchemaInvalid"
    return "ok", exec_result.value, None


def _validate_output(value: Any, schema: dict[str, Any]) -> str | None:
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(value), key=str)
    if errors:
        return "; ".join(str(error.message) for error in errors)
    return None


def _return_size_bytes(value: Any) -> int:
    """Bytes of ``value``'s compact, key-sorted JSON form in UTF-8."""
    return len(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
