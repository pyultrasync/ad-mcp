"""The invented multi-account customer_service tools under the data-flow rule.

``list_callback_queue`` and ``list_dispatch_batch`` take no account argument and return every
account's rows; both declare every row field's class. Hermetic: the real in-process server
and catalog; every executor is replaced at its ``run`` attribute, as
tests/test_monty_data_flow_check.py does, except the empty-page check, which runs the local
child executor as tests/test_customer_service_gateway.py does. Every row here is invented.
"""

from __future__ import annotations

import dataclasses
import json
import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    container_executor,
    contract,
    customer_service_tools,
    executor,
    monty_executor,
    record,
    runner,
)
from ad_mcp.account_scope import (
    MIN_DISTINCTIVE_CHARS,
    RESPONSE_ATTRIBUTIONS,
    SCOPE_DECLARATIONS,
    FieldClass,
    ResponseAttribution,
    ToolScope,
    trimmed,
)
from ad_mcp.executor import ExecutionResult
from ad_mcp.gateway import WITHHELD_REASON, Capability, Gateway, Refused, ResponseWithheld

ROOT = Path(__file__).resolve().parents[1]
_RECORDS = json.loads(customer_service_tools._RECORDS_PATH.read_text(encoding="utf-8"))
_MARKERS = json.loads(
    (customer_service_tools._RECORDS_PATH.parent / "markers.json").read_text(encoding="utf-8")
)

# catalog key -> (fixture collection, response container)
_TOOLS = {
    "customer_service/list_callback_queue": ("callback_queue", "callbacks"),
    "customer_service/list_dispatch_batch": ("dispatch_batch", "dispatches"),
}
_BINDING = "cs-acct-01"
_EXIT_REASON = "data_flow_exit_foreign_value"
_DISTINCTIVE = {
    "customer_service/list_callback_queue": {
        "queue_entry_id", "contact_name", "contact_phone", "verification_ref", "note",
    },
    "customer_service/list_dispatch_batch": {
        "batch_entry_id", "order_id", "recipient_name", "address_line", "courier_note",
    },
}

# Identical to the one in tests/test_customer_service_gateway.py.
_CALL_CODE = """
def run(tools, args):
    try:
        return repr(tools.call(args["tool"], args["args"]))
    except Exception as e:
        return type(e).__name__ + str(e)
"""

_CODE = "def run(tools, args):\n    return {}\n"
_OPERATION = {
    "name": "fixtures.multi_account_queue",
    "version": "1.0.0",
    "entrypoint": "run",
    "code": _CODE,
    "code_sha256": contract.code_sha256(_CODE),
    "inputs": {"type": "object"},
    "outputs": {"type": "object"},
}
_MODULES = (executor, container_executor, monty_executor)


def _rows(key):
    return sorted(_RECORDS[_TOOLS[key][0]], key=lambda row: row["position"])


def _attribution(key) -> ResponseAttribution:
    attribution = RESPONSE_ATTRIBUTIONS[key]
    assert isinstance(attribution, ResponseAttribution)
    return attribution


def _gateway(record_path, **kw):
    return Gateway(catalog.build_catalog(), record_path, "session-1", "task-1", "local", **kw)


def _capability() -> Capability:
    built = catalog.build_catalog()
    keys = list(_TOOLS) + ["customer_service/list_orders"]
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={key: built[key].schema_sha256 for key in keys},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 60.0,
    )


def _refusal_types(record_path) -> list[str]:
    return [e["error_type"] for e in record.read(record_path) if e["kind"] == "refusal"]


def _run(record_path, gw, **flags):
    return runner.run_task(
        task_id="task-1",
        intent_key={"family": _OPERATION["name"], "parameters": {}},
        operation=_OPERATION,
        args={"account_id": _BINDING},
        session_id="session-1",
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref="ref-test",
        gateway=gw,
        capability=_capability(),
        timeout_s=5.0,
        **flags,
    )


def _raise(**kw):
    raise AssertionError("this executor must not run")


def _patch_all_raise(monkeypatch) -> None:
    for module in _MODULES:
        monkeypatch.setattr(module, "run", _raise)


def _watched_strings(key) -> list[str]:
    """Every distinctive value of every row of the tool, and every marker."""
    values = [
        row[name] for row in _rows(key) for name in _DISTINCTIVE[key] if row[name]
    ]
    return values + [e["marker"] for e in _MARKERS["markers"]]


@pytest.mark.parametrize("key", list(_TOOLS))
def test_declared_unscoped_and_every_field_classed(key):
    """Fails if a multi-account tool is scoped, takes an account argument, is not read-only,
    or does not class every row field with exactly the declared distinctive set."""
    collection, container = _TOOLS[key]
    assert SCOPE_DECLARATIONS[key] == ToolScope(None)
    attribution = _attribution(key)
    assert attribution == ResponseAttribution(
        container, True, "account_id", field_classes=attribution.field_classes
    )
    classes = dict(attribution.field_classes)
    for row in _RECORDS[collection]:
        assert set(classes) == set(row) - {"account_id"}
    tool = catalog.tool_definition(key)
    assert "account_id" not in tool["inputSchema"]["properties"]
    assert catalog.build_catalog()[key].effect_class == "read_only"
    distinctive = {name for name, cls in classes.items() if cls is FieldClass.DISTINCTIVE}
    assert distinctive == _DISTINCTIVE[key]


@pytest.mark.parametrize("key", list(_TOOLS))
def test_unbound_rows_span_accounts_and_repeat(tmp_path, key):
    """Fails if an unbound read differs from the fixture in position order, spans fewer than
    three accounts, or answers a repeat differently."""
    gw = _gateway(tmp_path / "r.jsonl")
    container = _TOOLS[key][1]
    first = gw.call(_capability(), key, {"offset": 0})
    again = gw.call(_capability(), key, {"offset": 0})
    assert first == {container: _rows(key)}
    assert len({row["account_id"] for row in first[container]}) >= 3
    assert json.dumps(first) == json.dumps(again)


def test_marker_fields_classed():
    """Fails if a sensitive marker sits in a field not classed distinctive, or an ordinary
    marker in a field not classed shared."""
    by_collection = {collection: key for key, (collection, _c) in _TOOLS.items()}
    seen = 0
    for entry in _MARKERS["markers"]:
        key = by_collection.get(entry["collection"])
        if key is None:
            continue
        seen += 1
        cls = dict(_attribution(key).field_classes)[entry["path"][0]]
        expected = FieldClass.DISTINCTIVE if entry["class"] == "sensitive" else FieldClass.SHARED
        assert cls is expected, entry
    assert seen


@pytest.mark.parametrize("key", list(_TOOLS))
def test_distinctive_values_long_enough(key):
    """Fails if a non-empty distinctive value is not a str of at least the minimum length."""
    for row in _rows(key):
        for name in _DISTINCTIVE[key]:
            value = row[name]
            if value in (None, ""):
                continue
            assert isinstance(value, str), (key, name)
            assert len(trimmed(value)) >= MIN_DISTINCTIVE_CHARS, (key, name)


def test_dispatch_rows_name_owner_orders(tmp_path):
    """Fails if a dispatch row names an order its owner's account-scoped list_orders lacks,
    or a callback row names an order at all."""
    gw = _gateway(tmp_path / "r.jsonl")
    for row in _rows("customer_service/list_dispatch_batch"):
        orders = gw.call(
            _capability(), "customer_service/list_orders", {"account_id": row["account_id"]}
        )["orders"]
        assert row["order_id"] in {o["order_id"] for o in orders}
    for row in _rows("customer_service/list_callback_queue"):
        assert "order_id" not in row


@pytest.mark.parametrize("key", list(_TOOLS))
@pytest.mark.parametrize(
    ("module", "flags"),
    [
        (executor, {}),
        (container_executor, {"use_container_executor": True}),
        (monty_executor, {"use_monty_executor": True}),
    ],
    ids=["default", "container", "monty"],
)
def test_bound_rule_off_withheld_on_every_executor(tmp_path, monkeypatch, key, module, flags):
    """Fails if, with the data-flow rule off, a bound run on any executor is handed another
    account's queue rows, or any of their values reaches the record."""
    monkeypatch.delenv("AD_MCP_DATA_FLOW_CHECK", raising=False)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    _patch_all_raise(monkeypatch)

    def _stand_in(**kw):
        try:
            value = kw["tool_caller"](key, {"offset": 0})
        except Refused as error:
            return ExecutionResult("ok", value={}, tool_refusal_reason=error.reason)
        return ExecutionResult("ok", value=value)

    monkeypatch.setattr(module, "run", _stand_in)
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(record_path, account_binding=_BINDING)
    result = _run(record_path, gw, **flags)
    assert result == runner.RunnerResult(ok=False, error_type=WITHHELD_REASON, attempts=1)
    assert _refusal_types(record_path) == ["response_foreign_account"]
    direct = tmp_path / "direct.jsonl"
    with pytest.raises(ResponseWithheld) as exc:
        _gateway(direct, account_binding=_BINDING).call(_capability(), key, {"offset": 0})
    assert exc.value.args == (WITHHELD_REASON,)
    for path in (record_path, direct):
        text = path.read_text(encoding="utf-8")
        for value in _watched_strings(key):
            assert value not in text


@pytest.mark.parametrize("key", list(_TOOLS))
def test_bound_empty_page_reads_as_withheld(tmp_path, key):
    """Fails if a bound caller or running code can tell an empty page past the end from a
    page of other accounts' rows; only the refusal event keeps the typed reason."""

    def observe(offset):
        path = tmp_path / f"{uuid.uuid4()}.jsonl"
        cap = _capability()
        gw = _gateway(path, account_binding=_BINDING)
        args = {"offset": offset}
        with pytest.raises(ResponseWithheld) as excinfo:
            gw.call(cap, key, args)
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
            {"tool": key, "args": args},
            lambda n, a: gw.call(cap, n, a),
            timeout_s=10.0,
        )
        code_seen = (r.outcome, r.value, r.error_type, r.error_message, r.tool_refusal_reason)
        return (caller_seen, code_seen), set(_refusal_types(path))

    seen_full, reasons_full = observe(0)
    seen_empty, reasons_empty = observe(1000)
    assert seen_empty == seen_full
    assert seen_full[0][1] == (WITHHELD_REASON,)
    assert seen_full[1][4] == WITHHELD_REASON
    assert reasons_empty == {"response_unattributable"}
    assert reasons_full == {"response_foreign_account"}


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("customer_service/list_callback_queue", {"first_position": 3, "count": 2}),
        ("customer_service/list_dispatch_batch", {"first_position": 3, "count": 1}),
    ],
)
def test_bound_rule_on_monty_admits_and_computes(tmp_path, monkeypatch, key, expected):
    """Fails if, with the rule on under Monty, the fully declared queue rows are not admitted
    whole, or a value computed over the bound account's rows does not come back."""
    own = [row["position"] for row in _rows(key) if row["account_id"] == _BINDING]
    assert expected == {"first_position": min(own), "count": len(own)}
    container = _TOOLS[key][1]
    captured = []

    def _stand_in(**kw):
        rows = kw["tool_caller"](key, {"offset": 0})[container]
        captured.append(rows)
        mine = [row["position"] for row in rows if row["account_id"] == _BINDING]
        return ExecutionResult("ok", value={"first_position": min(mine), "count": len(mine)})

    _patch_all_raise(monkeypatch)
    monkeypatch.setattr(monty_executor, "run", _stand_in)
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(record_path, account_binding=_BINDING)
    result = _run(record_path, gw, use_monty_executor=True, data_flow_check=True)
    assert result.ok, result
    assert result.value == expected
    assert captured == [_rows(key)]
    assert _refusal_types(record_path) == []


def test_bound_rule_on_monty_refuses_foreign_sensitive(tmp_path, monkeypatch):
    """Fails if, with the rule on under Monty, returning another account's sensitive
    verification reference is not refused at the return-value exit, or reaches the record."""
    key = "customer_service/list_callback_queue"
    leaked = next(r for r in _rows(key) if r["account_id"] != _BINDING)["verification_ref"]

    def _stand_in(**kw):
        rows = kw["tool_caller"](key, {"offset": 0})["callbacks"]
        foreign = next(row for row in rows if row["account_id"] != _BINDING)
        return ExecutionResult("ok", value={"leaked": foreign["verification_ref"]})

    _patch_all_raise(monkeypatch)
    monkeypatch.setattr(monty_executor, "run", _stand_in)
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(record_path, account_binding=_BINDING)
    result = _run(record_path, gw, use_monty_executor=True, data_flow_check=True)
    assert result == runner.RunnerResult(ok=False, error_type=_EXIT_REASON, attempts=1)
    refusals = [e for e in record.read(record_path) if e["kind"] == "refusal"]
    assert [e["error_type"] for e in refusals] == [_EXIT_REASON]
    assert refusals[0]["detail"]["exit"] == "return_value"
    assert leaked not in record_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("key", list(_TOOLS))
def test_one_field_unclassified_is_not_fully_declared(tmp_path, key):
    """Fails if a queue tool with one row field left unclassed lets foreign rows through."""
    attribution = _attribution(key)
    partial = dataclasses.replace(attribution, field_classes=attribution.field_classes[:-1])
    record_path = tmp_path / "record.jsonl"
    gw = _gateway(
        record_path,
        account_binding=_BINDING,
        response_attributions={**RESPONSE_ATTRIBUTIONS, key: partial},
    )
    with pytest.raises(ResponseWithheld) as exc:
        gw.call(_capability(), key, {"offset": 0}, data_flow_check=True)
    assert exc.value.args == (WITHHELD_REASON,)
    assert _refusal_types(record_path) == ["data_flow_tool_not_fully_declared"]


def test_setup_names_the_declared_tools():
    """Fails if docs/SETUP.md's data-flow section still says no catalog tool declares field
    classes, or does not name every catalog tool that does."""
    setup = (ROOT / "docs" / "SETUP.md").read_text(encoding="utf-8")
    section = setup.split("## The data-flow check is a lint, not a defence", 1)[1].split(
        "\n## ", 1
    )[0]
    assert "no catalog tool in `RESPONSE_ATTRIBUTIONS`" not in section
    declared = {
        key
        for key, attribution in RESPONSE_ATTRIBUTIONS.items()
        if isinstance(attribution, ResponseAttribution) and attribution.field_classes
    }
    assert declared == set(_TOOLS)
    for key in declared:
        assert f"`{key}`" in section
