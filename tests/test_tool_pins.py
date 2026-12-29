"""Hermetic tests for the per-upstream tool pin store (report only)."""

from __future__ import annotations

import asyncio
import os
import stat
import sys
from pathlib import Path

import mcp.types
import pytest

from ad_mcp import http_transport, tool_listing_record, tool_pins, upstream_session
from ad_mcp.external_config import StdioCommand
from ad_mcp.http_transport import ListedTool, input_schema_sha256
from ad_mcp.tool_pins import ChangeReason, PinChange, PinRefusal, PinStoreError

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"


def _tool(
    name: str,
    input_schema: dict | None = None,
    output_schema: dict | None = None,
    annotations: dict | None = None,
) -> ListedTool:
    schema = {"type": "object"} if input_schema is None else input_schema
    return ListedTool(
        name, schema, input_schema_sha256(schema), output_schema, None, None, annotations
    )


def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    out = tmp_path / "out"
    repo.mkdir()
    out.mkdir()
    return repo, out


def _listing() -> list[ListedTool]:
    return [
        _tool("alpha", {"type": "object", "properties": {"a": {"type": "string"}}}),
        _tool("beta", output_schema={"type": "object"}, annotations={"readOnlyHint": True}),
        _tool("gamma"),
    ]


def test_fingerprint_is_stable_across_key_order() -> None:
    one = _tool(
        "t",
        {"type": "object", "properties": {"x": {"type": "integer"}}},
        {"b": 1, "a": 2},
        {"readOnlyHint": True, "destructiveHint": False},
    )
    two = _tool(
        "t",
        {"properties": {"x": {"type": "integer"}}, "type": "object"},
        {"a": 2, "b": 1},
        {"destructiveHint": False, "readOnlyHint": True},
    )
    assert tool_pins.fingerprint(one) == tool_pins.fingerprint(two)


@pytest.mark.parametrize("part", ["input_schema", "output_schema", "annotations"])
def test_changing_one_part_changes_only_that_key(part: str) -> None:
    base = {"input_schema": {"type": "object"}, "output_schema": None, "annotations": None}
    changed = dict(base)
    changed[part] = {"type": "object", "changed": True}
    before = tool_pins.fingerprint(_tool("t", **base))
    after = tool_pins.fingerprint(_tool("t", **changed))
    assert set(before) == set(after) == {"input_schema", "output_schema", "annotations"}
    assert {k for k in before if before[k] != after[k]} == {part}


def test_only_the_changed_output_schema_is_reported() -> None:
    pins = tool_pins.pins_of(_listing())
    current = _listing()
    current[1] = _tool("beta", output_schema={"type": "array"}, annotations={"readOnlyHint": True})
    assert tool_pins.diff(pins, current) == (
        PinChange("beta", (ChangeReason.OUTPUT_SCHEMA_CHANGED,)),
    )


def test_diff_reports_each_reason_sorted_by_name() -> None:
    pins = tool_pins.pins_of(_listing())
    current = [
        _tool("aardvark"),
        _tool("alpha", {"type": "object"}),
        _tool("beta", output_schema={"type": "object"}, annotations={"readOnlyHint": False}),
    ]
    assert tool_pins.diff(pins, current) == (
        PinChange("aardvark", (ChangeReason.TOOL_ADDED,)),
        PinChange("alpha", (ChangeReason.INPUT_SCHEMA_CHANGED,)),
        PinChange("beta", (ChangeReason.ANNOTATIONS_CHANGED,)),
        PinChange("gamma", (ChangeReason.TOOL_REMOVED,)),
    )


def test_write_inside_the_repository_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, out = _dirs(tmp_path)
    pins = tool_pins.pins_of(_listing())

    direct = repo / "pins.json"
    with pytest.raises(PinStoreError) as info:
        tool_pins.write_pins(direct, "external", pins, repo_root=repo)
    assert info.value.reason is PinRefusal.INSIDE_REPOSITORY
    assert not direct.exists()

    monkeypatch.chdir(repo)
    with pytest.raises(PinStoreError) as info:
        tool_pins.write_pins(Path("relative.json"), "external", pins, repo_root=repo)
    assert info.value.reason is PinRefusal.INSIDE_REPOSITORY
    assert not (repo / "relative.json").exists()

    inside = repo / "inside"
    inside.mkdir()
    link = out / "link"
    os.symlink(inside, link)
    with pytest.raises(PinStoreError) as info:
        tool_pins.write_pins(link / "pins.json", "external", pins, repo_root=repo)
    assert info.value.reason is PinRefusal.INSIDE_REPOSITORY
    assert not (inside / "pins.json").exists()


def test_round_trip(tmp_path: Path) -> None:
    repo, out = _dirs(tmp_path)
    path = out / "pins.json"
    listing = _listing()
    tool_pins.write_pins(path, "external", tool_pins.pins_of(listing), repo_root=repo)
    read = tool_pins.read_pins(path, "external", repo_root=repo)
    assert read == tool_pins.pins_of(listing)
    assert tool_pins.diff(read, listing) == ()
    assert tool_pins.read_pins(path, "other", repo_root=repo) is None


def test_other_upstreams_are_kept_and_the_file_is_owner_only(tmp_path: Path) -> None:
    repo, out = _dirs(tmp_path)
    path = out / "pins.json"
    a_pins = tool_pins.pins_of(_listing())
    tool_pins.write_pins(path, "a", a_pins, repo_root=repo)
    tool_pins.write_pins(path, "b", tool_pins.pins_of([_tool("solo")]), repo_root=repo)
    assert tool_pins.read_pins(path, "a", repo_root=repo) == a_pins
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_malformed_file_is_refused_and_left_untouched(tmp_path: Path) -> None:
    repo, out = _dirs(tmp_path)
    path = out / "pins.json"
    original = b'{"format_version": 1, "upstreams": {"a": {"t": {"input_schema": 3}}}}\n'
    path.write_bytes(original)
    with pytest.raises(PinStoreError) as info:
        tool_pins.write_pins(path, "a", tool_pins.pins_of(_listing()), repo_root=repo)
    assert info.value.reason is PinRefusal.MALFORMED
    assert str(info.value) == "malformed"
    assert path.read_bytes() == original


def test_check_listing_pins_once_then_reports(tmp_path: Path) -> None:
    repo, out = _dirs(tmp_path)
    path = out / "pins.json"

    assert tool_pins.check_listing("external", _listing(), env={}, repo_root=repo) == ()
    assert list(out.iterdir()) == []

    env = {"AD_MCP_TOOL_PIN_PATH": str(path)}
    assert tool_pins.check_listing("external", _listing(), env=env, repo_root=repo) == ()
    assert path.exists()
    written = path.read_bytes()

    changed = _listing()[:2]
    assert tool_pins.check_listing("external", changed, env=env, repo_root=repo) == (
        PinChange("gamma", (ChangeReason.TOOL_REMOVED,)),
    )
    assert path.read_bytes() == written


def test_repo_root_matches_the_tool_listing_record() -> None:
    assert tool_pins._REPO_ROOT == tool_listing_record._REPO_ROOT


class _FakeClient:
    async def list_tools(self, cursor: str | None = None) -> mcp.types.ListToolsResult:
        return mcp.types.ListToolsResult(
            tools=[
                mcp.types.Tool(
                    name="hinted",
                    inputSchema={"type": "object"},
                    annotations=mcp.types.ToolAnnotations(
                        read_only_hint=True, destructive_hint=False
                    ),
                ),
                mcp.types.Tool(name="plain", inputSchema={"type": "object"}),
            ],
            next_cursor=None,
        )


def test_listing_carries_the_server_annotations() -> None:
    listed = asyncio.run(http_transport.list_all_tools(_FakeClient()))
    by_name = {t.name: t for t in listed}
    assert by_name["hinted"].annotations == {"readOnlyHint": True, "destructiveHint": False}
    assert by_name["plain"].annotations is None


def test_stdio_listing_is_pinned_then_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, out = _dirs(tmp_path)
    monkeypatch.setattr(tool_pins, "_REPO_ROOT", repo)
    path = out / "pins.json"
    env = {"AD_MCP_TOOL_PIN_PATH": str(path)}
    stdio = StdioCommand(
        command=sys.executable,
        args=("-I", str(STUB), str(tmp_path / "pid"), "serve"),
        env=(),
    )
    with upstream_session.open_stdio_session(stdio) as session:
        assert tool_pins.check_listing("external", session.list_tools(), env=env) == ()
    assert path.exists()
    with upstream_session.open_stdio_session(stdio) as session:
        assert tool_pins.check_listing("external", session.list_tools(), env=env) == ()
