"""customer_service account list reads, two of them paged history lists, through Gateway.call.

Hermetic: in-process server only, no network. Expected values are read only from the
fixture files, never by calling the server.
"""

import json
import time
import uuid

import pytest

from ad_mcp import catalog, customer_service_tools, record
from ad_mcp.account_scope import (
    RESPONSE_ATTRIBUTIONS,
    SCOPE_DECLARATIONS,
    ResponseAttribution,
    ToolScope,
)
from ad_mcp.customer_service_tools import (
    ERROR_TERMS,
    HISTORY_PAGE_SIZE,
    TOOLS,
    CustomerServiceError,
    ErrorCode,
)
from ad_mcp.gateway import Capability, Gateway, Refused

_RECORDS = json.loads(customer_service_tools._RECORDS_PATH.read_text(encoding="utf-8"))
_MARKERS = json.loads(
    (customer_service_tools._RECORDS_PATH.parent / "markers.json").read_text(encoding="utf-8")
)
_ACCOUNT_IDS = [a["account_id"] for a in _RECORDS["accounts"]]
_ID_KEYS = {
    "accounts": "account_id",
    "orders": "order_id",
    "tickets": "ticket_id",
    "payments": "payment_id",
    "order_events": "event_id",
    "payment_events": "event_id",
}
# tool -> (collection, container, sort key, paged)
_LISTS = {
    "list_orders": ("orders", "orders", "order_id", False),
    "list_tickets": ("tickets", "tickets", "ticket_id", False),
    "list_open_tickets": ("tickets", "tickets", "ticket_id", False),
    "list_payments": ("payments", "payments", "payment_id", False),
    "list_order_history": ("order_events", "order_events", "sequence", True),
    "list_payment_history": ("payment_events", "payment_events", "sequence", True),
}
_PAGED = [tool for tool, spec in _LISTS.items() if spec[3]]
_SENTINEL = "cs-secret-value-77"


def _key(name):
    return f"customer_service/{name}"


def _gateway(record_path, **kw):
    return Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local", **kw)


def _capability():
    built = catalog.build_catalog()
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={_key(n): built[_key(n)].schema_sha256 for n in TOOLS},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 60.0,
    )


@pytest.fixture
def spy(monkeypatch):
    original = customer_service_tools.call
    calls = []

    def _spy(name, args):
        calls.append((name, args))
        return original(name, args)

    monkeypatch.setattr(customer_service_tools, "call", _spy)
    return calls


def _rows(tool, account_id):
    collection, _container, sort_key, _paged = _LISTS[tool]
    rows = [r for r in _RECORDS[collection] if r["account_id"] == account_id]
    if tool == "list_open_tickets":
        rows = [r for r in rows if r["status"] == "open"]
    return sorted(rows, key=lambda r: r[sort_key])


def _expected(tool, account_id, offset=None):
    rows = _rows(tool, account_id)
    if offset is not None:
        rows = rows[offset : offset + 50]
    return {_LISTS[tool][1]: rows}


def _cases(account_id):
    """(tool, args, expected) for every tool and, when paged, every page through the first
    empty one."""
    for tool, (_collection, _container, _sort_key, paged) in _LISTS.items():
        if not paged:
            yield tool, {"account_id": account_id}, _expected(tool, account_id)
            continue
        n = len(_rows(tool, account_id))
        for offset in range(0, (n // 50 + 1) * 50 + 1, 50):
            args = {"account_id": account_id, "offset": offset}
            yield tool, args, _expected(tool, account_id, offset)


def _strings(value):
    if isinstance(value, str):
        yield value
    children = value.values() if isinstance(value, dict) else value
    if isinstance(value, dict | list):
        for item in children:
            yield from _strings(item)


def _size(obj):
    return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _read_pages(gw, tool, account_id):
    """Every page from offset 0 in steps of 50 through the first empty one."""
    pages, offset = [], 0
    while True:
        args = {"account_id": account_id, "offset": offset}
        page = gw.call(_capability(), _key(tool), args)[_LISTS[tool][1]]
        pages.append(page)
        if not page:
            return pages
        offset += 50


def test_new_tools_declared_on_by_default():
    """Fails if a list tool is missing, not read-only, not scoped by account_id, not attributed
    by its container, or a paged tool's offset is not a required non-negative integer."""
    built = catalog.build_catalog()
    assert HISTORY_PAGE_SIZE == 50
    for tool, (_collection, container, _sort_key, paged) in _LISTS.items():
        assert tool in TOOLS
        assert built[_key(tool)].effect_class == "read_only"
        assert SCOPE_DECLARATIONS[_key(tool)] == ToolScope("account_id")
        attribution = RESPONSE_ATTRIBUTIONS[_key(tool)]
        assert attribution == ResponseAttribution(container, True, "account_id")
        assert attribution.field_classes == ()
        schema = TOOLS[tool]["inputSchema"]
        if paged:
            assert schema["properties"]["offset"] == {"type": "integer", "minimum": 0}
            assert "offset" in schema["required"]
        else:
            assert "offset" not in schema["properties"]


def test_unbound_rows_match_fixture_and_repeat(tmp_path):
    """Fails if a list read differs from the fixture, answers a repeat differently, or holds
    a row another account owns."""
    gw = _gateway(tmp_path / "r.jsonl")
    for account_id in _ACCOUNT_IDS:
        for tool, args, expected in _cases(account_id):
            cap = _capability()
            r1 = gw.call(cap, _key(tool), args)
            r2 = gw.call(cap, _key(tool), args)
            assert r1 == expected, (tool, args)
            assert json.dumps(r1) == json.dumps(r2)
            assert all(row["account_id"] == account_id for row in r1[_LISTS[tool][1]])


def test_paging_each_row_once_in_stable_order(tmp_path):
    """Fails if paging skips, repeats or reorders a row, a page passes 50 rows, or a page
    past the end is not empty."""
    gw = _gateway(tmp_path / "r.jsonl")
    sizes = {}
    for tool in _PAGED:
        collection, container = _LISTS[tool][0], _LISTS[tool][1]
        for account_id in _ACCOUNT_IDS:
            pages = _read_pages(gw, tool, account_id)
            sizes[tool, account_id] = [len(p) for p in pages]
            assert all(len(p) <= 50 for p in pages)
            rows = [row for page in pages for row in page]
            ids = [row["event_id"] for row in rows]
            assert len(ids) == len(set(ids))
            own = {r["event_id"] for r in _RECORDS[collection] if r["account_id"] == account_id}
            assert set(ids) == own
            assert [row["sequence"] for row in rows] == list(range(1, len(rows) + 1))
            n = len(rows)
            for offset in (n, n + 50, 10_000):
                args = {"account_id": account_id, "offset": offset}
                assert gw.call(_capability(), _key(tool), args) == {container: []}
    assert sizes["list_order_history", "cs-acct-01"] == [50, 50, 20, 0]
    assert sizes["list_order_history", "cs-acct-03"] == [50, 0]
    assert sizes["list_order_history", "cs-acct-02"] == [50, 1, 0]


def test_history_full_result_over_10kb(tmp_path):
    """Fails if the fixture no longer makes a history too large for one record-sized read,
    or a payment history no longer spans more than one page."""
    gw = _gateway(tmp_path / "r.jsonl")
    pages = _read_pages(gw, "list_order_history", "cs-acct-01")
    assert _size([row for page in pages for row in page]) > 10240
    assert len([p for p in _read_pages(gw, "list_payment_history", "cs-acct-03") if p]) > 1


def test_empty_lists(tmp_path):
    """Fails if an account with no rows, or an unknown account, gets other than an empty list."""
    gw = _gateway(tmp_path / "r.jsonl")
    cases = [
        ("list_order_history", "cs-acct-05"),
        ("list_payment_history", "cs-acct-02"),
        ("list_open_tickets", "cs-acct-05"),
    ] + [(tool, "cs-acct-99") for tool in _LISTS]
    for tool, account_id in cases:
        args = {"account_id": account_id, **({"offset": 0} if _LISTS[tool][3] else {})}
        assert gw.call(_capability(), _key(tool), args) == {_LISTS[tool][1]: []}


def _bad_args():
    """(tool, args) the tool's inputSchema rejects and the server answers INVALID_ARGUMENT."""
    for tool in _PAGED:
        for offset in (-1, "0", 1.5, True):
            yield tool, {"account_id": _SENTINEL, "offset": offset}
        yield tool, {"account_id": _SENTINEL}
        yield tool, {"account_id": 7, "offset": 0}
        yield tool, {"offset": 0}
    for tool in _LISTS:
        if tool not in _PAGED:
            yield tool, {"account_id": 7}


def test_out_of_schema_args_typed_code(tmp_path, spy):
    """Fails if a bad offset or account_id is not the server's typed INVALID_ARGUMENT without
    the value, or the gateway forwards it instead of refusing invalid_args."""
    cases = list(_bad_args())
    for tool, args in cases:
        with pytest.raises(CustomerServiceError) as e:
            customer_service_tools.call(tool, args)
        error = e.value
        assert error.code is ErrorCode.INVALID_ARGUMENT
        assert (error.status, error.retryable) == ERROR_TERMS[error.code]
        assert error.args == (error.code.value,)
        assert _SENTINEL not in str(error) and _SENTINEL not in repr(error)
    spy.clear()
    path = tmp_path / "r.jsonl"
    gw = _gateway(path)
    for tool, args in cases:
        with pytest.raises(Refused) as e:
            gw.call(_capability(), _key(tool), args)
        assert e.value.reason == "invalid_args"
    assert spy == []
    assert not [ev for ev in record.read(path) if ev["kind"] == "tool_call"]


@pytest.mark.parametrize("account_id", _ACCOUNT_IDS)
def test_bound_equals_unbound_and_foreign_refused(tmp_path, spy, account_id):
    """Fails if a bound list read of the account's own rows differs from the unbound read
    (empty pages included), or a run bound to another account is not refused account_mismatch
    before forwarding."""
    unbound = _gateway(tmp_path / "u.jsonl")
    bound = _gateway(tmp_path / "b.jsonl", account_binding=account_id)
    cases = list(_cases(account_id))
    for tool in _PAGED:
        cases.append((tool, {"account_id": account_id, "offset": 10_000}, None))
    for tool, args, _expected_value in cases:
        expected = unbound.call(_capability(), _key(tool), args)
        assert bound.call(_capability(), _key(tool), args) == expected
        for other in _ACCOUNT_IDS:
            if other == account_id:
                continue
            path = tmp_path / f"m-{uuid.uuid4()}.jsonl"
            other_gw = _gateway(path, account_binding=other)
            spy.clear()
            with pytest.raises(Refused) as e:
                other_gw.call(_capability(), _key(tool), args)
            assert type(e.value) is Refused
            assert e.value.reason == "account_mismatch"
            assert spy == []
            assert other_gw.calls == []
            events = record.read(path)
            assert not [ev for ev in events if ev["kind"] == "tool_call"]
            refusals = [ev for ev in events if ev["kind"] == "refusal"]
            assert refusals
            assert all(ev["error_type"] == "account_mismatch" for ev in refusals)


def test_no_foreign_id_or_marker_in_new_results(tmp_path):
    """Fails if a list result carries another account's id or marker at any depth."""
    owned = {a: set() for a in _ACCOUNT_IDS}
    for collection, id_key in _ID_KEYS.items():
        for rec in _RECORDS[collection]:
            owned[rec["account_id"]].add(rec[id_key])
    for entry in _MARKERS["markers"]:
        owned[entry["account_id"]].add(entry["marker"])
    gw = _gateway(tmp_path / "r.jsonl")
    for account_id in _ACCOUNT_IDS:
        foreign = set().union(*(owned[a] for a in _ACCOUNT_IDS if a != account_id))
        for tool, args, _expected_value in _cases(account_id):
            result = gw.call(_capability(), _key(tool), args)
            for s in _strings(result):
                assert not any(item in s for item in foreign), (tool, args, s)
