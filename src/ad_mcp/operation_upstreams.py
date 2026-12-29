"""Resolve the named upstreams an operation's ``dependencies`` reference.

Pure: opens no connection and reads no file, setting or environment variable.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from ad_mcp import catalog, contract
from ad_mcp.external_config import ConfigError, ConfigErrorReason


def resolve(operation: Mapping[str, Any], upstreams: Iterable[str]) -> tuple[str, ...]:
    """Return each upstream the operation references, once, in first-reference order.

    ``upstreams`` is the loaded config (``external_config.load_upstreams``' mapping,
    iterated for its names) or the names alone. A server in ``catalog.SERVER_MODULES``
    is in-process, never an upstream. A dependency that is not a dict with a str ``tool``
    holding '/' with a non-empty server part, or that starts with the ``op:`` composition
    prefix, is skipped and left to ``contract.validate``. An upstream the config does not
    name raises ``ConfigError(ConfigErrorReason.MISSING_EXTERNAL_SERVER, <name>)``, the
    reason ``external_config.load`` raises for a config with no ``external`` upstream.
    """
    configured = frozenset(upstreams)
    dependencies = operation.get("dependencies")
    if type(dependencies) is not list:
        return ()
    resolved: list[str] = []
    for dependency in dependencies:
        tool = dependency.get("tool") if type(dependency) is dict else None
        if type(tool) is not str or tool.startswith(contract._OPERATION_DEPENDENCY_PREFIX):
            continue
        server, sep, _ = tool.partition("/")
        if sep == "" or server == "" or server in catalog.SERVER_MODULES or server in resolved:
            continue
        if server not in configured:
            raise ConfigError(ConfigErrorReason.MISSING_EXTERNAL_SERVER, server)
        resolved.append(server)
    return tuple(resolved)
