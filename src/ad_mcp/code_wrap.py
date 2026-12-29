"""Wrap bare Code Mode code as a model-written operation with derived dependencies.

This module is pure: it reads no setting, no environment variable and no file, and it
opens no connection. Dependency derivation is static (``ast``) only: the dependencies are
exactly the tools the code names in ``tools.call`` with a literal string name, where
``tools`` is the first parameter of the top-level ``run`` function. Any other use of that
name, or of a name that could reach a tool another way, is refused with a typed reason.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from enum import Enum
from typing import Any

from ad_mcp import contract
from ad_mcp.catalog import CatalogEntry

ENTRYPOINT = "run"
DEFAULT_NAME = "wrapped.get_bare_code"
DEFAULT_SESSION_ID = "wrap-session"
DEFAULT_AUTHOR_REF = "ref-wrap"
_MODEL_WRITTEN_TIER = "generated_unreviewed"
_FORBIDDEN_NAMES = frozenset(
    {
        "_Tools",
        "locals",
        "vars",
        "globals",
        "eval",
        "exec",
        "compile",
        "getattr",
        "setattr",
        "__import__",
    }
)
_PRELUDE_PREFIX = "_ad_mcp"


class WrapRefusal(str, Enum):
    NOT_PARSEABLE = "wrap_not_parseable"
    NO_ENTRYPOINT = "wrap_no_entrypoint"
    TOOL_NAME_NOT_STATIC = "wrap_tool_name_not_static"
    UNKNOWN_TOOL = "wrap_unknown_tool"


class WrapRefused(Exception):
    """A typed wrap refusal; its message is ``<reason>: <field>`` and never holds code text."""

    def __init__(self, reason: WrapRefusal, field: str) -> None:
        super().__init__(f"{reason.value}: {field}")
        self.reason = reason
        self.field = field


def derive_tool_names(code: str) -> tuple[str, ...]:
    """Return the sorted unique tool names the code passes literally to ``tools.call``."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        raise WrapRefused(WrapRefusal.NOT_PARSEABLE, "code") from None
    tools_name: str | None = None
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef) and stmt.name == ENTRYPOINT:
            params = [*stmt.args.posonlyargs, *stmt.args.args]
            if params:
                tools_name = params[0].arg
                break
    if tools_name is None:
        raise WrapRefused(WrapRefusal.NO_ENTRYPOINT, ENTRYPOINT)
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    collected: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Name):
            continue
        if node.id in _FORBIDDEN_NAMES or node.id.startswith(_PRELUDE_PREFIX):
            raise WrapRefused(WrapRefusal.TOOL_NAME_NOT_STATIC, f"line {node.lineno}")
        if node.id != tools_name:
            continue
        parent = parents.get(node)
        grandparent = parents.get(parent) if parent is not None else None
        if (
            isinstance(parent, ast.Attribute)
            and parent.attr == "call"
            and isinstance(parent.ctx, ast.Load)
            and isinstance(grandparent, ast.Call)
            and grandparent.func is parent
            and len(grandparent.args) >= 1
            and isinstance(grandparent.args[0], ast.Constant)
            and type(grandparent.args[0].value) is str
        ):
            collected.append(grandparent.args[0].value)
            continue
        raise WrapRefused(WrapRefusal.TOOL_NAME_NOT_STATIC, f"line {node.lineno}")
    return tuple(sorted(set(collected)))


def derive_input_names(code: str) -> tuple[str, ...] | None:
    """Return the sorted unique input names the code reads, () when it reads none, or None when
    they cannot be determined. A read is ``args["name"]`` or ``args.get("name", ...)`` with a
    literal string, where ``args`` is the second parameter of the top-level ``run``. Any other
    use or rebinding of that name or of ``run`` gives None, never a partial list."""
    try:
        derive_tool_names(code)
    except WrapRefused:
        return None
    tree = ast.parse(code)
    run_def = next(s for s in tree.body if isinstance(s, ast.FunctionDef) and s.name == ENTRYPOINT)
    params = [*run_def.args.posonlyargs, *run_def.args.args]
    if len(params) < 2 or run_def.decorator_list:
        return None
    inputs = params[1]
    names: set[str] = set()
    reads: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            read, key = node.value, node.slice
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
        ):
            read, key = node.func.value, node.args[0]
        else:
            continue
        if (
            isinstance(read, ast.Name)
            and read.id == inputs.arg
            and isinstance(key, ast.Constant)
            and type(key.value) is str
        ):
            names.add(key.value)
            reads.add(read)
    fixed = {ENTRYPOINT, inputs.arg}
    for node in ast.walk(tree):
        if (
            node is run_def
            or node is inputs
            or node in reads
            or isinstance(node, (ast.Constant, ast.Attribute, ast.keyword))
        ):
            continue
        if any(type(v) is str and v in fixed for _, v in ast.iter_fields(node)):
            return None
    return tuple(sorted(names))


def wrap(
    code: str,
    entries: Mapping[str, CatalogEntry],
    *,
    created_at: str,
    name: str = DEFAULT_NAME,
    session_id: str = DEFAULT_SESSION_ID,
    author_ref: str = DEFAULT_AUTHOR_REF,
) -> dict[str, Any]:
    """Wrap bare code as a ``generated_unreviewed`` operation whose dependencies are derived."""
    tools = derive_tool_names(code)
    for tool in tools:
        if tool not in entries:
            raise WrapRefused(WrapRefusal.UNKNOWN_TOOL, tool)
    dependencies = [
        {
            "tool": t,
            "schema_sha256": entries[t].schema_sha256,
            "effect_class": entries[t].effect_class,
        }
        for t in tools
    ]
    effect_class = max(
        (d["effect_class"] for d in dependencies),
        key=lambda e: contract._EFFECT_RANK[e],
        default="read_only",
    )
    return {
        "name": name,
        "version": "1.0.0",
        "summary": "Bare Code Mode code wrapped as a model-written operation.",
        "docstring": (
            "Dependencies are exactly the tools the code names in tools.call with a literal "
            "name, read statically."
        ),
        "language": "python-3.11",
        "entrypoint": ENTRYPOINT,
        "code": code,
        "code_sha256": contract.code_sha256(code),
        "dependencies": dependencies,
        "inputs": {"type": "object"},
        "outputs": {},
        "errors": [],
        "effect_class": effect_class,
        "examples": [{"args": {}, "expected": None}],
        "trust_tier": _MODEL_WRITTEN_TIER,
        "owner": "project",
        "visibility": "session:" + session_id,
        "provenance": {
            "created_at": created_at,
            "session_id": session_id,
            "author_ref": author_ref,
            "source_task_ids": [],
        },
    }
