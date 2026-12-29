"""Under an account binding, an unscoped empty list and an over-limit response the binding
would withhold reach the caller and the running code like a missing record; only the
refusal event keeps the typed reason.

Hermetic: in-process fakes, the local child-process executor and Monty only, no network.
All data is invented.
"""

import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import catalog, data_flow_exit, executor, gateway, monty_executor, record
from ad_mcp.account_scope import (
    RESPONSE_ATTRIBUTIONS,
    SCOPE_DECLARATIONS,
    FieldClass,
    ResponseAttribution,
    ResponseRefusal,
    ToolScope,
)
from ad_mcp.gateway import Capability, Gateway, Refused, ResponseWithheld

BINDING = "c-001"
_TOOL = "ledger/list_invoices"
_ARGS = {"customer_id": "c-001"}
_UNSCOPED = {**SCOPE_DECLARATIONS, _TOOL: ToolScope(None)}
_EMPTY = {"invoices": []}
_FOREIGN_ROWS = {
    "invoices": [
        {"invoice_id": "inv-x", "customer_id": "c-002", "status": "open", "amount_cents": 1}
    ]
}
_OWN_ROWS = {
    "invoices": [
        {"invoice_id": "inv-x", "customer_id": "c-001", "status": "open", "amount_cents": 1}
    ]
}
_DECLARED = {
    **RESPONSE_ATTRIBUTIONS,
    _TOOL: ResponseAttribution(
        "invoices",
        True,
        "customer_id",
        field_classes=(
            ("invoice_id", FieldClass.DISTINCTIVE),
            ("status", FieldClass.SHARED),
            ("amount_cents", FieldClass.SHARED),
        ),
    ),
}
_CUSTOMER_TOOL = "ledger/get_customer"
_FOREIGN_CUSTOMER = {
    "customer": {"customer_id": "c-002", "name": "Foreign Co", "email": "foreign@example.invalid"}
}


def _missing_error() -> LookupError:
    """A fresh error of the shape a tool raises for a record that does not exist."""
    return LookupError("unknown customer_id: c-001")


class _Backend:
    """Answers every call with a fixed response, or raises a fixed error."""

    def __init__(self, response=None, raises: Exception | None = None) -> None:
        self._response = response
        self._raises = raises

    def __call__(self, name, args):
        if self._raises is not None:
            raise self._raises
        return self._response


@pytest.fixture
def tool_catalog():
    return catalog.build_catalog()


def _capability(tool_catalog):
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={
            _TOOL: tool_catalog[_TOOL].schema_sha256,
            _CUSTOMER_TOOL: tool_catalog[_CUSTOMER_TOOL].schema_sha256,
        },
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )


def _gateway(tool_catalog, record_path: Path, **kwargs) -> Gateway:
    return Gateway(tool_catalog, record_path, "session-1", "task-1", "local", **kwargs)


def _executor_code(exc: str) -> str:
    return (
        "def run(tools, args):\n"
        "    try:\n"
        "        return tools.call(args['tool'], args['args'])\n"
        f"    except {exc} as error:\n"
        "        return {'seen': str(error)}\n"
    )


def _seen(result) -> tuple:
    return (
        result.outcome,
        result.value,
        result.error_type,
        result.error_message,
        result.tool_refusal_reason,
    )


def _observe(gw: Gateway, cap: Capability, tool: str, args: dict):
    """Everything the process code, the Monty code and the caller see of one bound call."""
    run_args = {"tool": tool, "args": args}
    process = executor.run(
        _executor_code("Exception"),
        "run",
        run_args,
        lambda n, a: gw.call(cap, n, a),
        timeout_s=10.0,
    )
    monty = monty_executor.run(
        _executor_code("PermissionError"),
        "run",
        run_args,
        lambda n, a: gw.call(cap, n, a),
        timeout_s=10.0,
    )
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, tool, args)
    exc = excinfo.value
    caller = (
        type(exc),
        exc.args,
        str(exc),
        repr(exc),
        vars(exc),
        exc.__context__,
        exc.__cause__,
    )
    return _seen(process), _seen(monty), caller


def _kinds(path: Path) -> list[str]:
    return [event["kind"] for event in record.read(path)]


def _refusal_types(path: Path) -> list[str]:
    return [e["error_type"] for e in record.read(path) if e["kind"] == "refusal"]


def test_bound_unscoped_empty_list_withheld(tmp_path, tool_catalog):
    """Fails if an unscoped tool's empty owner-named list passes a binding unwithheld."""
    path = tmp_path / "record.jsonl"
    gw = _gateway(
        tool_catalog,
        path,
        tool_backend=_Backend(_EMPTY),
        account_binding=BINDING,
        scope_declarations=_UNSCOPED,
    )
    cap = _capability(tool_catalog)
    with pytest.raises(ResponseWithheld) as excinfo:
        gw.call(cap, _TOOL, _ARGS)
    assert excinfo.value.reason == gateway.WITHHELD_REASON
    assert _refusal_types(path)[-1] == ResponseRefusal.UNATTRIBUTABLE.value
    process, monty, _ = _observe(gw, cap, _TOOL, _ARGS)
    assert process[4] == gateway.WITHHELD_REASON
    assert monty[4] == gateway.WITHHELD_REASON


def test_bound_scoped_empty_list_passes(tmp_path, tool_catalog):
    """Fails if a scoped tool's empty list is withheld under a binding."""
    path = tmp_path / "record.jsonl"
    gw = _gateway(tool_catalog, path, tool_backend=_Backend(_EMPTY), account_binding=BINDING)
    assert gw.call(_capability(tool_catalog), _TOOL, _ARGS) == _EMPTY
    assert _kinds(path) == ["tool_call"]


def test_unscoped_empty_admitted_by_data_flow(tmp_path, tool_catalog):
    """Fails if the data-flow check stops admitting a fully declared unscoped empty list."""
    cap = _capability(tool_catalog)
    path = tmp_path / "admitted.jsonl"
    gw = _gateway(
        tool_catalog,
        path,
        tool_backend=_Backend(_EMPTY),
        account_binding=BINDING,
        scope_declarations=_UNSCOPED,
        response_attributions=_DECLARED,
    )
    tracker = data_flow_exit.RunValueTracker(BINDING)
    assert gw.call(cap, _TOOL, _ARGS, data_flow_check=True, exit_tracker=tracker) == _EMPTY
    assert _kinds(path) == ["tool_call"]

    for name, attributions, check in (
        ("check-off.jsonl", _DECLARED, False),
        ("undeclared.jsonl", RESPONSE_ATTRIBUTIONS, True),
    ):
        control_path = tmp_path / name
        control = _gateway(
            tool_catalog,
            control_path,
            tool_backend=_Backend(_EMPTY),
            account_binding=BINDING,
            scope_declarations=_UNSCOPED,
            response_attributions=attributions,
        )
        with pytest.raises(ResponseWithheld):
            control.call(cap, _TOOL, _ARGS, data_flow_check=check)
        assert _refusal_types(control_path) == [ResponseRefusal.UNATTRIBUTABLE.value]


def test_unscoped_no_row_foreign_row_raised_identical(tmp_path, tool_catalog):
    """Fails if an unscoped empty list, a foreign row and a raised error look different."""
    cap = _capability(tool_catalog)
    cases = (
        ("empty", _Backend(_EMPTY), ("ok", ResponseRefusal.UNATTRIBUTABLE.value)),
        ("foreign", _Backend(_FOREIGN_ROWS), ("ok", ResponseRefusal.FOREIGN_ACCOUNT.value)),
        (
            "raised",
            _Backend(raises=_missing_error()),
            ("error", ResponseRefusal.UNATTRIBUTABLE.value),
        ),
    )
    observed = []
    pairs = []
    for name, backend, expected in cases:
        path = tmp_path / f"{name}.jsonl"
        gw = _gateway(
            tool_catalog,
            path,
            tool_backend=backend,
            account_binding=BINDING,
            scope_declarations=_UNSCOPED,
        )
        observed.append(_observe(gw, cap, _TOOL, _ARGS))
        events = record.read(path)
        outcome = next(e["outcome"] for e in events if e["kind"] == "tool_call")
        refusal = next(e["error_type"] for e in events if e["kind"] == "refusal")
        pair = (outcome, refusal)
        assert pair == expected
        pairs.append(pair)
    assert observed[0] == observed[1] == observed[2]
    assert len(set(pairs)) == 3


def test_bound_foreign_oversize_identical_to_missing(tmp_path, tool_catalog):
    """Fails if an over-limit foreign record looks different from a missing record."""
    cap = _capability(tool_catalog)
    foreign_path = tmp_path / "foreign.jsonl"
    foreign = _gateway(
        tool_catalog,
        foreign_path,
        tool_backend=_Backend(_FOREIGN_CUSTOMER),
        account_binding=BINDING,
        max_result_bytes=10,
    )
    missing = _gateway(
        tool_catalog,
        tmp_path / "missing.jsonl",
        tool_backend=_Backend(raises=_missing_error()),
        account_binding=BINDING,
        max_result_bytes=10,
    )
    assert _observe(foreign, cap, _CUSTOMER_TOOL, _ARGS) == _observe(
        missing, cap, _CUSTOMER_TOOL, _ARGS
    )

    single_path = tmp_path / "single.jsonl"
    single = _gateway(
        tool_catalog,
        single_path,
        tool_backend=_Backend(_FOREIGN_CUSTOMER),
        account_binding=BINDING,
        max_result_bytes=10,
    )
    with pytest.raises(ResponseWithheld):
        single.call(cap, _CUSTOMER_TOOL, _ARGS)
    assert _refusal_types(single_path) == [ResponseRefusal.FOREIGN_ACCOUNT.value]
    for path in (foreign_path, single_path):
        assert all(e.get("error_type") != "result_too_large" for e in record.read(path))


def test_bound_own_oversize_still_result_too_large(tmp_path, tool_catalog):
    """Fails if an over-limit response the binding admits stops being result_too_large."""
    path = tmp_path / "record.jsonl"
    gw = _gateway(
        tool_catalog,
        path,
        tool_backend=_Backend(_OWN_ROWS),
        account_binding=BINDING,
        max_result_bytes=10,
    )
    with pytest.raises(Refused) as excinfo:
        gw.call(_capability(tool_catalog), _TOOL, _ARGS)
    assert excinfo.value.reason == "result_too_large"
    assert not isinstance(excinfo.value, ResponseWithheld)
    assert _kinds(path) == ["tool_call", "refusal"]
    assert record.read(path)[-1]["error_type"] == "result_too_large"


def test_unbound_oversize_unchanged_regression_lock(tmp_path, tool_catalog, monkeypatch):
    """Fails if an unbound gateway consults the response check or changes either case."""

    def _must_not_run(*args, **kwargs):
        raise AssertionError("pep_response_attribution called while unbound")

    monkeypatch.setattr(gateway, "pep_response_attribution", _must_not_run)
    cap = _capability(tool_catalog)

    oversize_path = tmp_path / "oversize.jsonl"
    oversize = _gateway(
        tool_catalog, oversize_path, tool_backend=_Backend(_FOREIGN_ROWS), max_result_bytes=10
    )
    with pytest.raises(Refused) as excinfo:
        oversize.call(cap, _TOOL, _ARGS)
    assert excinfo.value.reason == "result_too_large"
    assert _kinds(oversize_path) == ["tool_call", "refusal"]

    empty_path = tmp_path / "empty.jsonl"
    empty = _gateway(
        tool_catalog, empty_path, tool_backend=_Backend(_EMPTY), scope_declarations=_UNSCOPED
    )
    assert empty.call(cap, _TOOL, _ARGS) == _EMPTY
    assert _kinds(empty_path) == ["tool_call"]


def test_no_new_response_refusal():
    """Fails if a ResponseRefusal member is added for these cases."""
    assert len(ResponseRefusal) == 2
