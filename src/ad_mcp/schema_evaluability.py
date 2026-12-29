"""Whether a JSON Schema document can be evaluated from the document alone. Pure: no I/O.

Used by ``external_admission.admit`` before any argument is looked at. Nothing is fetched or
opened.
"""

from __future__ import annotations

import urllib.parse
from typing import Any

import jsonschema

_REF_KEYS = ("$ref", "$dynamicRef")
# Keywords that apply a subschema to the same value, consuming none of it.
_IN_PLACE_LISTS = ("allOf", "anyOf", "oneOf")
_IN_PLACE_ONE = ("not", "if", "then", "else")
_IN_PLACE_MAPS = ("dependentSchemas",)
_MISSING = object()


def _resolve(root: Any, ref: Any) -> Any:
    """The node a '#' or '#/...' JSON pointer names from root, else ``_MISSING``."""
    if not isinstance(ref, str) or not ref.startswith("#"):
        return _MISSING
    fragment = urllib.parse.unquote(ref[1:])
    if fragment == "":
        return root
    if not fragment.startswith("/"):
        return _MISSING  # anchors and plain names are not resolved
    node = root
    for raw in fragment[1:].split("/"):
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif (
            isinstance(node, list)
            and token.isascii()
            and token.isdigit()
            and (token == "0" or not token.startswith("0"))
            and len(token) <= len(str(len(node)))  # int() raises on very long digit strings
            and int(token) < len(node)
        ):
            node = node[int(token)]
        else:
            return _MISSING
    return node


def _dicts(root: Any) -> list[dict]:
    """Every dict in the document, walked with an explicit stack."""
    found: list[dict] = []
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            found.append(node)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return found


def _in_place_targets(root: Any, node: dict) -> list[dict]:
    """The subschemas node applies to the same value it is applied to."""
    targets: list[Any] = [_resolve(root, node[key]) for key in _REF_KEYS if key in node]
    for key in _IN_PLACE_LISTS:
        if isinstance(node.get(key), list):
            targets.extend(node[key])
    targets.extend(node[key] for key in _IN_PLACE_ONE if key in node)
    for key in _IN_PLACE_MAPS:
        if isinstance(node.get(key), dict):
            targets.extend(node[key].values())
    return [target for target in targets if isinstance(target, dict)]


def _has_in_place_cycle(root: Any, nodes: list[dict]) -> bool:
    """Whether in-place edges lead from a node back to itself (iterative depth-first walk)."""
    on_path: set[int] = set()
    done: set[int] = set()
    for start in nodes:
        if id(start) in done:
            continue
        on_path.add(id(start))
        stack = [(start, iter(_in_place_targets(root, start)))]
        while stack:
            node, edges = stack[-1]
            child = next(edges, None)
            if child is None:
                stack.pop()
                on_path.discard(id(node))
                done.add(id(node))
            elif id(child) in on_path:
                return True
            elif id(child) not in done:
                on_path.add(id(child))
                stack.append((child, iter(_in_place_targets(root, child))))
    return False


def evaluable(schema: Any) -> bool:
    """Whether schema is a valid dict schema whose every ref is a local pointer that ends."""
    if type(schema) is not dict:
        return False
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except (jsonschema.exceptions.SchemaError, RecursionError):
        return False
    nodes = _dicts(schema)
    for node in nodes:
        if node is not schema and "$id" in node:
            return False
        for key in _REF_KEYS:
            if key not in node:
                continue
            target = _resolve(schema, node[key])
            if target is _MISSING or not isinstance(target, (dict, bool)):
                return False
    return not _has_in_place_cycle(schema, nodes)
