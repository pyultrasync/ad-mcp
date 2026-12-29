"""The gateway's own declaration of what each synthetic tool is.

MCP tool annotations (for example ``readOnlyHint``) are an untrusted hint
from whatever defines the tool. The catalog restates the effect class as
the gateway's own decision, derived from those hints once at catalog build
time, and never trusted again at call time.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType, ModuleType
from typing import Any

from ad_mcp import customer_service_tools, synthetic_tools


@dataclass(frozen=True)
class CatalogEntry:
    tool: str
    schema_sha256: str
    effect_class: str


def _effect_class_from_annotations(annotations: dict[str, object]) -> str:
    if annotations.get("readOnlyHint"):
        return "read_only"
    if annotations.get("idempotentHint"):
        return "idempotent_write"
    return "external_effect"


# Every in-process server module by its SERVER_NAME; each has TOOLS and call.
SERVER_MODULES: Mapping[str, ModuleType] = MappingProxyType(
    {
        synthetic_tools.SERVER_NAME: synthetic_tools,
        customer_service_tools.SERVER_NAME: customer_service_tools,
    }
)


def tool_definition(key: str) -> dict[str, Any]:
    """The MCP-shaped tool a ``server/tool`` catalog key names, from its own server module.
    A distractor key (cs_catalog_padding.SERVER_NAME) resolves to its padding definition."""
    server, bare = key.split("/", 1)
    # Imported here: cs_catalog_padding imports this module at load time.
    from ad_mcp import cs_catalog_padding

    if server == cs_catalog_padding.SERVER_NAME:
        return cs_catalog_padding.distractor_definition(bare)
    return SERVER_MODULES[server].TOOLS[bare]


def build_catalog() -> dict[str, CatalogEntry]:
    """Build the catalog of every known tool, keyed by ``server/tool``."""
    entries: dict[str, CatalogEntry] = {}
    for server, module in SERVER_MODULES.items():
        for name, tool in module.TOOLS.items():
            key = f"{server}/{name}"
            entries[key] = CatalogEntry(
                tool=key,
                schema_sha256=synthetic_tools.schema_sha256(tool),
                effect_class=_effect_class_from_annotations(tool.get("annotations", {})),
            )
    return entries
