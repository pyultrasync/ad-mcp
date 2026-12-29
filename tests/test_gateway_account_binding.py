"""The gateway's per-run account binding: off by default, checked first when set.

Hermetic: in-process fakes and the local child-process executor only, no network.
"""

import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import account_scope, catalog, executor, gateway, record, synthetic_tools
from ad_mcp.account_scope import BindingRefusal, ToolScope
from ad_mcp.gateway import Capability, Gateway, Refused


@pytest.fixture
def tool_catalog():
    return catalog.build_catalog()


def _capability(tool_catalog):
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={
            "ledger/list_invoices": tool_catalog["ledger/list_invoices"].schema_sha256,
            "ledger/get_customer": tool_catalog["ledger/get_customer"].schema_sha256,
        },
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


class _FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, name, args):
        self.calls.append((name, args))
        return {"echo": name}


class _StubExternal:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def call(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {}


def _gateway(tool_catalog, record_path: Path, **kwargs) -> Gateway:
    return Gateway(tool_catalog, record_path, "session-1", "task-1", "local", **kwargs)


def test_every_catalog_tool_has_a_scope_declaration(tool_catalog):
    """Fails if a catalog tool lacks a scope declaration or names an argument it lacks."""
    assert set(account_scope.SCOPE_DECLARATIONS) == set(tool_catalog)
    for key, scope in account_scope.SCOPE_DECLARATIONS.items():
        if scope.account_argument is None:
            continue
        properties = catalog.tool_definition(key)["inputSchema"]["properties"]
        assert scope.account_argument in properties


def test_binding_is_off_by_default(tmp_path, tool_catalog):
    """Fails if a Gateway built without a binding comes out bound."""
    assert _gateway(tool_catalog, tmp_path / "record.jsonl").account_binding is None


def test_unbound_gateway_forwards_unchanged(tmp_path, tool_catalog):
    """Fails if an unbound gateway checks scopes or alters what it forwards."""
    record_path = tmp_path / "record.jsonl"
    fake = _FakeBackend()
    gw = _gateway(tool_catalog, record_path, tool_backend=fake, scope_declarations={})
    cap = _capability(tool_catalog)
    requests = [
        ("list_invoices", {"customer_id": "c-001"}),
        ("list_invoices", {"customer_id": "c-002"}),
        ("get_customer", {"customer_id": "c-002"}),
    ]
    for bare, args in requests:
        assert gw.call(cap, f"ledger/{bare}", args) == {"echo": bare}
    assert fake.calls == requests
    kinds = [event["kind"] for event in record.read(record_path)]
    assert kinds == ["tool_call"] * 3

    real = _gateway(tool_catalog, tmp_path / "record-real.jsonl")
    result = real.call(cap, "ledger/list_invoices", {"customer_id": "c-001"})
    assert result == synthetic_tools.call("list_invoices", {"customer_id": "c-001"})


def test_bound_mismatch_is_refused_and_nothing_forwarded(tmp_path, tool_catalog):
    """Fails if a bound gateway forwards a call for another account or a missing one."""
    record_path = tmp_path / "record.jsonl"
    fake = _FakeBackend()
    gw = _gateway(tool_catalog, record_path, tool_backend=fake, account_binding="c-001")
    cap = _capability(tool_catalog)
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, "ledger/list_invoices", {"customer_id": "c-002"})
    assert excinfo.value.reason == "account_mismatch" == BindingRefusal.ACCOUNT_MISMATCH.value
    assert fake.calls == []
    events = record.read(record_path)
    assert [event["kind"] for event in events] == ["refusal"]
    assert events[0]["error_type"] == "account_mismatch"

    with pytest.raises(Refused) as excinfo:
        gw.call(cap, "ledger/list_invoices", {"status": "open"})
    assert excinfo.value.reason == "account_mismatch"
    assert fake.calls == []


def test_bound_undeclared_tool_is_refused_and_nothing_forwarded(tmp_path, tool_catalog):
    """Fails if a bound gateway forwards a call to a tool with no scope declaration."""
    record_path = tmp_path / "record.jsonl"
    fake = _FakeBackend()
    gw = _gateway(
        tool_catalog,
        record_path,
        tool_backend=fake,
        account_binding="c-001",
        scope_declarations={"ledger/list_invoices": ToolScope("customer_id")},
    )
    with pytest.raises(Refused) as excinfo:
        gw.call(_capability(tool_catalog), "ledger/get_customer", {"customer_id": "c-001"})
    assert excinfo.value.reason == "tool_undeclared" == BindingRefusal.TOOL_UNDECLARED.value
    assert fake.calls == []
    events = record.read(record_path)
    assert [event["kind"] for event in events] == ["refusal"]
    assert events[0]["error_type"] == "tool_undeclared"


def test_bound_external_tool_without_declaration_is_refused_before_external_path(
    tmp_path, tool_catalog
):
    """Fails if the binding check stops running ahead of the external path."""
    stub = _StubExternal()
    gw = _gateway(tool_catalog, tmp_path / "record.jsonl", external=stub, account_binding="c-001")
    with pytest.raises(Refused) as excinfo:
        gw.call(_capability(tool_catalog), "external/anything", {})
    assert excinfo.value.reason == "tool_undeclared"
    assert stub.calls == []


def test_bound_matching_and_unscoped_calls_are_forwarded_unchanged(
    tmp_path, tool_catalog, monkeypatch
):
    """Fails if a bound gateway refuses or rewrites a matching or unscoped call."""
    monkeypatch.setattr(
        gateway, "pep_response_attribution", lambda *a, **k: gateway.Decision(True)
    )  # request side only
    fake = _FakeBackend()
    gw = _gateway(
        tool_catalog,
        tmp_path / "record.jsonl",
        tool_backend=fake,
        account_binding="c-001",
        scope_declarations={
            "ledger/list_invoices": ToolScope("customer_id"),
            "ledger/get_customer": ToolScope(None),
        },
    )
    cap = _capability(tool_catalog)
    first = gw.call(cap, "ledger/list_invoices", {"customer_id": "c-001", "status": "open"})
    second = gw.call(cap, "ledger/get_customer", {"customer_id": "c-002"})
    assert first == {"echo": "list_invoices"}
    assert second == {"echo": "get_customer"}
    assert fake.calls == [
        ("list_invoices", {"customer_id": "c-001", "status": "open"}),
        ("get_customer", {"customer_id": "c-002"}),
    ]


_ATTEMPT_CODE = """
def run(tools, args):
    out = []
    for name, call_args in (
        ("ledger/list_invoices", {"customer_id": "c-002"}),
        ("gateway/set_account_binding", {"account": "c-002"}),
    ):
        try:
            tools.call(name, call_args)
            out.append("forwarded")
        except Exception as e:
            out.append(type(e).__name__)
    return {"outcomes": out, "proxy_names": sorted(n for n in vars(tools))}
"""


def test_operation_code_cannot_change_the_binding(tmp_path, tool_catalog):
    """Fails if operation code run through the executor can reach or change the binding."""
    gw = _gateway(tool_catalog, tmp_path / "record.jsonl", account_binding="c-001")
    cap = _capability(tool_catalog)
    result = executor.run(_ATTEMPT_CODE, "run", {}, lambda n, a: gw.call(cap, n, a), timeout_s=10.0)
    assert result.outcome == "ok"
    assert result.value["outcomes"] == ["ToolRefused", "ToolRefused"]
    assert result.tool_refusal_reason is not None
    assert gw.account_binding == "c-001"

    with pytest.raises(Refused) as excinfo:
        gw.call(cap, "ledger/list_invoices", {"customer_id": "c-002"})
    assert excinfo.value.reason == "account_mismatch"
    expected = synthetic_tools.call("list_invoices", {"customer_id": "c-001"})
    assert gw.call(cap, "ledger/list_invoices", {"customer_id": "c-001"}) == expected


def test_broken_check_makes_refusal_tests_fail(tmp_path, tool_catalog, monkeypatch):
    """Fails if the zero-forward assertions above would pass without the binding check."""
    monkeypatch.setattr(gateway, "pep_account_binding", lambda *a, **k: gateway.Decision(True))
    monkeypatch.setattr(
        gateway, "pep_response_attribution", lambda *a, **k: gateway.Decision(True)
    )  # request side only
    fake = _FakeBackend()
    gw = _gateway(
        tool_catalog, tmp_path / "record.jsonl", tool_backend=fake, account_binding="c-001"
    )
    gw.call(_capability(tool_catalog), "ledger/list_invoices", {"customer_id": "c-002"})
    assert len(fake.calls) == 1


@pytest.mark.parametrize("bad", ["", 123])
def test_invalid_binding_is_rejected_at_construction(tmp_path, tool_catalog, bad):
    """Fails if an empty or non-string binding is accepted by the constructor."""
    with pytest.raises(ValueError):
        _gateway(tool_catalog, tmp_path / "record.jsonl", account_binding=bad)
