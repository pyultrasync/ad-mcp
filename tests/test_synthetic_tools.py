"""synthetic_tools.schema_sha256: the RFC 8785 style canonical hash CONTRACT.md pins."""

import copy
import hashlib
import json

from ad_mcp import synthetic_tools


def test_schema_sha256_is_stable_across_equivalent_key_order():
    """Fails if schema_sha256 stops sorting keys before hashing, so dict order would matter."""
    tool = synthetic_tools.TOOLS["list_invoices"]
    reordered = {
        "annotations": tool["annotations"],
        "outputSchema": copy.deepcopy(tool["outputSchema"]),
        "name": tool["name"],
        "description": tool["description"],
        "inputSchema": copy.deepcopy(tool["inputSchema"]),
    }
    assert synthetic_tools.schema_sha256(tool) == synthetic_tools.schema_sha256(reordered)


def test_schema_sha256_changes_with_an_edited_schema():
    """Fails if schema_sha256 stops depending on the actual schema contents."""
    tool = synthetic_tools.TOOLS["list_invoices"]
    edited = copy.deepcopy(tool)
    edited["inputSchema"]["properties"]["customer_id"]["type"] = "integer"
    assert synthetic_tools.schema_sha256(tool) != synthetic_tools.schema_sha256(edited)


def test_schema_sha256_does_not_escape_non_ascii_characters():
    """Fails if ensure_ascii stops being False, which would \\uXXXX-escape a non-ASCII title.

    Hashes the literal, un-escaped UTF-8 bytes independently of
    synthetic_tools.py and checks schema_sha256 agrees with that, not with
    the \\uXXXX-escaped form ``json.dumps(..., ensure_ascii=True)`` would
    produce.
    """
    tool = copy.deepcopy(synthetic_tools.TOOLS["list_invoices"])
    tool["inputSchema"]["title"] = "café"
    pinned = {"inputSchema": tool["inputSchema"], "outputSchema": tool["outputSchema"]}
    literal = json.dumps(pinned, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    escaped = json.dumps(pinned, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert literal != escaped  # otherwise this test would prove nothing
    assert (
        synthetic_tools.schema_sha256(tool) == hashlib.sha256(literal.encode("utf-8")).hexdigest()
    )
    assert (
        synthetic_tools.schema_sha256(tool) != hashlib.sha256(escaped.encode("utf-8")).hexdigest()
    )
