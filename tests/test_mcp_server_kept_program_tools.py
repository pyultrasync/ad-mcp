"""The kept-program tools on the no-config stdio server: listed read-only, answered from the
kept store only, never through the gateway, a minted capability, a tool or a model."""

from __future__ import annotations

import asyncio
import json

import pytest
from mcp import Client

from ad_mcp import (
    cli,
    contract,
    cs_model_client,
    external_config,
    kept_programs,
    mcp_server,
    record,
    reviewed_approval,
    store,
    synthetic_tools,
)

CODE_A = 'x = "CODEMARK_A_91"'
CODE_B = 'y = "CODEMARK_B_92"'


def _seed(root, code, need, reviewed):
    sha = contract.code_sha256(code)
    kept_programs.keep(
        root,
        {"code": code, "code_sha256": sha, "trust_tier": "generated_unreviewed"},
        ["alpha/fetch"],
        need,
    )
    if reviewed:
        path = root / f"{kept_programs.kept_name(sha)}@{kept_programs.VERSION}.json"
        entry = json.loads(path.read_text(encoding="utf-8"))
        store.put(root, {**entry, "trust_tier": reviewed_approval.REVIEWED_TIER})
    return kept_programs.kept_name(sha)


@pytest.fixture
def seeded():
    root = kept_programs.store_root()
    a = _seed(root, CODE_A, "overdue invoices per customer", reviewed=False)
    b = _seed(root, CODE_B, "open tickets per customer", reviewed=True)
    return a, b


@pytest.fixture
def forwarded(monkeypatch):
    calls: list[str] = []

    def _spy(label):
        def _raise(*args, **kwargs):
            calls.append(label)
            raise AssertionError(label)

        return _raise

    monkeypatch.setattr(synthetic_tools, "call", _spy("synthetic_tools.call"))
    monkeypatch.setattr(cs_model_client, "_run_transport", _spy("_run_transport"))
    return calls, _spy


def _spy_server(forwarded):
    _calls, spy = forwarded

    class _SpyGateway:
        call = staticmethod(spy("gateway.call"))
        release_execution = staticmethod(spy("gateway.release_execution"))

    return mcp_server.build_server(_SpyGateway(), spy("mint"))


def _run(server, steps):
    async def scenario():
        async with Client(server) as client:
            return [await step(client) for step in steps]

    return asyncio.run(scenario())


def test_listing_holds_kept_tools_read_only(forwarded):
    server = _spy_server(forwarded)
    [listed] = _run(server, [lambda c: c.list_tools()])
    by_name = {t.name: t for t in listed.tools}
    assert set(synthetic_tools.TOOLS) | {
        mcp_server.KEPT_SEARCH_TOOL,
        mcp_server.KEPT_DESCRIBE_TOOL,
    } <= set(by_name)
    for name in (mcp_server.KEPT_SEARCH_TOOL, mcp_server.KEPT_DESCRIBE_TOOL):
        assert by_name[name].annotations.read_only_hint is True
    assert forwarded[0] == []


def test_search_reports_both_tiers(seeded, forwarded):
    a, b = seeded
    server = _spy_server(forwarded)
    [result] = _run(
        server, [lambda c: c.call_tool(mcp_server.KEPT_SEARCH_TOOL, {"word": "customer"})]
    )
    assert not result.is_error
    programs = result.structured_content["programs"]
    assert [p["name"] for p in programs] == sorted([a, b])
    tiers = {p["name"]: p["trust_tier"] for p in programs}
    assert tiers[a] == "generated_unreviewed"
    assert tiers[b] == reviewed_approval.REVIEWED_TIER
    assert forwarded[0] == []


def test_describe_returns_listed_fields_and_no_code(seeded, forwarded):
    a, _b = seeded
    server = _spy_server(forwarded)
    [result] = _run(
        server,
        [
            lambda c: c.call_tool(
                mcp_server.KEPT_DESCRIBE_TOOL, {"name": a, "version": "1.0.0"}
            )
        ],
    )
    assert not result.is_error
    assert set(result.structured_content["program"]) == set(kept_programs.LISTED_FIELDS) | {
        "input_names",
        "input_names_determined",
    }
    assert "CODEMARK_A_91" not in result.content[0].text
    assert forwarded[0] == []


@pytest.mark.parametrize(
    ("code", "names"),
    [
        pytest.param(
            'def run(tools, args):\n'
            '    mark = "CODEMARK_C_93"\n'
            '    return [mark, args["customer_id"], args.get("status")]\n',
            ["customer_id", "status"],
            id="reads-two-names",
        ),
        pytest.param(
            'def run(tools, args):\n    return "CODEMARK_C_93"\n', [], id="reads-no-input"
        ),
        pytest.param(
            'def run(tools, args):\n'
            '    mark = "CODEMARK_C_93"\n'
            '    return [mark, args["customer_id"], args["sta" + "tus"]]\n',
            None,
            id="undetermined",
        ),
    ],
)
def test_describe_gives_the_input_names_the_code_reads(forwarded, code, names):
    """Fails if a served description gives wrong input names, any code, or runs something."""
    name = _seed(kept_programs.store_root(), code, "overdue invoices", reviewed=False)
    server = _spy_server(forwarded)
    [result] = _run(
        server,
        [
            lambda c: c.call_tool(
                mcp_server.KEPT_DESCRIBE_TOOL, {"name": name, "version": "1.0.0"}
            )
        ],
    )
    assert not result.is_error
    program = result.structured_content["program"]
    assert program["input_names"] == names
    assert program["input_names_determined"] is (names is not None)
    assert json.loads(result.content[0].text) == result.structured_content
    dump = result.model_dump_json()
    assert "CODEMARK_C_93" not in dump
    assert "def run" not in dump
    if names is None:
        assert "customer_id" not in dump
    assert forwarded[0] == []


def test_describe_unknown_name_is_kept_not_found(seeded, forwarded):
    server = _spy_server(forwarded)
    [result] = _run(
        server,
        [
            lambda c: c.call_tool(
                mcp_server.KEPT_DESCRIBE_TOOL,
                {"name": "kept.get_" + "0" * 64, "version": "1.0.0"},
            )
        ],
    )
    assert result.is_error is True
    assert result.content[0].text == "kept_not_found"
    assert forwarded[0] == []


def test_invalid_arguments_are_refused(seeded, forwarded):
    a, _b = seeded
    server = _spy_server(forwarded)
    search, describe = _run(
        server,
        [
            lambda c: c.call_tool(mcp_server.KEPT_SEARCH_TOOL, {"word": 3}),
            lambda c: c.call_tool(mcp_server.KEPT_DESCRIBE_TOOL, {"name": a}),
        ],
    )
    for result in (search, describe):
        assert result.is_error is True
        assert result.content[0].text == mcp_server.KEPT_INVALID_ARGS
    assert forwarded[0] == []


def test_serve_stdio_default_config_serves_kept_tools_without_tool_calls(
    tmp_path, monkeypatch, seeded, forwarded
):
    a, b = seeded
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    seen: dict = {}

    async def run(server):
        async with Client(server) as client:
            seen["listed"] = await client.list_tools()
            seen["search"] = await client.call_tool(
                mcp_server.KEPT_SEARCH_TOOL, {"word": "customer"}
            )
            seen["describe"] = await client.call_tool(
                mcp_server.KEPT_DESCRIBE_TOOL, {"name": a, "version": kept_programs.VERSION}
            )

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    record_path = tmp_path / "r.jsonl"
    cli.main(["serve-stdio", "--record", str(record_path)])

    names = {t.name for t in seen["listed"].tools}
    assert {mcp_server.KEPT_SEARCH_TOOL, mcp_server.KEPT_DESCRIBE_TOOL} <= names
    assert not seen["search"].is_error
    tiers = {p["name"]: p["trust_tier"] for p in seen["search"].structured_content["programs"]}
    assert tiers == {a: "generated_unreviewed", b: reviewed_approval.REVIEWED_TIER}
    assert not seen["describe"].is_error
    assert seen["describe"].structured_content["program"]["name"] == a
    if record_path.exists():
        assert all(e["kind"] != "tool_call" for e in record.read(record_path))
    assert forwarded[0] == []
