"""Static contract validation (CONTRACT.md steps 1 to 6)."""

import copy
import hashlib
import json
from pathlib import Path

import pytest

from ad_mcp import catalog, contract, record

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"


@pytest.fixture
def tool_catalog():
    return catalog.build_catalog()


@pytest.fixture
def operation():
    return json.loads(EXAMPLE_PATH.read_text())


def test_the_worked_example_validates(operation, tool_catalog):
    """Fails if the worked example or the schema drift apart."""
    contract.validate(operation, tool_catalog)  # raises on any failure


def test_tampered_code_hash_is_refused(operation, tool_catalog):
    """Fails if a code_sha256 mismatch stops being caught."""
    tampered = copy.deepcopy(operation)
    tampered["code"] = tampered["code"] + "\n# tampered\n"
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(tampered, tool_catalog)
    assert excinfo.value.code == "CODE_HASH_MISMATCH"


def test_effect_class_floor_is_enforced_against_the_catalog(tool_catalog):
    """Fails if effect_class can be read_only while the catalog says a dependency is stronger."""
    fake_catalog = dict(tool_catalog)
    fake_catalog["ledger/list_invoices"] = catalog.CatalogEntry(
        tool="ledger/list_invoices",
        schema_sha256=tool_catalog["ledger/list_invoices"].schema_sha256,
        effect_class="external_effect",
    )
    operation = json.loads(EXAMPLE_PATH.read_text())
    # Declare the dependency's effect_class to match fake_catalog's, so this
    # test isolates the floor rule from the separate declared-versus-catalog
    # mismatch rule (DEPENDENCY_EFFECT_CLASS_MISMATCH, tested on its own below).
    operation["dependencies"][0]["effect_class"] = "external_effect"
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(operation, fake_catalog)
    assert excinfo.value.code == "EFFECT_CLASS_TOO_LOW"


def test_dependency_hash_mismatch_is_refused(operation, tool_catalog):
    """Fails if a stale pinned schema_sha256 stops being caught at validation."""
    tampered = copy.deepcopy(operation)
    tampered["dependencies"][0]["schema_sha256"] = "0" * 64
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(tampered, tool_catalog)
    assert excinfo.value.code == "DEPENDENCY_HASH_MISMATCH"


def test_bad_name_is_refused(operation, tool_catalog):
    """Fails if the name pattern (domain.verb_object) stops being enforced."""
    tampered = copy.deepcopy(operation)
    tampered["name"] = "Invoices.DoStuff"
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(tampered, tool_catalog)
    assert excinfo.value.code == "SCHEMA_INVALID"


def test_unknown_dependency_is_refused(operation, tool_catalog):
    """Fails if a dependency absent from the catalog stops being caught."""
    tampered = copy.deepcopy(operation)
    tampered["dependencies"][0]["tool"] = "ledger/delete_everything"
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(tampered, tool_catalog)
    assert excinfo.value.code == "DEPENDENCY_UNKNOWN"


def test_promoted_visibility_refuses_a_generated_unreviewed_trust_tier(operation, tool_catalog):
    """Fails if visibility promoted stops requiring trust_tier primitive or promoted_reviewed."""
    tampered = copy.deepcopy(operation)
    tampered["trust_tier"] = "generated_unreviewed"
    tampered["visibility"] = "promoted"
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(tampered, tool_catalog)
    assert excinfo.value.code == "PROMOTED_VISIBILITY_REQUIRES_TRUST_TIER"


def test_promoted_reviewed_with_session_visibility_is_not_refused(operation, tool_catalog):
    """Fails if promoted_reviewed stops being allowed under session-private visibility."""
    tampered = copy.deepcopy(operation)
    tampered["trust_tier"] = "promoted_reviewed"
    tampered["visibility"] = "session:abc-123"
    contract.validate(tampered, tool_catalog)  # must not raise


def test_generated_unreviewed_requires_session_visibility():
    """Fails if generated_unreviewed stops requiring session: visibility.

    Calls the private check directly with a visibility value the public
    schema's enum does not allow, to show this rule does not rely on
    'promoted' being the only non-session value: whatever value it is,
    generated_unreviewed is refused unless it starts with 'session:'.
    """
    with pytest.raises(contract.ContractError) as excinfo:
        contract._check_generated_unreviewed_requires_session_visibility(
            {"trust_tier": "generated_unreviewed", "visibility": "draft-pending"}
        )
    assert excinfo.value.code == "GENERATED_UNREVIEWED_REQUIRES_SESSION_VISIBILITY"


def test_operation_dependency_is_refused_as_composition_unsupported_v0(operation, tool_catalog):
    """Fails if an op:name@version dependency stops being refused in v0."""
    tampered = copy.deepcopy(operation)
    tampered["dependencies"].append(
        {
            "tool": "op:invoices.other@1.0.0",
            "schema_sha256": "0" * 64,
            "effect_class": "read_only",
        }
    )
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(tampered, tool_catalog)
    assert excinfo.value.code == "composition_unsupported_v0"


def test_dependency_declared_effect_class_mismatch_is_refused(operation, tool_catalog):
    """Fails if a dependency's own declared effect_class stops being checked against the catalog."""
    tampered = copy.deepcopy(operation)
    tampered["dependencies"][0]["effect_class"] = "idempotent_write"
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(tampered, tool_catalog)
    assert excinfo.value.code == "DEPENDENCY_EFFECT_CLASS_MISMATCH"


def test_error_entries_accept_an_optional_schema_property(operation, tool_catalog):
    """Fails if operation.schema.json stops accepting errors.items.schema."""
    tampered = copy.deepcopy(operation)
    tampered["errors"][0]["schema"] = {"type": "object"}
    contract.validate(tampered, tool_catalog)  # must not raise


def test_validate_behaviour_passes_the_worked_example(operation, tool_catalog):
    """Fails if step 7 stops running the worked example's own declared example."""
    contract.validate_behaviour(operation, tool_catalog)  # raises on any mismatch


def test_validate_behaviour_refuses_a_wrong_expected_value(operation, tool_catalog):
    """Fails if step 7 stops comparing the actual output to the declared 'expected'."""
    tampered = copy.deepcopy(operation)
    tampered["examples"][0]["expected"]["open_amount_cents"] += 1
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate_behaviour(tampered, tool_catalog)
    assert excinfo.value.code == "EXAMPLE_MISMATCH"


def test_validate_behaviour_fails_an_example_that_served_a_refusal_even_if_the_value_matches(
    operation, tool_catalog
):
    """Fails if step 7 stops treating a mid-run tool refusal as a failed example, even
    when the operation's own code catches it and still returns the right value: a
    refusal served during an example run makes that run's result untrustworthy no
    matter what came out the other end."""
    tampered = copy.deepcopy(operation)
    tampered["code"] = (
        "def run(tools, args):\n"
        "    customer_id = args['customer_id']\n"
        "    try:\n"
        "        tools.call('ledger/get_customer', {'customer_id': customer_id})\n"
        "    except Exception:\n"
        "        pass\n"
        "    result = tools.call(\n"
        "        'ledger/list_invoices', {'customer_id': customer_id, 'status': 'open'}\n"
        "    )\n"
        "    total = sum(invoice['amount_cents'] for invoice in result['invoices'])\n"
        "    return {'customer_id': customer_id, 'open_amount_cents': total}\n"
    )
    tampered["code_sha256"] = hashlib.sha256(tampered["code"].encode("utf-8")).hexdigest()
    # ledger/get_customer is not among this operation's declared dependencies, so
    # capability_for() never grants it: the call above is refused, caught by the
    # operation's own try/except, and the rest of the code still computes exactly
    # 'expected' from the (declared, allowed) ledger/list_invoices call.
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate_behaviour(tampered, tool_catalog)
    assert excinfo.value.code == "EXAMPLE_EXECUTION_FAILED"


def test_validate_behaviour_reports_a_malformed_child_message_as_a_contract_error(
    operation, tool_catalog
):
    """Fails if a malformed final message stops reaching step 7 as a readable
    ContractError and instead escapes as a bare KeyError."""
    tampered = copy.deepcopy(operation)
    tampered["code"] = (
        "def run(tools, args):\n"
        "    tools._protocol_out.write('{\"type\": \"final_result\"}\\n')\n"
        "    tools._protocol_out.flush()\n"
        "    return {}\n"
    )
    tampered["code_sha256"] = hashlib.sha256(tampered["code"].encode("utf-8")).hexdigest()
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate_behaviour(tampered, tool_catalog)
    assert excinfo.value.code == "EXAMPLE_EXECUTION_FAILED"
    assert "protocol_violation" in excinfo.value.message


def _promotion_event(op):
    return record.make_event(
        kind="promotion",
        session_id="s",
        task_id="t",
        caller="local",
        provenance_ref="ref",
        operation={k: op[k] for k in ("name", "version", "code_sha256")},
        outcome="ok",
    )


def test_promoted_reviewed_with_a_matching_promotion_event_passes(operation, tool_catalog):
    """Fails if a matching promotion event no longer satisfies the promotion-event rule."""
    tampered = copy.deepcopy(operation)
    tampered["trust_tier"] = "promoted_reviewed"
    events = [_promotion_event(tampered)]
    contract.validate(tampered, tool_catalog, events=events)


def test_promoted_reviewed_without_a_promotion_event_is_refused(operation, tool_catalog):
    """Fails if promoted_reviewed passes with no recorded promotion event."""
    tampered = copy.deepcopy(operation)
    tampered["trust_tier"] = "promoted_reviewed"
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(tampered, tool_catalog, events=[])
    assert excinfo.value.code == "PROMOTED_REVIEWED_REQUIRES_PROMOTION_EVENT"


def test_promotion_event_for_another_version_does_not_count(operation, tool_catalog):
    """Fails if a promotion event for another version certifies this one."""
    tampered = copy.deepcopy(operation)
    tampered["trust_tier"] = "promoted_reviewed"
    other = copy.deepcopy(tampered)
    other["version"] = "2.0.0"
    events = [_promotion_event(other)]
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(tampered, tool_catalog, events=events)
    assert excinfo.value.code == "PROMOTED_REVIEWED_REQUIRES_PROMOTION_EVENT"


def test_promotion_event_for_other_code_does_not_count(operation, tool_catalog):
    """Fails if a promotion event for different code certifies this code."""
    tampered = copy.deepcopy(operation)
    tampered["trust_tier"] = "promoted_reviewed"
    other = copy.deepcopy(tampered)
    other["code_sha256"] = "0" * 64
    events = [_promotion_event(other)]
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(tampered, tool_catalog, events=events)
    assert excinfo.value.code == "PROMOTED_REVIEWED_REQUIRES_PROMOTION_EVENT"


def test_non_promotion_event_does_not_count(operation, tool_catalog):
    """Fails if an event of another kind is accepted as a promotion event."""
    tampered = copy.deepcopy(operation)
    tampered["trust_tier"] = "promoted_reviewed"
    event = _promotion_event(tampered)
    event["kind"] = "attempt"
    events = [event]
    with pytest.raises(contract.ContractError) as excinfo:
        contract.validate(tampered, tool_catalog, events=events)
    assert excinfo.value.code == "PROMOTED_REVIEWED_REQUIRES_PROMOTION_EVENT"


def test_primitive_needs_no_promotion_event(operation, tool_catalog):
    """Fails if the promotion-event rule is applied to a primitive operation."""
    contract.validate(operation, tool_catalog, events=[])


def test_no_record_leaves_the_promotion_event_rule_unchecked(operation, tool_catalog):
    """Fails if the default (no events) ever starts enforcing the promotion-event rule."""
    tampered = copy.deepcopy(operation)
    tampered["trust_tier"] = "promoted_reviewed"
    contract.validate(tampered, tool_catalog)  # must not raise
    contract._check_promotion(tampered)  # must not raise
