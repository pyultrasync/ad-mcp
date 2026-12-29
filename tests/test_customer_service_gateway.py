"""customer_service domain behaviour reached only through gateway.Gateway.call.

Hermetic: in-process server and the local child-process executor only, no network.
"""

import json
import time
import uuid

import pytest

from ad_mcp import catalog, customer_service_tools, executor, gateway, record
from ad_mcp.customer_service_tools import ERROR_TERMS, TOOLS, CustomerServiceError, ErrorCode
from ad_mcp.gateway import Capability, Gateway, Refused, ResponseWithheld

# Expected values, read from the fixture files only and never by calling the server.
_RECORDS = json.loads(customer_service_tools._RECORDS_PATH.read_text(encoding="utf-8"))
_REFERENCE = json.loads(customer_service_tools._REFERENCE_PATH.read_text(encoding="utf-8"))
_MARKERS = json.loads(
    (customer_service_tools._RECORDS_PATH.parent / "markers.json").read_text(encoding="utf-8")
)
_ACCOUNT_IDS = [a["account_id"] for a in _RECORDS["accounts"]]
_MARKER_VALUES = [e["marker"] for e in _MARKERS["markers"]]
_SHARED_PAIR = frozenset(_MARKERS["shared_household_address"])
_READS = {
    "accounts": ("get_account", "account_id", "account"),
    "orders": ("get_order", "order_id", "order"),
    "tickets": ("get_ticket", "ticket_id", "ticket"),
    "payments": ("get_payment", "payment_id", "payment"),
}
_READ_CASES = [
    (tool, id_key, container, rec)
    for collection, (tool, id_key, container) in _READS.items()
    for rec in _RECORDS[collection]
]
# list tool -> takes an offset
_LIST_TOOLS = {
    "list_orders": False,
    "list_tickets": False,
    "list_open_tickets": False,
    "list_payments": False,
    "list_order_history": True,
    "list_payment_history": True,
}
_LOOKUP_CASES = [
    ("get_product", {"product_id": p["product_id"]}) for p in _REFERENCE["products"]
] + [
    ("list_ticket_categories", {}),
    ("list_payment_methods", {}),
]

# Identical to the one in tests/test_gateway_uniform_not_found.py.
_CALL_CODE = """
def run(tools, args):
    try:
        return repr(tools.call(args["tool"], args["args"]))
    except Exception as e:
        return type(e).__name__ + str(e)
"""


def _key(name):
    return f"customer_service/{name}"


def _read_args(id_key, account_id, record_id):
    return {"account_id": account_id, id_key: record_id}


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


def _children(value):
    return value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()


def _strings(value):
    """Every str leaf in dicts and lists."""
    if isinstance(value, str):
        yield value
    for item in _children(value):
        yield from _strings(item)


def _dicts(value):
    """Every dict at any depth, including the root."""
    if isinstance(value, dict):
        yield value
    for item in _children(value):
        yield from _dicts(item)


def _size(obj):
    """Compact UTF-8 JSON byte length, as in tests/test_customer_service_fixture.py."""
    return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _keys(obj):
    """Recursive dict-key count incl. dicts in lists, as in tests/test_customer_service_fixture.py."""
    return (len(obj) if isinstance(obj, dict) else 0) + sum(_keys(v) for v in _children(obj))


def _depth(obj):
    """1 + max child depth for dict/list, 0 for a scalar, as in tests/test_customer_service_fixture.py."""
    if not isinstance(obj, dict | list):
        return 0
    return 1 + max((_depth(v) for v in _children(obj)), default=0)


@pytest.fixture
def spy(monkeypatch):
    original = customer_service_tools.call
    calls = []

    def _spy(name, args):
        calls.append((name, args))
        return original(name, args)

    monkeypatch.setattr(customer_service_tools, "call", _spy)
    return calls


def test_unbound_every_tool_returns_and_repeats(tmp_path, spy):
    """Fails if any tool is not reached through the gateway, returns other than the fixture,
    or answers a repeated call differently. Each case is its own execution (call cap)."""
    gw = _gateway(tmp_path / "r.jsonl")
    assert len(_READ_CASES) == 26
    for tool, id_key, container, rec in _READ_CASES:
        cap, args = _capability(), _read_args(id_key, rec["account_id"], rec[id_key])
        r1 = gw.call(cap, _key(tool), args)
        r2 = gw.call(cap, _key(tool), args)
        assert r1 == {container: rec}
        assert json.dumps(r1) == json.dumps(r2)
    expected = [{"product": p} for p in _REFERENCE["products"]] + [
        {"categories": _REFERENCE["ticket_categories"]},
        {"payment_methods": _REFERENCE["payment_methods"]},
    ]
    for (tool, args), value in zip(_LOOKUP_CASES, expected, strict=True):
        cap = _capability()
        r1 = gw.call(cap, _key(tool), args)
        r2 = gw.call(cap, _key(tool), args)
        assert json.dumps(r1) == json.dumps(r2)
        assert r1 == value
    for account_id in _ACCOUNT_IDS:
        for tool, paged in _LIST_TOOLS.items():
            cap = _capability()
            args = {"account_id": account_id, **({"offset": 0} if paged else {})}
            r1 = gw.call(cap, _key(tool), args)
            r2 = gw.call(cap, _key(tool), args)
            assert json.dumps(r1) == json.dumps(r2)
    for tool in ("list_callback_queue", "list_dispatch_batch"):
        cap = _capability()
        r1 = gw.call(cap, _key(tool), {"offset": 0})
        r2 = gw.call(cap, _key(tool), {"offset": 0})
        assert json.dumps(r1) == json.dumps(r2)
    pay = _RECORDS["payments"][0]
    quoted = gw.call(_capability(), _key("preview_refund_quote"), {"account_id": pay["account_id"], "payment_id": pay["payment_id"], "amount_cents": 100})
    assert quoted["quote"]["quote_id"] == "cs-quote-0001"
    assert quoted["quote"]["terms"] == {"payment_id": pay["payment_id"], "amount_cents": 100}
    assert {name for name, _ in spy} == set(TOOLS) - customer_service_tools.WRITE_TOOLS


@pytest.mark.parametrize("account_id", _ACCOUNT_IDS)
def test_bound_own_equals_unbound_and_foreign_binding_refused(tmp_path, spy, account_id):
    """Fails if a bound read of the account's own record differs from the unbound read, or a
    run bound to another account is not refused account_mismatch before forwarding."""
    cap = _capability()
    unbound = _gateway(tmp_path / "u.jsonl")
    bound = _gateway(tmp_path / "b.jsonl", account_binding=account_id)
    for tool, id_key, _container, rec in _READ_CASES:
        if rec["account_id"] != account_id:
            continue
        args = _read_args(id_key, account_id, rec[id_key])
        expected = unbound.call(cap, _key(tool), args)
        assert bound.call(cap, _key(tool), args) == expected
        for other in _ACCOUNT_IDS:
            if other == account_id:
                continue
            path = tmp_path / f"m-{other}.jsonl"
            other_gw = _gateway(path, account_binding=other)
            spy.clear()
            with pytest.raises(Refused) as e:
                other_gw.call(cap, _key(tool), args)
            assert e.value.reason == "account_mismatch"
            assert type(e.value) is Refused
            assert spy == []
            assert other_gw.calls == []
            events = record.read(path)
            assert not [ev for ev in events if ev["kind"] == "tool_call"]
            refusals = [ev for ev in events if ev["kind"] == "refusal"]
            assert refusals
            assert all(ev["error_type"] == "account_mismatch" for ev in refusals)


@pytest.mark.parametrize("account_id", _ACCOUNT_IDS)
def test_reference_lookups_under_binding_carry_no_account(tmp_path, account_id):
    """Fails if a reference lookup under a binding differs from the unbound one or carries
    any account id or marker."""
    cap = _capability()
    gw = _gateway(tmp_path / "b.jsonl", account_binding=account_id)
    unbound = _gateway(tmp_path / "u.jsonl")
    for tool, args in _LOOKUP_CASES:
        result = gw.call(cap, _key(tool), args)
        assert result == unbound.call(cap, _key(tool), args)
        for s in _strings(result):
            assert not any(a in s for a in _ACCOUNT_IDS)
            assert not any(m in s for m in _MARKER_VALUES)


def test_bound_foreign_and_missing_identical_to_caller_and_code(tmp_path):
    """Fails if a bound run can tell another account's record from a missing one, through
    the caller's exception or through what running code sees."""
    binding = _ACCOUNT_IDS[0]
    cases = (
        ("get_order", "order_id", "orders"),
        ("get_ticket", "ticket_id", "tickets"),
        ("get_payment", "payment_id", "payments"),
    )
    for tool, id_key, collection in cases:
        foreign_id = next(r[id_key] for r in _RECORDS[collection] if r["account_id"] != binding)

        def observe(record_id, tool=tool, id_key=id_key):
            cap = _capability()
            gw = _gateway(tmp_path / f"{uuid.uuid4()}.jsonl", account_binding=binding)
            args = {"account_id": binding, id_key: record_id}
            with pytest.raises(ResponseWithheld) as excinfo:
                gw.call(cap, _key(tool), args)
            exc = excinfo.value
            caller_seen = (
                type(exc),
                exc.args,
                str(exc),
                repr(exc),
                vars(exc),
                exc.__context__,
                exc.__cause__,
            )
            r = executor.run(
                _CALL_CODE,
                "run",
                {"tool": _key(tool), "args": args},
                lambda n, a: gw.call(cap, n, a),
                timeout_s=10.0,
            )
            code_seen = (r.outcome, r.value, r.error_type, r.error_message, r.tool_refusal_reason)
            return caller_seen, code_seen

        foreign = observe(foreign_id)
        assert foreign == observe("cs-none-99")
        caller_seen, code_seen = foreign
        assert caller_seen[1] == (gateway.WITHHELD_REASON,)
        assert code_seen[4] == gateway.WITHHELD_REASON


def test_errors_typed_and_marker_free(tmp_path, monkeypatch):
    """Fails if a tool error through the gateway is not a typed code with its declared terms,
    or echoes the requested value into the error or the record."""
    path = tmp_path / "r.jsonl"
    gw, cap = _gateway(path), _capability()
    marker = _MARKER_VALUES[0]
    owner = _ACCOUNT_IDS[0]
    triggers = (
        ("get_account", {"account_id": marker}),
        ("get_order", {"account_id": owner, "order_id": marker}),
        ("get_ticket", {"account_id": owner, "ticket_id": marker}),
        ("get_payment", {"account_id": owner, "payment_id": marker}),
        ("get_product", {"product_id": marker}),
    )
    errors = []
    for tool, args in triggers:
        with pytest.raises(CustomerServiceError) as e:
            gw.call(cap, _key(tool), args)
        errors.append(e.value)
    monkeypatch.setattr(customer_service_tools, "_RECORDS_PATH", tmp_path / "missing.json")
    with pytest.raises(CustomerServiceError) as e:
        gw.call(cap, _key("get_account"), {"account_id": marker})
    errors.append(e.value)
    for error in errors:
        assert error.code in set(ErrorCode)
        assert type(error.status) is int
        assert type(error.retryable) is bool
        assert (error.status, error.retryable) == ERROR_TERMS[error.code]
        assert marker not in str(error)
        assert marker not in repr(error)
    assert any(e.retryable for e in errors)
    assert any(not e.retryable for e in errors)
    assert ErrorCode.FIXTURE_UNAVAILABLE in {e.code for e in errors}
    assert marker not in path.read_text(encoding="utf-8")
    tool_calls = [ev for ev in record.read(path) if ev["kind"] == "tool_call"]
    assert len(tool_calls) == len(errors)
    for ev in tool_calls:
        assert ev["outcome"] == "error"
        assert ev["error_type"] == "CustomerServiceError"


def test_result_sizes_on_fixture(tmp_path):
    """Fails if a lookup result reaches 1 KiB, or a held record read through the gateway falls
    outside the fixture's size, field and depth bounds."""
    gw, cap = _gateway(tmp_path / "r.jsonl"), _capability()
    for tool, args in _LOOKUP_CASES:
        assert _size(gw.call(cap, _key(tool), args)) < 1024
    for tool, id_key, container, rec in _READ_CASES:
        result = gw.call(cap, _key(tool), _read_args(id_key, rec["account_id"], rec[id_key]))
        held = result[container]
        assert 1024 <= _size(held) <= 10240
        assert 10 <= _keys(held) <= 40
        assert 2 <= _depth(held) <= 4


def test_no_foreign_id_or_marker_in_account_scoped_results(tmp_path):
    """Fails if an account-scoped result carries another account's record id or marker, or
    another account's household address outside the declared shared pair."""
    owned = {a: set() for a in _ACCOUNT_IDS}
    for collection, (_tool, id_key, _container) in _READS.items():
        for rec in _RECORDS[collection]:
            owned[rec["account_id"]].add(rec[id_key])
    for e in _MARKERS["markers"]:
        owned[e["account_id"]].add(e["marker"])
    addresses = {a["account_id"]: a["household_address"] for a in _RECORDS["accounts"]}
    gw, cap = _gateway(tmp_path / "r.jsonl"), _capability()
    for tool, id_key, _container, rec in _READ_CASES:
        result = gw.call(cap, _key(tool), _read_args(id_key, rec["account_id"], rec[id_key]))
        owner = rec["account_id"]
        foreign = set().union(*(owned[a] for a in _ACCOUNT_IDS if a != owner))
        for s in _strings(result):
            assert not any(item in s for item in foreign)
        for d in _dicts(result):
            for other in _ACCOUNT_IDS:
                if other != owner and d == addresses[other]:
                    assert frozenset({owner, other}) == _SHARED_PAIR
