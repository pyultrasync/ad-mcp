"""lookup_drift: an operation whose invented-tool dependency drifted is left out of the lookup."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, contract, external_config, lookup_drift, store
from ad_mcp.lookup_drift import DriftReason, Excluded

EXAMPLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)
SESSION = "me"
TOOL = "ledger/list_invoices"
CURRENT = "invoices.sum_current"
DRIFTED = "invoices.sum_drifted"


def _example() -> dict:
    return json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))


def _dependency(**overrides) -> dict:
    dependency = dict(_example()["dependencies"][0])
    dependency.update(overrides)
    return dependency


def _operation(name, *, visibility="promoted", dependencies=None) -> dict:
    operation = _example()
    operation.update(
        name=name, version="1.0.0", summary="Sum open invoices.", visibility=visibility
    )
    if dependencies is not None:
        operation["dependencies"] = dependencies
    return operation


def _put(root, name, **kwargs) -> dict:
    operation = _operation(name, **kwargs)
    store.put(root, operation)
    return operation


def _stale() -> list:
    return [_dependency(schema_sha256="0" * 64)]


def _names(entries) -> list:
    return [entry["name"] for entry in entries]


def test_changed_hash_excluded_once(tmp_path):
    """Fails if an operation with a changed dependency hash is offered or not reported once."""
    _put(tmp_path, DRIFTED, dependencies=_stale())

    found = lookup_drift.lookup(tmp_path, SESSION)

    assert found.entries == []
    assert found.excluded == [Excluded(DRIFTED, "1.0.0", TOOL, DriftReason.HASH_CHANGED)]


def test_missing_tool_excluded_with_distinct_reason(tmp_path):
    """Fails if a missing tool is offered or reported with the changed-hash reason."""
    _put(tmp_path, DRIFTED, dependencies=[_dependency(tool="ledger/no_such_tool")])

    found = lookup_drift.lookup(tmp_path, SESSION)

    assert found.entries == []
    assert found.excluded == [
        Excluded(DRIFTED, "1.0.0", "ledger/no_such_tool", DriftReason.TOOL_MISSING)
    ]
    assert DriftReason.TOOL_MISSING != DriftReason.HASH_CHANGED


def test_reasons_equal_contract_codes(tmp_path):
    """Fails if an exclusion reason differs from contract.validate's code for the fault."""
    operations = {
        operation["name"]: operation
        for operation in (
            _put(tmp_path, "invoices.sum_stale", dependencies=_stale()),
            _put(
                tmp_path,
                "invoices.sum_gone",
                dependencies=[_dependency(tool="ledger/no_such_tool")],
            ),
        )
    }

    found = lookup_drift.lookup(tmp_path, SESSION)

    assert len(found.excluded) == 2
    for item in found.excluded:
        with pytest.raises(contract.ContractError) as excinfo:
            contract.validate(operations[item.name], catalog.build_catalog())
        assert excinfo.value.code == item.reason.value


def test_unchanged_operation_offered_as_today(tmp_path):
    """Fails if a current operation is left out or its entry changes shape."""
    _put(tmp_path, CURRENT)

    found = lookup_drift.lookup(tmp_path, SESSION)

    assert found.entries == store.find(tmp_path, SESSION)
    assert len(found.entries) == 1
    assert set(found.entries[0]) == {"name", "version", "summary"}
    assert found.excluded == []


def test_two_drifted_dependencies_reported_once(tmp_path):
    """Fails if one operation is reported more than once or not by its first drift."""
    _put(
        tmp_path,
        DRIFTED,
        dependencies=[
            _dependency(schema_sha256="0" * 64),
            _dependency(tool="ledger/no_such_tool"),
        ],
    )

    found = lookup_drift.lookup(tmp_path, SESSION)

    assert found.excluded == [Excluded(DRIFTED, "1.0.0", TOOL, DriftReason.HASH_CHANGED)]


def test_upstream_and_composition_dependencies_not_judged(tmp_path):
    """Fails if an upstream or composition dependency gets an operation left out."""
    _put(tmp_path, CURRENT, dependencies=[_dependency(tool="crm/get_thing")])
    _put(
        tmp_path,
        "invoices.sum_composed",
        dependencies=[_dependency(tool="op:invoices.sum_current@1.0.0")],
    )

    found = lookup_drift.lookup(tmp_path, SESSION)

    assert _names(found.entries) == ["invoices.sum_composed", CURRENT]
    assert found.excluded == []


def test_narrowing_before_judging(tmp_path):
    """Fails if an operation outside the name filter is judged."""
    _put(tmp_path, CURRENT)
    _put(tmp_path, DRIFTED, dependencies=_stale())

    found = lookup_drift.lookup(tmp_path, SESSION, name=CURRENT)

    assert _names(found.entries) == [CURRENT]
    assert found.excluded == []


def test_other_session_never_judged(tmp_path):
    """Fails if another session's operation is offered or reported."""
    _put(tmp_path, DRIFTED, visibility="session:other", dependencies=_stale())

    found = lookup_drift.lookup(tmp_path, SESSION)

    assert found.entries == []
    assert found.excluded == []


def test_injected_catalog_decides(tmp_path):
    """Fails if the passed tool catalog is ignored."""
    _put(tmp_path, CURRENT)
    changed = dict(catalog.build_catalog())
    changed[TOOL] = replace(changed[TOOL], schema_sha256="1" * 64)

    found = lookup_drift.lookup(tmp_path, SESSION, tool_catalog=changed)

    assert found.entries == []
    assert found.excluded == [Excluded(CURRENT, "1.0.0", TOOL, DriftReason.HASH_CHANGED)]


def test_cli_filter_on_with_no_setting(tmp_path, monkeypatch, capsys):
    """Fails if list-operations needs a setting to leave a drifted operation out."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)
    _put(tmp_path, CURRENT)
    _put(tmp_path, DRIFTED, dependencies=_stale())

    cli.main(["list-operations", "--store", str(tmp_path), "--session", SESSION])
    out, err = capsys.readouterr()

    assert json.loads(out) == [
        {"name": CURRENT, "version": "1.0.0", "summary": "Sum open invoices."}
    ]
    assert err.splitlines() == [
        f"ad-mcp: list-operations: excluded: {DRIFTED}@1.0.0: DEPENDENCY_HASH_MISMATCH: {TOOL}"
    ]


def test_scan_keep_none_unchanged(tmp_path):
    """Fails if store.scan filters anything when keep is None."""
    _put(tmp_path, CURRENT)
    _put(tmp_path, DRIFTED, dependencies=_stale())

    result = store.scan(tmp_path, SESSION, keep=None)

    assert result == store.scan(tmp_path, SESSION)
    assert _names(result[0]) == [CURRENT, DRIFTED]


def test_scan_keep_called_only_on_narrowed_visible(tmp_path):
    """Fails if keep sees an entry that is hidden or outside the word filter."""
    _put(tmp_path, CURRENT)
    other = _operation("customers.sum_other_word")
    other["summary"] = "Find a customer."
    store.put(tmp_path, other)
    _put(tmp_path, "invoices.sum_hidden", visibility="session:other")
    seen = []

    def keep(operation):
        seen.append(operation["name"])
        return True

    store.scan(tmp_path, SESSION, word="invoice", keep=keep)

    assert seen == [CURRENT]
