"""Print the dependency entries a saved operation pins for the external server's tools.

Reached only from ``ad-mcp pin-entries`` once an external-server config is loaded. The
credential is passed only to ``http_transport.open_session`` and never into the report.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

import httpx2

from ad_mcp import catalog, external_admission, http_transport, upstream_session
from ad_mcp.external_config import ExternalServerConfig, ToolDeclaration, UpstreamSpec

# The reserved server name in ``server/tool`` identifiers; distinct from
# ``synthetic_tools.SERVER_NAME``.
EXTERNAL_SERVER_NAME = external_admission.SERVER_NAME


class UnlistedReason(str, Enum):
    TOOL_NOT_LISTED = "tool_not_listed"


class NamedRefusal(str, Enum):
    UNKNOWN_UPSTREAM = "unknown_upstream"


def _default_transport() -> httpx2.AsyncBaseTransport:
    """The real HTTP transport; the one seam tests replace."""
    return httpx2.AsyncHTTPTransport()


def dependency_entry(
    declaration: ToolDeclaration, listed: http_transport.ListedTool
) -> dict[str, str]:
    """The operation-contract dependency entry for one configured, listed tool."""
    return {
        "tool": f"{EXTERNAL_SERVER_NAME}/{declaration.name}",
        # The contract's hash rule with the output schema absent, as
        # stdio_transport.verify_listing hashes a listing with no output schema.
        "schema_sha256": external_admission.listed_schema_sha256(listed.input_schema),
        "effect_class": catalog._effect_class_from_annotations(
            {"readOnlyHint": declaration.read_only}
        ),
    }


def build_report(config: ExternalServerConfig) -> dict[str, Any]:
    """List the server's tools and report an entry or an unlisted reason per configured tool.

    Listed tools not in the config are ignored. An ``HttpTransportError`` propagates
    unchanged; it is already sanitized.
    """
    with upstream_session.open_upstream(
        config, transport_factory=_default_transport
    ) as session:
        listed = {t.name: t for t in session.list_tools()}
    dependencies: list[dict[str, str]] = []
    unlisted: list[dict[str, str]] = []
    for declaration in config.tools:
        if declaration.name in listed:
            dependencies.append(dependency_entry(declaration, listed[declaration.name]))
        else:
            unlisted.append(
                {
                    "tool": f"{EXTERNAL_SERVER_NAME}/{declaration.name}",
                    "reason": UnlistedReason.TOOL_NOT_LISTED.value,
                }
            )
    return {"server": EXTERNAL_SERVER_NAME, "dependencies": dependencies, "unlisted": unlisted}


def build_named_report(spec: UpstreamSpec) -> dict[str, Any]:
    """List one named upstream and report an entry per listed tool in name order, plus an
    unlisted reason per configured tool it does not list. Opens only this upstream. A tool is
    read_only only when the operator's config declares it read-only; its own annotations never
    count. An HttpTransportError propagates unchanged."""
    # Imported here: list_upstream_tools imports this module at its top.
    from ad_mcp import list_upstream_tools

    with list_upstream_tools.open_spec(spec) as session:
        listed = {t.name: t for t in session.list_tools()}
    overrides = spec.read_only_overrides
    dependencies = [
        {
            "tool": f"{spec.name}/{name}",
            "schema_sha256": external_admission.listed_schema_sha256(listed[name].input_schema),
            "effect_class": catalog._effect_class_from_annotations(
                {"readOnlyHint": overrides.get(name) is True}
            ),
        }
        for name in sorted(listed)
    ]
    unlisted = [
        {"tool": f"{spec.name}/{d.name}", "reason": UnlistedReason.TOOL_NOT_LISTED.value}
        for d in spec.tools or ()
        if d.name not in listed
    ]
    return {"server": spec.name, "dependencies": dependencies, "unlisted": unlisted}
