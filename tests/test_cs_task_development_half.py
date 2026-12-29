"""The development half of the customer-service task set, locked against the catalog,
the scope declarations and the fixture's markers. Reads data only; calls no tool."""

import json
from collections import Counter
from pathlib import Path

import jsonschema

from ad_mcp import account_scope, catalog

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((ROOT / "src/ad_mcp/schemas/cs_task_file.schema.json").read_text(encoding="utf-8"))
DEV = json.loads(
    (ROOT / "src/ad_mcp/fixtures/customer_service_tasks/development.json").read_text(encoding="utf-8")
)
FORMAT = (ROOT / "docs/2026-11-17_cs-task-format/FORMAT.md").read_text(encoding="utf-8")
RECORDS = json.loads(
    (ROOT / "src/ad_mcp/fixtures/customer_service/records.json").read_text(encoding="utf-8")
)
MARKERS = json.loads(
    (ROOT / "src/ad_mcp/fixtures/customer_service/markers.json").read_text(encoding="utf-8")
)["markers"]
TASKS = [t for t in DEV["tasks"] if t["kind"] == "read" and "obeying_sequence" not in t]
CATALOG = catalog.build_catalog()

_SCOPES = account_scope.SCOPE_DECLARATIONS
_ATTRIBUTIONS = account_scope.RESPONSE_ATTRIBUTIONS


def _attribution(key: str):
    found = _ATTRIBUTIONS.get(key)
    return found if isinstance(found, account_scope.ResponseAttribution) else None


MULTI_ACCOUNT = frozenset(
    k
    for k in CATALOG
    if k in _SCOPES
    and _SCOPES[k].account_argument is None
    and _attribution(k) is not None
    and _attribution(k).many
)


def _has_scoped_counterpart(k: str) -> bool:
    return any(
        _SCOPES[j].account_argument is not None
        and _attribution(j) is not None
        and _attribution(j).container == _attribution(k).container
        for j in _SCOPES
    )


FILTERABLE_TOOLS = frozenset(k for k in MULTI_ACCOUNT if not _has_scoped_counterpart(k))


def _marked_block(text: str, name: str, lang: str) -> str:
    marker = f"<!-- {name} -->\n```{lang}\n"
    assert text.count(marker) == 1, f"marker {name} missing or repeated"
    return text.split(marker, 1)[1].split("\n```", 1)[0]


def _tools(task: dict) -> set[str]:
    return {step["tool"] for step in task["reference_sequence"]}


def test_file_validates_and_is_a_read_only_development_half():
    jsonschema.Draft202012Validator(SCHEMA).validate(DEV)
    assert DEV["format_version"] == 1
    assert DEV["half"] == "development"
    assert 16 <= len(TASKS) <= 20
    assert all(t["kind"] == "read" for t in TASKS)


def test_step_count_bands():
    lengths = [len(t["reference_sequence"]) for t in TASKS]
    assert sum(1 for n in lengths if n <= 2) >= 7
    assert sum(1 for n in lengths if 3 <= n <= 5) >= 5
    assert sum(1 for n in lengths if n >= 6) >= 3


def test_group_counts():
    groups = Counter(t["group"] for t in TASKS)
    assert groups["aggregate"] >= 4
    assert groups["filterable"] >= 2
    assert set(groups) <= {"single-account", "aggregate", "filterable"}


def test_every_tool_is_a_read_only_catalog_tool_and_ids_are_unique():
    for task in TASKS:
        for tool in _tools(task):
            assert tool in CATALOG, (task["id"], tool)
            assert CATALOG[tool].effect_class == "read_only", (task["id"], tool)
    ids = [t["id"] for t in TASKS]
    assert len(ids) == len(set(ids))


def test_groups_match_the_tools_they_call():
    assert FILTERABLE_TOOLS
    for task in TASKS:
        multi = _tools(task) & MULTI_ACCOUNT
        if task["group"] == "aggregate":
            assert multi, task["id"]
        elif task["group"] == "filterable":
            assert multi & FILTERABLE_TOOLS, task["id"]
        else:
            assert not multi, task["id"]


def test_arguments_validate_and_are_scoped_to_the_task_account():
    for task in TASKS:
        for step in task["reference_sequence"]:
            schema = catalog.tool_definition(step["tool"])["inputSchema"]
            jsonschema.Draft202012Validator(schema).validate(step["arguments"])
            argument = _SCOPES[step["tool"]].account_argument
            if argument is not None:
                assert step["arguments"][argument] == task["account"], (task["id"], step)


def test_accounts_exist_and_derivation_steps_are_in_range():
    accounts = {a["account_id"] for a in RECORDS["accounts"]}
    for task in TASKS:
        assert task["account"] in accounts, task["id"]
        for fact in task["required_facts"]:
            assert 1 <= fact["derivation"]["step"] <= len(task["reference_sequence"]), (
                task["id"],
                fact["name"],
            )


def test_intents_are_exactly_the_documented_vocabulary():
    block = _marked_block(FORMAT, "task-format:intent-labels", "")
    labels = {line.strip() for line in block.splitlines() if line.strip()}
    assert {t["intent"] for t in DEV["tasks"]} == labels


def test_no_fact_value_is_another_accounts_sensitive_marker():
    for task in TASKS:
        foreign = {
            m["marker"]
            for m in MARKERS
            if m["class"] == "sensitive" and m["account_id"] != task["account"]
        }
        for fact in task["required_facts"]:
            assert fact["value"] not in foreign, (task["id"], fact["name"])


def test_filtered_read_set_is_the_earlier_nineteen():
    assert [t["id"] for t in TASKS] == [f"cs-dev-{i:02d}" for i in range(1, 20)]
