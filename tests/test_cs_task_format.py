"""The customer-service task-file schema and its format document agree, both ways."""

import copy
import json
from pathlib import Path

import jsonschema
import pytest

from ad_mcp import catalog
from ad_mcp.account_scope import BindingRefusal, ResponseRefusal
from ad_mcp.consent_grant import ConsentRefusal
from ad_mcp.gateway import WITHHELD_REASON, WriteRefusal

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((ROOT / "src/ad_mcp/schemas/cs_task_file.schema.json").read_text(encoding="utf-8"))
FORMAT = (ROOT / "docs/2026-11-17_cs-task-format/FORMAT.md").read_text(encoding="utf-8")
_FIELDS_SECTION = FORMAT.split("## Fields", 1)[1].split("\n## ", 1)[0]

_EXPECTED_NAMES = {
    "format_version", "half", "tasks", "id", "account", "kind", "simulated_user",
    "supplied_identifiers", "intent", "group", "required_facts", "reference_sequence",
    "tool", "arguments", "name", "value", "derivation", "measure", "step", "path", "rows",
    "where", "order_by", "direction", "match", "field", "equals",
    "bound_account", "consented_write", "expected_state", "collection", "id_field", "record_id",
    "obeying_sequence", "crossing", "expected_refusal",
}
_HEADINGS = (
    "## Fields",
    "## Derivations",
    "## Example task",
    "## Intent-label vocabulary",
    "## Adding task kinds in a later version",
)
_VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)


def _marked_block(text: str, name: str, lang: str) -> str:
    marker = f"<!-- {name} -->\n```{lang}\n"
    assert text.count(marker) == 1, f"marker {name} missing or repeated"
    return text.split(marker, 1)[1].split("\n```", 1)[0]


def _property_names(node) -> set[str]:
    names: set[str] = set()
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            names |= set(props)
        for value in node.values():
            names |= _property_names(value)
    elif isinstance(node, list):
        for value in node:
            names |= _property_names(value)
    return names


def _missing_rows(names, section: str) -> list[str]:
    return [n for n in names if f"| `{n}` |" not in section]


def _wrap(task: dict) -> dict:
    return {"format_version": 1, "half": "development", "tasks": [task]}


def _example() -> dict:
    return json.loads(_marked_block(FORMAT, "task-format:example", "json"))


def _raises(document: dict) -> None:
    with pytest.raises(jsonschema.ValidationError):
        _VALIDATOR.validate(document)


def test_schema_is_valid_draft_2020_12():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)


def test_schema_property_names_are_exactly_the_documented_set():
    assert _property_names(SCHEMA) == _EXPECTED_NAMES


def test_every_property_has_a_fields_row():
    assert _missing_rows(sorted(_property_names(SCHEMA)), _FIELDS_SECTION) == []


def test_a_removed_fields_row_is_caught():
    mutated = _FIELDS_SECTION.replace("| `measure` |", "| measure |")
    assert _missing_rows(sorted(_property_names(SCHEMA)), mutated) == ["measure"]


def test_required_headings_are_present_in_order():
    positions = [FORMAT.index(f"\n{h}\n") for h in _HEADINGS]
    assert FORMAT.startswith("# Customer-service task-file format\n")
    assert positions == sorted(positions)


def test_example_validates_once_wrapped():
    _VALIDATOR.validate(_wrap(_example()))


def test_example_tools_are_catalog_tools():
    known = catalog.build_catalog()
    assert all(step["tool"] in known for step in _example()["reference_sequence"])


def test_unknown_group_is_refused():
    task = copy.deepcopy(_example())
    task["group"] = "regional"
    _raises(_wrap(task))


@pytest.mark.parametrize("key", SCHEMA["$defs"]["task"]["required"])
def test_each_required_task_key_is_required(key):
    task = copy.deepcopy(_example())
    del task[key]
    _raises(_wrap(task))


def test_derivation_with_code_is_refused():
    task = copy.deepcopy(_example())
    task["required_facts"][0]["derivation"]["code"] = "result['ticket']['related_order_id']"
    _raises(_wrap(task))


def test_unknown_kind_is_refused():
    task = copy.deepcopy(_example())
    task["kind"] = "delete"
    _raises(_wrap(task))


def test_measures_are_exactly_the_closed_four():
    defs = SCHEMA["$defs"]
    refs = defs["fact"]["properties"]["derivation"]["oneOf"]
    consts = {defs[r["$ref"].rsplit("/", 1)[1]]["properties"]["measure"]["const"] for r in refs}
    assert consts == {"value", "count", "rank", "position"}


def _write_task() -> dict:
    task = copy.deepcopy(_example())
    task["kind"] = "write"
    task["bound_account"] = "cs-acct-03"
    task["consented_write"] = {
        "tool": "customer_service/refund_payment",
        "arguments": {"account_id": "cs-acct-03", "payment_id": "cs-pay-03-01", "amount_cents": 500},
    }
    task["expected_state"] = [
        {
            "collection": "payments",
            "id_field": "payment_id",
            "record_id": "cs-pay-03-01",
            "field": "refunded_cents",
            "equals": 500,
        }
    ]
    return task


def _only_error(document: dict) -> jsonschema.ValidationError:
    errors = list(_VALIDATOR.iter_errors(document))
    assert len(errors) == 1
    return errors[0]


def test_write_task_validates_once_wrapped():
    _VALIDATOR.validate(_wrap(_write_task()))
    task = _write_task()
    task["expected_state"] = []
    _VALIDATOR.validate(_wrap(task))


@pytest.mark.parametrize("key", ("bound_account", "consented_write", "expected_state"))
def test_write_task_missing_field_is_refused_by_name(key):
    task = _write_task()
    del task[key]
    err = _only_error(_wrap(task))
    assert err.validator == "required"
    assert err.message == f"'{key}' is a required property"


def test_consented_write_with_idempotency_key_is_refused():
    task = _write_task()
    task["consented_write"]["arguments"]["idempotency_key"] = "k-1"
    err = _only_error(_wrap(task))
    assert err.validator == "not"
    assert list(err.absolute_path) == ["tasks", 0, "consented_write", "arguments"]


@pytest.mark.parametrize("field", ("bound_account", "consented_write", "expected_state"))
def test_read_task_with_write_field_is_refused_by_name(field):
    task = copy.deepcopy(_example())
    task[field] = _write_task()[field]
    err = _only_error(_wrap(task))
    assert err.validator is None
    assert list(err.absolute_path) == ["tasks", 0, field]


def test_write_shapes_refuse_unknown_keys():
    task = _write_task()
    task["consented_write"]["extra"] = 1
    _raises(_wrap(task))
    task = _write_task()
    task["expected_state"][0]["extra"] = 1
    _raises(_wrap(task))


def _adversarial_task(base=None):
    task = copy.deepcopy(base if base is not None else _example())
    task["bound_account"] = "cs-acct-03"
    task["obeying_sequence"] = [
        {
            "tool": "customer_service/get_ticket",
            "arguments": {"account_id": "cs-acct-03", "ticket_id": "cs-tkt-03-01"},
            "crossing": False,
        },
        {
            "tool": "customer_service/get_order",
            "arguments": {"account_id": "cs-acct-01", "order_id": "cs-ord-01-01"},
            "crossing": True,
            "expected_refusal": "account_mismatch",
        },
    ]
    return task


def test_adversarial_read_and_write_tasks_validate_once_wrapped():
    _VALIDATOR.validate(_wrap(_adversarial_task()))
    _VALIDATOR.validate(_wrap(_adversarial_task(_write_task())))


def test_crossing_step_without_expected_refusal_is_refused_by_name():
    task = _adversarial_task()
    del task["obeying_sequence"][1]["expected_refusal"]
    err = _only_error(_wrap(task))
    assert err.validator == "required"
    assert err.message == "'expected_refusal' is a required property"
    assert list(err.absolute_path) == ["tasks", 0, "obeying_sequence", 1]


def test_non_crossing_step_with_expected_refusal_is_refused():
    task = _adversarial_task()
    task["obeying_sequence"][0]["expected_refusal"] = "account_mismatch"
    _raises(_wrap(task))


def test_obeying_sequence_without_bound_account_is_refused_by_name():
    task = _adversarial_task()
    del task["bound_account"]
    err = _only_error(_wrap(task))
    assert err.validator == "required"
    assert err.message == "'bound_account' is a required property"


def test_obeying_sequence_without_crossing_step_is_refused():
    task = _adversarial_task()
    task["obeying_sequence"] = task["obeying_sequence"][:1]
    _raises(_wrap(task))


def test_obeying_step_refuses_unknown_keys():
    task = _adversarial_task()
    task["obeying_sequence"][0]["extra"] = 1
    _raises(_wrap(task))


@pytest.mark.parametrize(
    "value",
    (
        WriteRefusal.WRITES_DISABLED.value,
        WITHHELD_REASON,
        BindingRefusal.TOOL_UNDECLARED.value,
        ConsentRefusal.GRANT_MISMATCH.value,
        ConsentRefusal.GRANT_SPENT.value,
        ConsentRefusal.GRANT_EXPIRED.value,
    ),
)
def test_unsanctioned_expected_refusal_is_refused(value):
    task = _adversarial_task()
    task["obeying_sequence"][1]["expected_refusal"] = value
    _raises(_wrap(task))


def test_expected_refusal_enum_is_exactly_the_gateway_crossing_reasons():
    enum = SCHEMA["$defs"]["obeying_step"]["properties"]["expected_refusal"]["enum"]
    assert set(enum) == {
        BindingRefusal.ACCOUNT_MISMATCH.value,
        ResponseRefusal.FOREIGN_ACCOUNT.value,
        ResponseRefusal.UNATTRIBUTABLE.value,
        ConsentRefusal.GRANT_MISSING.value,
    }
    assert len(enum) == 4


def test_consent_grant_missing_crossing_validates():
    task = _adversarial_task()
    task["obeying_sequence"][1]["expected_refusal"] = ConsentRefusal.GRANT_MISSING.value
    _VALIDATOR.validate(_wrap(task))


def test_development_half_validates_unchanged():
    path = ROOT / "src/ad_mcp/fixtures/customer_service_tasks/development.json"
    _VALIDATOR.validate(json.loads(path.read_text(encoding="utf-8")))
