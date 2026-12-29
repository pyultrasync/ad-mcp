"""A lookup opens only the upstreams its visible operations name, each at most once, and an
unreachable upstream leaves out only the operations that name it."""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from test_promotion_upstream_deps import _PIN_ENV, TOOL, _store_op
from test_run_operation_named_upstreams import _dependency, _operation

from ad_mcp import (
    cli,
    external_config,
    http_transport,
    list_upstream_tools,
    lookup_drift,
    store,
    tool_pins,
)
from ad_mcp.upstream_word_search import UpstreamFailure, UpstreamFailureReason

_EXAMPLE = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)


def _config3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = {
        "transport": "stdio",
        "command": sys.executable,
        "args": [],
        "tools": {"fetch": {"read_only": True}},
    }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": {"alpha": entry, "beta": entry, "gamma": entry}}))
    pins = tmp_path / "pins.json"
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv(_PIN_ENV, str(pins))
    for name in ("alpha", "beta", "gamma"):
        tool_pins.write_pins(pins, name, tool_pins.pins_of([TOOL]))


def _put(root: Path, tmp_path: Path, name: str, deps: list[str], visibility: str) -> None:
    op = json.loads(
        _operation(
            tmp_path,
            [_dependency(t) for t in deps],
            trust_tier="promoted_reviewed",
            visibility=visibility,
        ).read_text()
    )
    op["name"] = name
    store.put(root, op)


class _Spy:
    def __init__(self) -> None:
        self.opened: list[str] = []
        self.down: set[str] = set()


class _Listing:
    def list_tools(self) -> list[Any]:
        return [TOOL]


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> _Spy:
    state = _Spy()

    @contextlib.contextmanager
    def open_spec(spec: Any):
        state.opened.append(spec.name)
        if spec.name in state.down:
            raise http_transport.HttpTransportError("ConnectError")
        yield _Listing()

    monkeypatch.setattr(list_upstream_tools, "open_spec", open_spec)
    return state


def test_no_config_opens_nothing_and_returns_invented_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], spy: _Spy
) -> None:
    """Fails if list-operations with no external config opens an upstream or drops the
    invented operations."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    root = _store_op(tmp_path, _EXAMPLE)
    cli.main(["list-operations", "--store", str(root), "--session", "s1"])
    assert spy.opened == []
    names = {entry["name"] for entry in json.loads(capsys.readouterr().out)}
    assert "invoices.sum_open_amount_by_customer" in names


def test_opens_exactly_needed_subset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spy: _Spy
) -> None:
    """Fails if a lookup opens an upstream no visible operation names, or opens a needed
    upstream more than once."""
    _config3(tmp_path, monkeypatch)
    root = _store_op(tmp_path, _EXAMPLE)
    _put(root, tmp_path, "records.alpha_one", ["alpha/fetch"], "session:s1")
    _put(root, tmp_path, "records.alpha_two", ["alpha/fetch"], "session:s1")
    _put(root, tmp_path, "records.beta_hidden", ["beta/fetch"], "session:other")
    r = lookup_drift.lookup(root, "s1", upstreams=cli._lookup_upstreams())
    assert spy.opened == ["alpha"]
    assert r.excluded == []
    assert r.unreachable == []
    assert {e["name"] for e in r.entries} == {
        "records.alpha_one",
        "records.alpha_two",
        "invoices.sum_open_amount_by_customer",
    }


def test_unreachable_upstream_excludes_only_dependents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spy: _Spy
) -> None:
    """Fails if an unreachable upstream leaves out an operation that does not name it, is
    reopened, or is not reported once with its typed reason."""
    _config3(tmp_path, monkeypatch)
    spy.down.add("alpha")
    root = _store_op(tmp_path, _EXAMPLE)
    _put(root, tmp_path, "records.on_alpha", ["alpha/fetch"], "session:s1")
    _put(root, tmp_path, "records.on_alpha_beta", ["alpha/fetch", "beta/fetch"], "session:s1")
    _put(root, tmp_path, "records.on_beta", ["beta/fetch"], "session:s1")
    r = lookup_drift.lookup(root, "s1", upstreams=cli._lookup_upstreams())
    assert r.unreachable == [
        UpstreamFailure("alpha", UpstreamFailureReason.TRANSPORT_FAILED, "ConnectError")
    ]
    assert {(e.name, e.tool, e.reason) for e in r.excluded} == {
        ("records.on_alpha", "alpha", UpstreamFailureReason.TRANSPORT_FAILED),
        ("records.on_alpha_beta", "alpha", UpstreamFailureReason.TRANSPORT_FAILED),
    }
    assert {e["name"] for e in r.entries} == {
        "records.on_beta",
        "invoices.sum_open_amount_by_customer",
    }
    assert spy.opened.count("alpha") == 1


def test_unreachable_reason_value_stable() -> None:
    """Fails if the unreachable reason's recorded value changes."""
    assert UpstreamFailureReason.TRANSPORT_FAILED.value == "transport_failed"
