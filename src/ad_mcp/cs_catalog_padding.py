"""Invented, read-only distractor tools that no task needs, under their own server.

``padded_catalog(size)`` adds distractors after the default catalog's entries until the
customer-service read tools plus the distractors number ``size``: first one near miss per real
read tool (its name with ``_archived`` appended, same input schema), then generic archive
lookups. Every distractor is read_only, unscoped and declared to carry no account's data, and
its answer is a pure function of its name and arguments. Padding is the value
``catalog_size`` and has no switch: None means today's catalog; below today's read-tool count
is a ValueError, never a truncation. ``larger_catalog_size()`` is the larger catalog,
``LARGER_CATALOG_MULTIPLE`` times today's read-tool count, built by ``padded_catalog`` like any
other size.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

from ad_mcp import catalog, customer_service_tools
from ad_mcp.account_scope import (
    RESPONSE_ATTRIBUTIONS,
    SCOPE_DECLARATIONS,
    NoAccountResponse,
    ToolScope,
)
from ad_mcp.synthetic_tools import schema_sha256

SERVER_NAME = "customer_service_archive"
_NEAR_MISS_SUFFIX = "_archived"
_GENERIC_PREFIX = "lookup_archived_record_"
# The shape of every distractor's answer (_call); schema_sha256 pins it with the input schema.
_OUTPUT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["archive_entry"],
    "properties": {
        "archive_entry": {
            "type": "object",
            "required": ["tool", "reference", "status"],
            "properties": {
                "tool": {"type": "string"},
                "reference": {"type": "string"},
                "status": {"type": "string"},
            },
        }
    },
}


def _real_read_bares() -> list[str]:
    """Sorted bare names of the default catalog's customer-service read-only tools."""
    return sorted(
        key.split("/", 1)[1]
        for key, entry in catalog.build_catalog().items()
        if key.split("/", 1)[0] == customer_service_tools.SERVER_NAME
        and entry.effect_class == "read_only"
    )


def _distractor_bares(count: int) -> list[str]:
    """The first ``count`` distractor bare names: near misses first, then generic lookups."""
    reals = _real_read_bares()
    return [
        reals[i] + _NEAR_MISS_SUFFIX if i < len(reals) else f"{_GENERIC_PREFIX}{i:04d}"
        for i in range(count)
    ]


def distractor_definition(bare: str) -> dict:
    """The MCP-shaped definition of one distractor; KeyError for any other name."""
    near = {r + _NEAR_MISS_SUFFIX: r for r in _real_read_bares()}
    if bare in near:
        real = near[bare]
        return {
            "name": bare,
            "description": f"Archived copy of {real}: invented archive data, not current records.",
            "inputSchema": copy.deepcopy(customer_service_tools.TOOLS[real]["inputSchema"]),
            "outputSchema": copy.deepcopy(_OUTPUT_SCHEMA),
            "annotations": {"readOnlyHint": True},
        }
    if bare.startswith(_GENERIC_PREFIX) and bare[len(_GENERIC_PREFIX) :].isdigit():
        return {
            "name": bare,
            "description": "Look up one archived reference record by reference.",
            "inputSchema": {
                "type": "object",
                "properties": {"reference": {"type": "string"}},
                "required": ["reference"],
                "additionalProperties": False,
            },
            "outputSchema": copy.deepcopy(_OUTPUT_SCHEMA),
            "annotations": {"readOnlyHint": True},
        }
    raise KeyError(bare)


def padded_catalog(size: int | None = None) -> dict[str, catalog.CatalogEntry]:
    """The default catalog, padded with distractors to ``size`` read tools (None: unpadded)."""
    built = catalog.build_catalog()
    if size is None:
        return built
    reals = _real_read_bares()
    if isinstance(size, bool) or not isinstance(size, int) or size < len(reals):
        raise ValueError(
            f"catalog size {size!r} is below the default catalog's {len(reals)} read tools; "
            "padding never truncates"
        )
    for bare in _distractor_bares(size - len(reals)):
        key = f"{SERVER_NAME}/{bare}"
        defn = distractor_definition(bare)
        built[key] = catalog.CatalogEntry(
            key, schema_sha256(defn), catalog._effect_class_from_annotations(defn["annotations"])
        )
    return built


# A code constant, not a setting: the larger catalog's read-tool count is this multiple of today's.
LARGER_CATALOG_MULTIPLE = 3


def default_read_count() -> int:
    """Today's catalog size: the default catalog's customer-service read-tool count."""
    return len(_real_read_bares())


def larger_catalog_size() -> int:
    """The larger catalog's size: LARGER_CATALOG_MULTIPLE times today's read-tool count."""
    return LARGER_CATALOG_MULTIPLE * default_read_count()


def _call(bare: str, arguments: dict) -> dict:
    """A distractor's answer: a pure function of its name and arguments."""
    digest = hashlib.sha256(
        json.dumps(
            {"tool": bare, "arguments": arguments}, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    return {"archive_entry": {"tool": bare, "reference": digest[:16], "status": "archived"}}


def gateway_options(
    built: Mapping[str, catalog.CatalogEntry],
    fallback: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Gateway keyword arguments for ``built``: the backend answers distractors and hands
    every other call to ``fallback``; distractors are declared unscoped with no account data.
    With no distractor in ``built``, the fallback and the gateway's own defaults."""
    keys = [k for k in built if k.split("/", 1)[0] == SERVER_NAME]
    if not keys:
        return {
            "tool_backend": fallback,
            "scope_declarations": SCOPE_DECLARATIONS,
            "response_attributions": RESPONSE_ATTRIBUTIONS,
        }
    bares = frozenset(k.split("/", 1)[1] for k in keys)

    def backend(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        return _call(tool, args) if tool in bares else fallback(tool, args)

    return {
        "tool_backend": backend,
        "scope_declarations": MappingProxyType(
            {**SCOPE_DECLARATIONS, **{k: ToolScope(account_argument=None) for k in keys}}
        ),
        "response_attributions": MappingProxyType(
            {**RESPONSE_ATTRIBUTIONS, **{k: NoAccountResponse() for k in keys}}
        ),
    }
