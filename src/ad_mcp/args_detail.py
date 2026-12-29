"""Derive a fixed-vocabulary detail (rule, declared field path) from argument-check errors.

Standard library only: it never imports ``ad_mcp`` or jsonschema, reads no settings and does
no I/O, because the check process (``_validation_worker.py``) loads it by file path. The rule is
taken only from the fixed ``RULES`` allow-list (anything else is ``OTHER_RULE``); each field
segment is only a name the schema declares under ``properties`` (or, for the missing name of a
``required`` error, under ``required``) or a non-negative int index. No argument value, caller
key, pattern, enum member or validator message is ever read into a detail. At most
``MAX_ERRORS`` errors are pulled, lazily, and the pick among them is the least by
(rule, JSON pointer of field), so it does not depend on schema key order when an instance
yields at most ``MAX_ERRORS`` errors.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

MAX_ERRORS = 16
MAX_FIELD_SEGMENTS = 8
MAX_FIELD_CHARS = 128
MAX_WIRE_CHARS = 512
OTHER_RULE = "other"
RULES = frozenset(
    {
        "type",
        "enum",
        "const",
        "required",
        "pattern",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "uniqueItems",
        "minProperties",
        "maxProperties",
        "additionalProperties",
        "unevaluatedProperties",
        "unevaluatedItems",
        "items",
        "contains",
        "minContains",
        "maxContains",
        "dependentRequired",
        "anyOf",
        "oneOf",
        "not",
        "format",
    }
)

_NAME_MAPS = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")
_SINGLE_SUBSCHEMAS = (
    "items",
    "additionalItems",
    "additionalProperties",
    "unevaluatedItems",
    "unevaluatedProperties",
    "contains",
    "propertyNames",
    "not",
    "if",
    "then",
    "else",
)
_SUBSCHEMA_LISTS = ("allOf", "anyOf", "oneOf", "prefixItems")


@dataclass(frozen=True)
class ArgsDetail:
    rule: str
    field: tuple[str | int, ...] | None  # None: no declared segment exists


def _declared_names(schema: Any) -> frozenset[str]:
    """Names under any reachable ``properties`` map or ``required`` list."""
    names: set[str] = set()
    stack: list[Any] = [schema]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        properties = node.get("properties")
        if isinstance(properties, dict):
            names.update(key for key in properties if isinstance(key, str))
        required = node.get("required")
        if isinstance(required, list):
            names.update(item for item in required if isinstance(item, str))
        for key in _NAME_MAPS:
            value = node.get(key)
            if isinstance(value, dict):
                stack.extend(value.values())
        for key in _SINGLE_SUBSCHEMAS:
            if key in node:
                stack.append(node[key])
        for key in _SUBSCHEMA_LISTS:
            value = node.get(key)
            if isinstance(value, list):
                stack.extend(value)
    return frozenset(names)


def _pointer(field: Iterable[str | int]) -> str:
    return "/" + "/".join(str(s).replace("~", "~0").replace("/", "~1") for s in field)


def _index(x: Any) -> bool:
    return type(x) is int and x >= 0


def _field(error: Any, declared: frozenset[str]) -> tuple[str | int, ...]:
    tokens = list(error.absolute_schema_path)
    path = list(error.absolute_path)
    field: list[str | int] = []
    t = p = 0
    while t < len(tokens):
        token = tokens[t]
        if token == "properties":
            if t + 1 >= len(tokens) or p >= len(path):
                break
            name = tokens[t + 1]
            if not (isinstance(name, str) and name in declared and path[p] == name):
                break
            field.append(name)
            t += 2
            p += 1
        elif token in ("items", "unevaluatedItems"):
            if p >= len(path) or not _index(path[p]):
                break
            field.append(path[p])
            t += 1
            p += 1
        elif token == "prefixItems":
            if p >= len(path) or not _index(path[p]):
                break
            field.append(path[p])
            t += 2
            p += 1
        elif token in ("allOf", "anyOf", "oneOf", "dependentSchemas"):
            t += 2
        elif token in ("not", "then", "else", "$dynamicRef"):
            t += 1
        else:
            break
    if (
        error.validator == "required"
        and p == len(path)
        and t == len(tokens) - 1
        and isinstance(error.instance, dict)
        and isinstance(error.validator_value, list)
    ):
        for item in error.validator_value:
            if isinstance(item, str) and item in declared and item not in error.instance:
                field.append(item)
                break
    while field and (len(field) > MAX_FIELD_SEGMENTS or len(_pointer(field)) > MAX_FIELD_CHARS):
        field.pop()
    return tuple(field)


def _sort_key(detail: ArgsDetail) -> tuple[str, str]:
    return (detail.rule, _pointer(detail.field) if detail.field else "")


def derive(errors: Iterable[Any], schema: Any) -> ArgsDetail | None:
    """The least detail over at most ``MAX_ERRORS`` errors; None when there are none."""
    declared = _declared_names(schema)
    candidates = []
    for error in itertools.islice(errors, MAX_ERRORS):
        validator = error.validator
        rule = validator if isinstance(validator, str) and validator in RULES else OTHER_RULE
        candidates.append(ArgsDetail(rule, _field(error, declared) or None))
    if not candidates:
        return None
    return min(candidates, key=_sort_key)


def to_wire(detail: ArgsDetail) -> str:
    """The canonical JSON text of a detail."""
    return json.dumps(
        {"rule": detail.rule, "field": list(detail.field) if detail.field else None},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def from_wire(text: str, schema: Any) -> ArgsDetail | None:
    """The detail ``text`` canonically encodes for ``schema``; None (never raises) otherwise."""
    if not isinstance(text, str) or len(text) > MAX_WIRE_CHARS:
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict) or set(parsed) != {"rule", "field"}:
        return None
    rule, field = parsed["rule"], parsed["field"]
    if not isinstance(rule, str) or (rule not in RULES and rule != OTHER_RULE):
        return None
    if field is not None:
        if not isinstance(field, list) or not field or len(field) > MAX_FIELD_SEGMENTS:
            return None
        declared = _declared_names(schema)
        for segment in field:
            if not (_index(segment) or (isinstance(segment, str) and segment in declared)):
                return None
        if len(_pointer(field)) > MAX_FIELD_CHARS:
            return None
    detail = ArgsDetail(rule, tuple(field) if field else None)
    if to_wire(detail) != text:
        return None
    return detail
