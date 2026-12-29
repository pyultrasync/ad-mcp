"""Blocking SendMessage and GetTask for the local A2A face, over an injected run entry.

:class:`TaskService` runs one submitted operation per blocking SendMessage through the
``run`` callable it is given, keeps the resulting task in a bounded in-memory table
(oldest inserted is evicted first) and answers GetTask from that table. A second send
while one is running is refused, never queued.

This module imports nothing from ``ad_mcp``; the run entry is injected by the caller.
Importing it has no side effects: no thread starts and no socket opens.
"""

from __future__ import annotations

import copy
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_TASK_CAPACITY: int = 64

_MODEL_WRITTEN_CODE = "model_written_code"

_STATE_BY_OUTCOME = {
    "completed": "TASK_STATE_COMPLETED",
    "failed": "TASK_STATE_FAILED",
    "refused": "TASK_STATE_REJECTED",
}

# The Part content oneof in a2a.proto.
_CONTENT_KEYS = frozenset({"text", "raw", "url", "data"})
_JSON_MEDIA_TYPE = "application/json"


class TaskError(Exception):
    """A typed A2A error: ``error_type`` names the spec error; ``message`` and ``data``
    override the standard error message and add error data when given."""

    def __init__(
        self, error_type: str, message: str | None = None, data: list | None = None
    ) -> None:
        super().__init__(error_type)
        self.error_type = error_type
        self.message = message
        self.data = data


def _new_id() -> str:
    return str(uuid.uuid4())


def _utc_millis() -> str:
    now = datetime.now(UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


class TaskService:
    """Runs one submitted operation per blocking send and keeps its task for lookup."""

    def __init__(
        self,
        *,
        run: Callable[..., Any],
        record_path: Path,
        monty_runs_generated_unreviewed: bool,
        capacity: int = DEFAULT_TASK_CAPACITY,
        new_id: Callable[[], str] = _new_id,
        now: Callable[[], str] = _utc_millis,
    ) -> None:
        if capacity < 1:
            raise ValueError(f"capacity must be at least 1, got {capacity}")
        self._run = run
        self._record_path = record_path
        self._monty_runs_generated_unreviewed = monty_runs_generated_unreviewed
        self._capacity = capacity
        self._new_id = new_id
        self._now = now
        self._tasks: OrderedDict[str, dict] = OrderedDict()
        self._run_lock = threading.Lock()
        self._table_lock = threading.Lock()

    def send(self, params: Any) -> dict:
        """Run one submitted operation and return ``{"task": Task}``."""
        if not isinstance(params, dict) or not isinstance(params.get("message"), dict):
            raise TaskError("InvalidParamsError")
        if (params.get("configuration") or {}).get("returnImmediately") is True:
            raise TaskError("UnsupportedOperationError")
        parts = params["message"].get("parts")
        if not isinstance(parts, list) or len(parts) != 1:
            raise TaskError("ContentTypeNotSupportedError")
        part = parts[0]
        if (
            not isinstance(part, dict)
            or set(part) & _CONTENT_KEYS != {"data"}
            or part.get("mediaType", _JSON_MEDIA_TYPE) != _JSON_MEDIA_TYPE
        ):
            raise TaskError("ContentTypeNotSupportedError")
        data = part["data"]
        if (
            not isinstance(data, dict)
            or set(data) - {"operation", "arguments"}
            or not isinstance(data.get("operation"), dict)
            or not isinstance(data.get("arguments", {}), dict)
        ):
            raise TaskError("InvalidParamsError")
        operation = data["operation"]
        arguments = data.get("arguments", {})
        if not self._run_lock.acquire(blocking=False):
            raise TaskError("UnsupportedOperationError")
        try:
            task = self._execute(operation, arguments)
        finally:
            self._run_lock.release()
        return {"task": copy.deepcopy(task)}

    def _execute(self, operation: dict, arguments: dict) -> dict:
        task_id = self._new_id()
        context_id = self._new_id()
        if not self._monty_runs_generated_unreviewed:
            state = _STATE_BY_OUTCOME["refused"]
            reason = _MODEL_WRITTEN_CODE
            outcome = None
        else:
            outcome = self._run(
                operation,
                arguments,
                record_path=self._record_path,
                monty_runs_generated_unreviewed=True,
            )
            state = _STATE_BY_OUTCOME[outcome.kind]
            reason = outcome.reason
        task: dict[str, Any] = {
            "id": task_id,
            "contextId": context_id,
            "status": {"state": state},
        }
        if state == "TASK_STATE_COMPLETED":
            task["artifacts"] = [
                {
                    "artifactId": self._new_id(),
                    "name": "result",
                    "parts": [{"data": outcome.value}],
                }
            ]
        else:
            task["metadata"] = {"reason": reason}
        with self._table_lock:
            self._tasks[task_id] = task
            while len(self._tasks) > self._capacity:
                self._tasks.popitem(last=False)
        return task

    def get(self, params: Any) -> dict:
        """Return the stored Task for ``params["id"]``; lookup leaves eviction order as is."""
        if not isinstance(params, dict) or not isinstance(params.get("id"), str):
            raise TaskError("InvalidParamsError")
        task_id = params["id"]
        with self._table_lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise TaskError(
                    "TaskNotFoundError",
                    message="Task not found",
                    data=[
                        {
                            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                            "reason": "TASK_NOT_FOUND",
                            "domain": "a2a-protocol.org",
                            "metadata": {"taskId": task_id, "timestamp": self._now()},
                        }
                    ],
                )
            return copy.deepcopy(task)
