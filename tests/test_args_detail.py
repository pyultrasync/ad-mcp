"""The fixed-vocabulary argument-check detail (src/ad_mcp/args_detail.py).

Hermetic: no network, no subprocess. Errors are real jsonschema Draft 2020-12 errors.
"""

from __future__ import annotations

from pathlib import Path

import jsonschema
import jsonschema.validators
import pytest

from ad_mcp import args_detail
from ad_mcp.args_detail import (
    MAX_ERRORS,
    MAX_FIELD_CHARS,
    MAX_FIELD_SEGMENTS,
    OTHER_RULE,
    ArgsDetail,
    derive,
    from_wire,
    to_wire,
)


def _errors(schema, instance):
    return jsonschema.Draft202012Validator(
        schema, registry=jsonschema.validators.SPECIFICATIONS
    ).iter_errors(instance)


def _obj(name, sub, required=()):
    schema = {"type": "object", "properties": {name: sub}}
    if required:
        schema["required"] = list(required)
    return schema


# (id, schema, instance, expected detail); shared with tests/test_args_detail_both_paths.py.
RULE_CASES = [
    ("type", _obj("n", {"type": "integer"}), {"n": "x"}, ArgsDetail("type", ("n",))),
    (
        "required",
        _obj("n", {"type": "integer"}, required=["n"]),
        {},
        ArgsDetail("required", ("n",)),
    ),
    ("enum", _obj("e", {"enum": ["a", "b"]}), {"e": "c"}, ArgsDetail("enum", ("e",))),
    ("const", _obj("c", {"const": 7}), {"c": 8}, ArgsDetail("const", ("c",))),
    (
        "pattern",
        _obj("s", {"type": "string", "pattern": "^x+$"}),
        {"s": "y"},
        ArgsDetail("pattern", ("s",)),
    ),
    ("minimum", _obj("n", {"minimum": 3}), {"n": 1}, ArgsDetail("minimum", ("n",))),
    ("maximum", _obj("n", {"maximum": 3}), {"n": 5}, ArgsDetail("maximum", ("n",))),
    ("minLength", _obj("s", {"minLength": 4}), {"s": "ab"}, ArgsDetail("minLength", ("s",))),
    ("maxLength", _obj("s", {"maxLength": 1}), {"s": "ab"}, ArgsDetail("maxLength", ("s",))),
    ("minItems", _obj("xs", {"minItems": 2}), {"xs": [1]}, ArgsDetail("minItems", ("xs",))),
    ("maxItems", _obj("xs", {"maxItems": 1}), {"xs": [1, 2]}, ArgsDetail("maxItems", ("xs",))),
    (
        "additionalProperties",
        {
            "type": "object",
            "properties": {"obj": {"type": "object", "additionalProperties": False}},
        },
        {"obj": {"k": 1}},
        ArgsDetail("additionalProperties", ("obj",)),
    ),
]


@pytest.mark.parametrize(
    ("schema", "instance", "expected"),
    [case[1:] for case in RULE_CASES],
    ids=[case[0] for case in RULE_CASES],
)
def test_each_rule_gives_its_exact_detail(schema, instance, expected):
    assert derive(_errors(schema, instance), schema) == expected


def test_required_field_ends_with_the_missing_name():
    schema = {
        "type": "object",
        "properties": {
            "o": {"type": "object", "properties": {"m": {}, "n": {}}, "required": ["m", "n"]}
        },
    }
    assert derive(_errors(schema, {"o": {"m": 1}}), schema) == ArgsDetail("required", ("o", "n"))


def test_additional_property_stops_at_the_parent_or_root():
    nested = {
        "type": "object",
        "properties": {"obj": {"type": "object", "additionalProperties": False}},
    }
    detail = derive(_errors(nested, {"obj": {"zz": 1}}), nested)
    assert detail == ArgsDetail("additionalProperties", ("obj",))
    root = {"type": "object", "properties": {"a": {}}, "additionalProperties": False}
    assert derive(_errors(root, {"zz": 1}), root) == ArgsDetail("additionalProperties", None)


def test_pattern_properties_match_stops_before_the_key():
    schema = {"type": "object", "patternProperties": {"^p": {"type": "integer"}}}
    assert derive(_errors(schema, {"pa": "x"}), schema) == ArgsDetail("type", None)
    nested = _obj("o", {"type": "object", "patternProperties": {"^p": {"type": "integer"}}})
    assert derive(_errors(nested, {"o": {"pa": "x"}}), nested) == ArgsDetail("type", ("o",))


def test_no_value_key_pattern_enum_or_message_leaks():
    value = "qq-value-818181"
    undeclared = "zz-undeclared-424242"
    pattern = "^[A-Z]{3}[0-9]{5}$"
    members = ["enum-member-alpha", "enum-member-beta"]
    schemas_and_instances = [
        (_obj("code", {"type": "string", "pattern": pattern}), {"code": value}),
        (_obj("kind", {"enum": members}), {"kind": value}),
        (
            {"type": "object", "properties": {"a": {}}, "additionalProperties": False},
            {undeclared: value},
        ),
        (_obj("a", {}, required=["a"]), {undeclared: value}),
        (_obj("o", {"type": "object", "additionalProperties": False}), {"o": {undeclared: 1}}),
        (
            {"type": "object", "patternProperties": {pattern: {"enum": members}}},
            {"ABC12345": value},
        ),
    ]
    leaks = (
        value,
        undeclared,
        pattern,
        *members,
        "does not match",
        "is not one of",
        "is a required property",
        "Additional properties",
    )
    for schema, instance in schemas_and_instances:
        detail = derive(_errors(schema, instance), schema)
        assert detail is not None
        for text in (repr(detail), to_wire(detail)):
            for leaked in leaks:
                assert leaked not in text, (schema, text)


def test_nested_path_through_properties_and_items():
    schema = _obj("a", {"type": "array", "items": _obj("b", {"type": "integer"})})
    assert derive(_errors(schema, {"a": [{"b": "x"}]}), schema) == ArgsDetail("type", ("a", 0, "b"))


def test_long_declared_path_is_truncated_to_both_bounds():
    deep: dict = {"type": "integer"}
    names = [f"n{i}" for i in range(12)]
    for name in reversed(names):
        deep = _obj(name, deep)
    instance: object = "x"
    for name in reversed(names):
        instance = {name: instance}
    detail = derive(_errors(deep, instance), deep)
    assert detail == ArgsDetail("type", tuple(names[:MAX_FIELD_SEGMENTS]))

    long_names = ["a" * 50, "b" * 50, "c" * 50]
    wide: dict = {"type": "integer"}
    for name in reversed(long_names):
        wide = _obj(name, wide)
    winstance: object = "x"
    for name in reversed(long_names):
        winstance = {name: winstance}
    detail = derive(_errors(wide, winstance), wide)
    assert detail == ArgsDetail("type", tuple(long_names[:2]))
    assert len(args_detail._pointer(detail.field)) <= MAX_FIELD_CHARS


def test_never_pulls_more_than_max_errors():
    schema = _obj("xs", {"type": "array", "items": {"type": "integer"}})
    inner = _errors(schema, {"xs": ["s"] * 20000})
    pulled = 0

    def guarded():
        nonlocal pulled
        for error in inner:
            pulled += 1
            if pulled > MAX_ERRORS:
                raise AssertionError("pulled past MAX_ERRORS")
            yield error

    assert derive(guarded(), schema) == ArgsDetail("type", ("xs", 0))
    assert pulled == MAX_ERRORS


def _reversed_keys(node):
    if isinstance(node, dict):
        return {k: _reversed_keys(node[k]) for k in reversed(list(node))}
    if isinstance(node, list):
        return [_reversed_keys(v) for v in node]
    return node


def test_derivation_is_deterministic_over_runs_and_key_order():
    schema = {
        "type": "object",
        "properties": {
            "n": {"type": "integer"},
            "s": {"type": "string", "minLength": 3},
            "e": {"enum": [1, 2]},
        },
    }
    instance = {"n": "x", "s": "a", "e": 3}
    assert len(list(_errors(schema, instance))) == 3
    wires = {to_wire(derive(_errors(schema, instance), schema)) for _ in range(5)}
    flipped = _reversed_keys(schema)
    assert list(flipped["properties"]) == ["e", "s", "n"]
    wires.add(to_wire(derive(_errors(flipped, _reversed_keys(instance)), flipped)))
    assert wires == {'{"field":["e"],"rule":"enum"}'}


class _FakeError:
    def __init__(self, validator):
        self.validator = validator
        self.absolute_schema_path = []
        self.absolute_path = []
        self.instance = None
        self.validator_value = None


@pytest.mark.parametrize("validator", ["x-custom-keyword", 7, None, "dependentSchemas"])
def test_unknown_or_non_str_validator_is_other(validator):
    assert derive(iter([_FakeError(validator)]), {}) == ArgsDetail(OTHER_RULE, None)


def test_module_is_pure():
    source = Path(args_detail.__file__).read_text(encoding="utf-8")
    for banned in ("environ", "getenv", "open(", "subprocess", "socket"):
        assert banned not in source
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith(("import ", "from ")):
            assert "ad_mcp" not in stripped
            assert "jsonschema" not in stripped


@pytest.mark.parametrize(
    ("schema", "instance", "expected"),
    [case[1:] for case in RULE_CASES],
    ids=[case[0] for case in RULE_CASES],
)
def test_wire_round_trip(schema, instance, expected):
    detail = derive(_errors(schema, instance), schema)
    assert from_wire(to_wire(detail), schema) == detail == expected
