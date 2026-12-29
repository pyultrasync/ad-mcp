"""The store lookup judges configured-upstream dependencies by the rule run-operation applies.

Hermetic: no subprocess and no network. Every upstream is an in-process fake behind
``list_upstream_tools.open_spec``, and every path is under tmp_path.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from test_promotion_events import _event
from test_promotion_upstream_deps import (
    _NAME,
    _OTHER_TOOL,
    _VERSION,
    TOOL,
    _config,
    _pin,
    _store_op,
)
from test_run_operation import _argv, _events, _exit_code
from test_run_operation_named_upstreams import _ARG, _dependency, _operation

from ad_mcp import (
    cli,
    discovered_admission,
    external_config,
    http_transport,
    list_upstream_tools,
    lookup_drift,
    promotion_events,
    runner,
    store,
)
from ad_mcp.discovered_admission import DiscoveredRefusal
from ad_mcp.external_admission import AdmissionReason
from ad_mcp.external_config import ConfigErrorReason


class FakeSession:
    """Lists the given tools; records and refuses every call."""

    def __init__(self, tools: list[http_transport.ListedTool], calls: list[Any]) -> None:
        self.tools = tools
        self.calls = calls

    def list_tools(self) -> list[http_transport.ListedTool]:
        return list(self.tools)

    def call(self, name: str, args: Any) -> Any:
        self.calls.append((name, args))
        raise AssertionError("no upstream call may be made")


class Fake:
    def __init__(self) -> None:
        self.tools: list[http_transport.ListedTool] = [TOOL]
        self.calls: list[Any] = []
        self.opened: list[str] = []


@pytest.fixture
def fake(monkeypatch):
    state = Fake()

    @contextlib.contextmanager
    def open_spec(spec):
        state.opened.append(spec.name)
        tools = state.tools if spec.name == "alpha" else [TOOL]
        yield FakeSession(tools, state.calls)

    monkeypatch.setattr(list_upstream_tools, "open_spec", open_spec)
    return state


_DEPS = (("alpha/fetch", None), ("beta/fetch", None))
_HASH_DEPS = (("alpha/fetch", "0" * 64), ("beta/fetch", None))
_GAMMA_DEPS = (("alpha/fetch", None), ("gamma/fetch", None))
_ANNOTATED = dataclasses.replace(TOOL, annotations={"readOnlyHint": True, "idempotentHint": True})
_PIN_MISMATCH = ("alpha/fetch", DiscoveredRefusal.PIN_MISMATCH, "discovered_pin_mismatch")
# key: (alpha's listing, alpha pinned, dependencies, excluded tool, reason, its code)
_CASES: dict[str, tuple[Any, ...]] = {
    "input_schema": ([_OTHER_TOOL], True, _DEPS, *_PIN_MISMATCH),
    "output_schema": (
        [dataclasses.replace(TOOL, output_schema={"type": "object"})], True, _DEPS, *_PIN_MISMATCH
    ),
    "annotations": ([_ANNOTATED], True, _DEPS, *_PIN_MISMATCH),
    "description": (
        [dataclasses.replace(TOOL, description="changed fetch")], True, _DEPS, "alpha/fetch",
        DiscoveredRefusal.DESCRIPTION_CHANGED, "discovered_description_changed",
    ),
    "tool_removed": (
        [], True, _DEPS, "alpha/fetch", AdmissionReason.TOOL_NOT_LISTED,
        "external_tool_not_listed",
    ),
    "pin_missing": (
        [TOOL], False, _DEPS, "alpha/fetch", DiscoveredRefusal.NOT_PINNED, "discovered_not_pinned"
    ),
    "declared_hash": (
        [TOOL], True, _HASH_DEPS, "alpha/fetch", DiscoveredRefusal.LISTING_HASH_MISMATCH,
        "discovered_listing_hash_mismatch",
    ),
    "upstream_unconfigured": (
        [TOOL], True, _GAMMA_DEPS, "gamma", ConfigErrorReason.MISSING_EXTERNAL_SERVER,
        "missing_external_server",
    ),
}
_UNCHANGED = ([TOOL], True, _DEPS)


def _setup(tmp_path: Path, monkeypatch, fake: Fake, case: tuple[Any, ...]) -> tuple[Path, Path]:
    tools, alpha_pinned, dependencies = case[:3]
    _config(tmp_path, monkeypatch)
    if alpha_pinned:
        _pin(tmp_path, "alpha")
    _pin(tmp_path, "beta")
    fake.tools = tools
    deps = [_dependency(tool, digest) for tool, digest in dependencies]
    op_path = _operation(tmp_path, deps, trust_tier="promoted_reviewed", visibility="session:s1")
    return op_path, _store_op(tmp_path, op_path)


def _lookup(root: Path) -> lookup_drift.LookupResult:
    return lookup_drift.lookup(root, "s1", upstreams=cli._promotion_upstreams)


def _list_argv(root: Path) -> list[str]:
    return ["list-operations", "--store", str(root), "--session", "s1"]


@pytest.mark.parametrize("key", sorted(_CASES))
def test_lookup_reason_equals_run_reason(tmp_path, monkeypatch, capsys, fake, key):
    """Fails if lookup's upstream exclusion reason differs from run-operation's for one case."""
    op_path, root = _setup(tmp_path, monkeypatch, fake, _CASES[key])
    tool, reason, case_code = _CASES[key][3:]
    found = _lookup(root)
    assert found.entries == []
    assert found.excluded == [lookup_drift.Excluded(_NAME, _VERSION, tool, reason)]
    assert reason.value == case_code
    capsys.readouterr()
    rec = tmp_path / "run.jsonl"
    code = _exit_code(_argv(op_path, rec, _ARG))
    if key == "upstream_unconfigured":
        assert code == 2
        assert "invalid_config: missing_external_server" in capsys.readouterr().err
    else:
        assert code == 1
        assert [e["error_type"] for e in _events(rec, "result")] == [reason.value]
    assert fake.calls == []


def test_unchanged_upstream_operation_offered(tmp_path, monkeypatch, fake):
    """Fails if an operation on two unchanged upstreams is left out of the lookup."""
    _, root = _setup(tmp_path, monkeypatch, fake, _UNCHANGED)
    found = _lookup(root)
    assert found.entries == store.find(root, "s1")
    assert len(found.entries) == 1
    assert found.excluded == []
    assert fake.calls == []


def test_shared_rule_patched_changes_both(tmp_path, monkeypatch, fake):
    """Fails if lookup and run-operation do not both read the one shared admission rule."""
    op_path, root = _setup(tmp_path, monkeypatch, fake, _UNCHANGED)

    def refuse(*args, **kwargs):
        return discovered_admission.DependencyRefusal("alpha/fetch", DiscoveredRefusal.PIN_MISMATCH)

    monkeypatch.setattr(discovered_admission, "admit_operation_dependencies", refuse)
    found = _lookup(root)
    assert found.excluded == [
        lookup_drift.Excluded(_NAME, _VERSION, "alpha/fetch", DiscoveredRefusal.PIN_MISMATCH)
    ]
    rec = tmp_path / "run.jsonl"
    assert _exit_code(_argv(op_path, rec, _ARG)) == 1
    assert [e["error_type"] for e in _events(rec, "result")] == ["discovered_pin_mismatch"]
    assert fake.calls == []


def test_cli_list_operations_reports_upstream_exclusion(tmp_path, monkeypatch, capsys, fake):
    """Fails if list-operations offers an upstream-drifted operation or omits its stderr line."""
    _, root = _setup(tmp_path, monkeypatch, fake, _CASES["declared_hash"])
    capsys.readouterr()
    cli.main(_list_argv(root))
    out, err = capsys.readouterr()
    assert json.loads(out) == []
    assert (
        "ad-mcp: list-operations: excluded: records.get_two_values@1.0.0: "
        "discovered_listing_hash_mismatch: alpha/fetch"
    ) in err.splitlines()
    assert fake.calls == []


def test_cli_no_config_opens_nothing(tmp_path, monkeypatch, capsys, fake):
    """Fails if list-operations with no upstream config opens an upstream or leaves one out."""
    _, root = _setup(tmp_path, monkeypatch, fake, _UNCHANGED)
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    capsys.readouterr()
    cli.main(_list_argv(root))
    listed = json.loads(capsys.readouterr().out)
    assert listed == store.find(root, "s1")
    assert len(listed) == 1
    assert fake.opened == []


def test_cli_transport_failure_exits_1(tmp_path, monkeypatch, capsys, fake):
    """Fails if a transport failure while listing does not end list-operations with exit 1."""
    _, root = _setup(tmp_path, monkeypatch, fake, _UNCHANGED)

    def broken(spec):
        raise http_transport.HttpTransportError("ConnectError")

    monkeypatch.setattr(list_upstream_tools, "open_spec", broken)
    capsys.readouterr()
    assert _exit_code(_list_argv(root)) == 1
    assert "ad-mcp: list-operations: transport_failed: ConnectError" in capsys.readouterr().err


def test_named_path_refuses_reviewed_without_promotion_event(tmp_path, monkeypatch, capsys, fake):
    """Fails if a named-upstream run of a reviewed operation with no promotion event is run."""
    op_path, _ = _setup(tmp_path, monkeypatch, fake, _UNCHANGED)

    def run_task(*args, **kwargs):
        raise AssertionError("run_task must not be reached")

    monkeypatch.setattr(runner, "run_task", run_task)
    rec = tmp_path / "run.jsonl"
    capsys.readouterr()
    assert _exit_code(_argv(op_path, rec, _ARG)) == 2
    assert capsys.readouterr().err.endswith(
        "contract_invalid: PROMOTED_REVIEWED_REQUIRES_PROMOTION_EVENT\n"
    )
    assert [(e["error_type"], e["detail"]) for e in _events(rec, "result")] == [
        ("contract_invalid", {"code": promotion_events.REFUSAL_REASON})
    ]
    assert fake.calls == []


def test_named_path_accepts_reviewed_with_promotion_event(tmp_path, monkeypatch, fake):
    """Fails if a named-upstream run of a reviewed operation with its promotion event is refused."""
    op_path, _ = _setup(tmp_path, monkeypatch, fake, _UNCHANGED)
    promotion_events.append(_event(json.loads(op_path.read_text())))

    class _Reached(Exception):
        pass

    def run_task(*args, **kwargs):
        raise _Reached

    monkeypatch.setattr(runner, "run_task", run_task)
    with pytest.raises(_Reached):
        cli.main(_argv(op_path, tmp_path / "run.jsonl", _ARG))
