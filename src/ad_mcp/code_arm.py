"""The Code Mode arm of a real-upstream task file.

For each task a model is asked for one program over the same read-only tools the direct arm
offers; the program is saved to a file and run, and the value it returns is the task's answer. A
program that fails is asked for again with the typed error type only, with the program line when
the sandbox names one and the built-in kinds of the values when the interpreter itself raised a
recognised wrong-shape error, at most ``MAX_PROGRAMS_PER_TASK`` programs per task; a returned
answer is never judged here and never retried. The cap counts every model call of the whole run,
retries and failures included.

Programs run only through ``ad-mcp run-attended-code``'s own path, which the caller passes in as
``execute``: this module starts no sandbox, opens no upstream and reads no setting.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from ad_mcp import (
    code_wrap,
    contract,
    gateway,
    kept_programs,
    model_client,
    record,
    runner,
    store,
)
from ad_mcp.direct_arm import DirectArmError, DirectArmRun

CODE_INSTRUCTIONS = (
    "Write one Python function `def run(tools, args):` that returns the answer to the user "
    "request. args is an empty dict. Call a tool only as tools.call(\"<name>\", {...}), with the "
    "name of one offered tool written as a literal string and its arguments as a dict; use tools "
    "in no other way. The result of a call is a dict with \"content\", a list of items whose "
    "text items hold \"text\", and \"structuredContent\", which is "
    + gateway.PROGRAM_STRUCTURED_CONTENT
    + ". Read fields from \"structuredContent\" directly. Do not catch the "
    "exception of a failed call. The interpreter is restricted: no imports, no classes, no file "
    "and no network access. Return only the final answer, as a plain JSON value; printed output "
    "is discarded. When previous_run_failure is not null, your previous program for this request "
    "failed with that error type, at that line of its text when a line is given and with "
    "the kinds of the values involved when they are given: write a corrected program."
)
# Added to CODE_INSTRUCTIONS only when an offered tool declares an output schema.
OUTPUT_SCHEMA_NOTE = (
    " A tool's \"output_schema\", when it has one, is the schema its server declares for "
    "\"structuredContent\" of a successful call, not for the whole result of the call."
)


class CodeArmRun(DirectArmRun):
    """One run of the Code Mode arm, with the direct arm's tool admission, cap and results form.

    ``execute(code, derived, upstream, record_path, session_id, task_id)`` runs one program and
    returns the runner result; the other keywords are ``DirectArmRun``'s, except ``sessions``.
    """

    MAX_PROGRAMS_PER_TASK = 3  # the first program plus two retries
    PROGRAM_FAILED = "program_failed"
    PROGRAMS_NAME = "programs.json"

    def __init__(self, *, execute: Callable[..., Any], **direct: Any) -> None:
        super().__init__(sessions={}, **direct)
        self._execute = execute
        self._programs: list[dict[str, Any]] = []

    def _run_task(self, index: int, task: Any, entry: dict[str, Any], tools: list[Any]) -> None:
        """Ask for a program and run it until one finishes, the model fails, the run's cap is
        reached or the task has used its programs."""
        offered = [
            {
                "name": f"{task.upstream}/{t.name}",
                "description": t.description or "",
                "inputSchema": t.input_schema,
                "outputSchema": t.output_schema,
            }
            for t in tools
        ]
        instructions = CODE_INSTRUCTIONS
        if any(t.output_schema is not None for t in tools):
            instructions += OUTPUT_SCHEMA_NOTE
        failure: str | None = None
        for attempt in range(1, self.MAX_PROGRAMS_PER_TASK + 1):
            if self._budget.exhausted:
                entry["status"] = self.Status.CAP_REACHED.value
                return
            self._count_model_call(entry)
            try:
                reply = self._client.write_code(task.question, offered, instructions, failure)
            except model_client.ModelClientError as failed:
                entry["status"] = self.Status.MODEL_FAILED.value
                entry["model_outcome"] = failed.outcome.value
                entry["input_tokens_total"] = None
                return
            self._add_tokens(entry, reply["usage"])
            ok, value, failure = self._run_program(index, attempt, task, entry, reply["code"])
            if ok:
                self.answers[task.id] = value
                entry["status"] = self.Status.ANSWERED.value
                return
        entry["status"] = self.PROGRAM_FAILED

    def _run_program(
        self, index: int, attempt: int, task: Any, entry: dict[str, Any], code: str
    ) -> tuple[bool, Any, str | None]:
        """Save one program, run it once and return (ok, value, failure text); its programs.json
        row is kept whatever happens."""
        run_id = f"task-{index}-program-{attempt}"
        row: dict[str, Any] = {
            "task": task.id,
            "attempt": attempt,
            "record_task_id": run_id,
            "file": None,
            "code_sha256": None,
            "outcome": "not_run",
            "error_type": None,
            "kept_name": None,
        }
        self._programs.append(row)
        try:
            derived = code_wrap.derive_tool_names(code)
        except code_wrap.WrapRefused as refused:
            row["error_type"] = refused.reason.value
            return False, None, row["error_type"]
        except (MemoryError, RecursionError):  # code nested too deeply for the parser
            row["error_type"] = code_wrap.WrapRefusal.NOT_PARSEABLE.value
            return False, None, row["error_type"]
        row["file"] = f"programs/{run_id}.py"
        row["code_sha256"] = contract.code_sha256(code)
        path = self._out / row["file"]
        try:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            store._replace_atomically(path, code.encode("utf-8"), mode=0o600)
        except OSError:
            raise DirectArmError(DirectArmError.Reason.OUTPUT_UNWRITABLE) from None
        log = self._out / "record.jsonl"
        ok, value, error_type = False, None, "return_not_json"
        error_line = error_shape = None
        try:
            try:
                result = self._execute(code, derived, task.upstream, log, self._session_id, run_id)
                ok, value, error_type = result.ok, result.value, result.error_type
                error_line, error_shape = result.error_line, result.error_shape
            except (TypeError, ValueError, RecursionError):
                pass  # the runner could not size the returned value as JSON
            entry["tool_calls"] += sum(
                e["kind"] == "tool_call" and e["task_id"] == run_id for e in record.read(log)
            )
        except OSError:
            raise DirectArmError(DirectArmError.Reason.RECORD_UNWRITABLE) from None
        row["outcome"] = "finished" if ok else "failed"
        row["error_type"] = error_type
        name = kept_programs.kept_name(row["code_sha256"])
        if ok and (kept_programs.store_root() / f"{name}@{kept_programs.VERSION}.json").is_file():
            row["kept_name"] = name
        return ok, value, None if ok else runner.failure_text(error_type, error_line, error_shape)

    def _write_outputs(self) -> None:
        """Replace the direct arm's two files, then programs.json (value-free)."""
        super()._write_outputs()
        text = json.dumps({"programs": self._programs}, indent=2, sort_keys=True) + "\n"
        try:
            store._replace_atomically(
                self._out / self.PROGRAMS_NAME, text.encode("utf-8"), mode=0o600
            )
        except OSError:
            raise DirectArmError(DirectArmError.Reason.OUTPUT_UNWRITABLE) from None
