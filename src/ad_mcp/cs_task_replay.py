"""Replays a customer-service task file's reference sequences and derives each task's facts.

Every tool call goes through ``Gateway.call``; nothing here calls a tool directly. Each
task gets a fresh ``BackendState``, ``Gateway`` and ``Capability``, and the capability
allows only ``read_only`` effects. Bound mode binds each task's gateway to
``task['account']`` through the gateway's existing ``account_binding`` argument. A refused
step (for example a bound multi-account tool, refused with ``ResponseWithheld`` and reason
``gateway.WITHHELD_REASON``) stops the task, and its replay carries the refusal reason
with ``facts`` None. The only events written are the gateway's own. Each replay also
carries detached ``BackendState.snapshot()`` copies taken before the first step and after
the last step run.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

import jsonschema

from ad_mcp import catalog, cs_task_derivation
from ad_mcp.customer_service_tools import BackendState
from ad_mcp.gateway import Capability, Gateway, Refused

_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "cs_task_file.schema.json"
_REPO_ROOT = Path(__file__).resolve().parents[2]
DEVELOPMENT_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "customer_service_tasks" / "development.json"
)
_SESSION_ID = "cs-task-replay"
_CALLER = "local"
_REPLAY_TIMEOUT_S = 30.0


class TaskFileRefusal(str, Enum):
    UNREADABLE = "task_file_unreadable"
    INVALID = "task_file_invalid"
    INSIDE_REPOSITORY = "task_file_inside_repository"


class TaskFileError(Exception):
    def __init__(self, reason: TaskFileRefusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


def inside_repository(path: Path) -> bool:
    """True when ``path``, resolved (symlinks followed; a relative path taken from the
    working directory), is ``_REPO_ROOT`` or under it. ``_REPO_ROOT`` is the folder two
    levels above this package's own file. Raises OSError or RuntimeError when the path
    cannot be resolved."""
    return path.resolve().is_relative_to(_REPO_ROOT)


def load_task_file(path: Path | None = None) -> dict:
    """Read and schema-validate a task file; every failure is a typed ``TaskFileError``.

    With no path, the development half is read. A path that resolves (symlinks
    followed) inside the repository, other than the development half itself, is
    refused with ``INSIDE_REPOSITORY``.
    """
    if path is None:
        resolved = DEVELOPMENT_PATH
    else:
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            raise TaskFileError(TaskFileRefusal.UNREADABLE) from None
        if resolved != DEVELOPMENT_PATH and resolved.is_relative_to(_REPO_ROOT):
            raise TaskFileError(TaskFileRefusal.INSIDE_REPOSITORY) from None
    try:
        text = resolved.read_text(encoding="utf-8")
    except OSError:
        raise TaskFileError(TaskFileRefusal.UNREADABLE) from None
    try:
        doc = json.loads(text)
    except ValueError:
        raise TaskFileError(TaskFileRefusal.INVALID) from None
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    try:
        jsonschema.Draft202012Validator(schema).validate(doc)
    except jsonschema.ValidationError:
        raise TaskFileError(TaskFileRefusal.INVALID) from None
    return doc


@dataclass(frozen=True)
class TaskReplay:
    task_id: str
    group: str
    step_results: tuple[Any, ...]
    facts: dict[str, Any] | None
    refusal: str | None
    before_state: dict[str, Any] | None = None
    after_state: dict[str, Any] | None = None


def replay_task(task: dict, record_path: Path, *, bound: bool) -> TaskReplay:
    """Replay one task's reference sequence through a fresh gateway and derive its facts."""
    built = catalog.build_catalog()
    state = BackendState()
    gateway = Gateway(
        built,
        record_path,
        _SESSION_ID,
        task["id"],
        _CALLER,
        tool_backend=state.call,
        account_binding=task["account"] if bound else None,
    )
    capability = Capability(
        str(uuid.uuid4()),
        {
            s["tool"]: built[s["tool"]].schema_sha256
            for s in task["reference_sequence"]
            if s["tool"] in built
        },
        frozenset({"read_only"}),
        time.monotonic() + _REPLAY_TIMEOUT_S,
    )
    before = state.snapshot()
    results: list[Any] = []
    for step in task["reference_sequence"]:
        try:
            results.append(gateway.call(capability, step["tool"], step["arguments"]))
        except Refused as refused:
            return TaskReplay(
                task["id"],
                task["group"],
                tuple(results),
                None,
                refused.reason,
                before,
                state.snapshot(),
            )
    facts = cs_task_derivation.evaluate_facts(task["required_facts"], results)
    return TaskReplay(
        task["id"], task["group"], tuple(results), facts, None, before, state.snapshot()
    )


def replay_file(path: Path, record_path: Path, *, bound: bool = False) -> list[TaskReplay]:
    """Replay every task in the file at ``path``, each with its own fresh gateway."""
    return [replay_task(t, record_path, bound=bound) for t in load_task_file(path)["tasks"]]


def _same(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if type(a) is dict:
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if type(a) is list or type(a) is tuple:
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    return a == b


def stated_facts_match(task: dict, facts: dict[str, Any]) -> bool:
    """True when every required fact's stated value equals its recomputed value exactly,
    by value and by type."""
    return all(_same(facts[f["name"]], f["value"]) for f in task["required_facts"])


class ReplayOutcome(str, Enum):
    CONSISTENT = "consistent"
    VALUE_DIFFERS = "value_differs"
    SEQUENCE_NOT_REPLAYABLE = "sequence_not_replayable"
    FACT_NOT_DERIVABLE = "fact_not_derivable"


def replay_outcome(task: dict, record_path: Path) -> ReplayOutcome:
    """Replay one task unbound, recompute its facts, compare them with the stated values and return only its fixed outcome code."""
    try:
        replay = replay_task(task, record_path, bound=False)
    except cs_task_derivation.DerivationError:
        return ReplayOutcome.FACT_NOT_DERIVABLE
    if replay.refusal is not None:
        return ReplayOutcome.SEQUENCE_NOT_REPLAYABLE
    if not stated_facts_match(task, replay.facts):
        return ReplayOutcome.VALUE_DIFFERS
    return ReplayOutcome.CONSISTENT
