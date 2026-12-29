"""Hermetic tests for ``code_wrap``: static dependency derivation, refusals, the per-run
capability a wrapped operation gets, and the ``ad-mcp wrap-code`` command."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    cli,
    code_wrap,
    contract,
    customer_service_tools,
    gateway,
    monty_executor,
    record,
)
from ad_mcp.catalog import CatalogEntry
from ad_mcp.gateway import Gateway

CREATED_AT = "2026-12-04T00:00:00+00:00"

GET_CUSTOMER_CODE = (
    "def run(tools, args):\n"
    '    return tools.call("ledger/get_customer", {"customer_id": args["customer_id"]})\n'
)
LIST_INVOICES_CODE = (
    "def run(tools, args):\n"
    '    return tools.call("ledger/list_invoices", '
    '{"customer_id": args["customer_id"], "status": "open"})\n'
)
LIST_INVOICES_ARGS = {"customer_id": "c-001", "status": "open"}


def _wrap(code: str) -> dict:
    return code_wrap.wrap(code, catalog.build_catalog(), created_at=CREATED_AT)


def _dep_tools(op: dict) -> list[str]:
    return [d["tool"] for d in op["dependencies"]]


def test_derived_equals_named_invented_tools() -> None:
    """Fails if derivation over- or under-includes the invented tools the code names."""
    assert "get_account" in customer_service_tools.TOOLS
    code = (
        "def run(tools, args):\n"
        '    a = tools.call("ledger/get_customer", {"customer_id": "c-001"})\n'
        '    b = tools.call("ledger/get_customer", {"customer_id": "c-002"})\n'
        "    def inner():\n"
        '        return tools.call("ledger/list_invoices", {"customer_id": "c-001"})\n'
        '    c = tools.call("customer_service/get_account", {"account_id": "x"})\n'
        "    return [a, b, inner(), c]\n"
    )
    entries = catalog.build_catalog()
    op = code_wrap.wrap(code, entries, created_at=CREATED_AT)
    assert _dep_tools(op) == sorted(
        {"ledger/get_customer", "ledger/list_invoices", "customer_service/get_account"}
    )
    for dep in op["dependencies"]:
        assert dep["schema_sha256"] == entries[dep["tool"]].schema_sha256
        assert dep["effect_class"] == entries[dep["tool"]].effect_class
    assert op["trust_tier"] == "generated_unreviewed"
    contract.validate(op, catalog.build_catalog())


def test_derived_equals_named_stub_upstream_tools() -> None:
    """Fails if derivation adds an unnamed entry or drops a named one."""
    entries = {
        key: CatalogEntry(tool=key, schema_sha256="a" * 64, effect_class="read_only")
        for key in ("alpha/synthetic_lookup", "alpha/synthetic_search", "beta/unused_tool")
    }
    code = (
        "def run(tools, args):\n"
        '    tools.call("alpha/synthetic_search", {})\n'
        '    return tools.call("alpha/synthetic_lookup", {})\n'
    )
    op = code_wrap.wrap(code, entries, created_at=CREATED_AT)
    assert _dep_tools(op) == ["alpha/synthetic_lookup", "alpha/synthetic_search"]


@pytest.mark.parametrize(
    "body",
    [
        "tools.call(name, {})",
        'tools.call("ledger/" + x, {})',
        'tools.call(f"ledger/{x}", {})',
        'getattr(tools, attr)("ledger/get_customer", {})',
        "t = tools",
        "helper(tools)",
        'tools.call(name="ledger/get_customer", args={})',
        '_ad_mcp_tool_call("ledger/get_customer", {})',
        '_Tools().call("ledger/get_customer", {})',
        'locals()["tools"]',
    ],
)
def test_not_static_refused(body: str) -> None:
    """Fails if a tool name or tool reach that is not a static literal call passes."""
    code = f"def run(tools, args):\n    {body}\n    return None\n"
    with pytest.raises(code_wrap.WrapRefused) as exc:
        _wrap(code)
    assert exc.value.reason is code_wrap.WrapRefusal.TOOL_NAME_NOT_STATIC


def test_unparseable_and_no_entrypoint_refused() -> None:
    """Fails if unparseable code or code without run(tools, ...) is not refused by type."""
    with pytest.raises(code_wrap.WrapRefused) as exc:
        _wrap("def run(:")
    assert exc.value.reason is code_wrap.WrapRefusal.NOT_PARSEABLE
    for code in ("def main(tools, args):\n    return 1\n", "def run():\n    return 1\n"):
        with pytest.raises(code_wrap.WrapRefused) as exc:
            _wrap(code)
        assert exc.value.reason is code_wrap.WrapRefusal.NO_ENTRYPOINT


def test_unknown_tool_refused() -> None:
    """Fails if a tool missing from the entries is admitted or its refusal carries code text."""
    code = 'def run(tools, args):\n    return tools.call("alpha/synthetic_lookup", {})\n'
    with pytest.raises(code_wrap.WrapRefused) as exc:
        _wrap(code)
    assert exc.value.reason is code_wrap.WrapRefusal.UNKNOWN_TOOL
    assert exc.value.field == "alpha/synthetic_lookup"
    assert str(exc.value) == "wrap_unknown_tool: alpha/synthetic_lookup"


def test_prelude_names_match_monty() -> None:
    """Fails if Monty's prelude names drift from the names the wrapper refuses."""
    assert monty_executor._TOOL_CALL_NAME.startswith(code_wrap._PRELUDE_PREFIX)
    assert "class _Tools" in monty_executor._PRELUDE
    assert "_Tools" in code_wrap._FORBIDDEN_NAMES


def test_out_of_list_call_refused_as_event(tmp_path: Path) -> None:
    """Fails if a call outside the derived dependencies is not one typed refusal event."""
    rec = tmp_path / "events.jsonl"
    op = _wrap(GET_CUSTOMER_CODE)
    gw = Gateway(catalog.build_catalog(), rec, "s", "t", "local")
    cap = gateway.capability_for(op, 5.0)
    with pytest.raises(gateway.Refused) as exc:
        gw.call(cap, "ledger/list_invoices", dict(LIST_INVOICES_ARGS))
    assert exc.value.reason == "tool_not_in_capability"
    events = record.read(rec)
    refusals = [e for e in events if e["kind"] == "refusal"]
    assert [e["error_type"] for e in refusals] == ["tool_not_in_capability"]
    assert not [e for e in events if e["kind"] == "tool_call"]


def test_out_of_list_call_in_monty_run_is_typed_event(tmp_path: Path) -> None:
    """Fails if a Monty run calling outside its derived dependencies is not a refusal event."""
    rec = tmp_path / "events.jsonl"
    op_a = _wrap(GET_CUSTOMER_CODE)
    op = {
        **op_a,
        "code": LIST_INVOICES_CODE,
        "code_sha256": contract.code_sha256(LIST_INVOICES_CODE),
    }
    outcome = cli.run_submitted_operation(
        op, {"customer_id": "c-001"}, record_path=rec, monty_runs_generated_unreviewed=True
    )
    assert outcome.kind != "completed"
    events = record.read(rec)
    assert any(
        e["kind"] == "refusal" and e.get("error_type") == "tool_not_in_capability"
        for e in events
    )
    assert not [
        e for e in events if e["kind"] == "tool_call" and e.get("tool") == "ledger/list_invoices"
    ]


def test_wrapped_run_completes_on_monty(tmp_path: Path) -> None:
    """Fails if a wrapped run does not complete on Monty or calls outside its dependencies."""
    rec = tmp_path / "events.jsonl"
    code = (
        "def run(tools, args):\n"
        '    found = tools.call("ledger/get_customer", {"customer_id": args["customer_id"]})\n'
        '    return {"name": found["customer"]["name"]}\n'
    )
    op = _wrap(code)
    outcome = cli.run_submitted_operation(
        op, {"customer_id": "c-001"}, record_path=rec, monty_runs_generated_unreviewed=True
    )
    assert outcome.kind == "completed"
    assert outcome.value == {"name": "Blue Harbor Traders"}
    called = {e["tool"] for e in record.read(rec) if e["kind"] == "tool_call"}
    assert called
    assert called <= set(_dep_tools(op))


def test_capability_scoped_to_one_run(tmp_path: Path) -> None:
    """Fails if one run's capability admits another run's tools or shares its execution id."""
    rec = tmp_path / "events.jsonl"
    op_a = _wrap(GET_CUSTOMER_CODE)
    op_b = _wrap(LIST_INVOICES_CODE)
    cap_a = gateway.capability_for(op_a, 5.0)
    cap_b = gateway.capability_for(op_b, 5.0)
    assert cap_a.execution_id != cap_b.execution_id
    assert set(cap_a.allowed_tools) == {"ledger/get_customer"}
    gw = Gateway(catalog.build_catalog(), rec, "s", "t", "local")
    with pytest.raises(gateway.Refused) as exc:
        gw.call(cap_a, "ledger/list_invoices", dict(LIST_INVOICES_ARGS))
    assert exc.value.reason == "tool_not_in_capability"
    gw.call(cap_b, "ledger/list_invoices", dict(LIST_INVOICES_ARGS))


def test_no_setting_or_env_read() -> None:
    """Fails if code_wrap imports anything that could read a setting or the environment."""
    source = Path(code_wrap.__file__).read_text(encoding="utf-8")
    allowed = {
        "__future__", "ast", "collections.abc", "enum", "typing", "ad_mcp", "ad_mcp.catalog",
    }
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            assert {alias.name for alias in node.names} <= allowed
        elif isinstance(node, ast.ImportFrom):
            assert node.module in allowed
            if node.module == "ad_mcp":
                assert "settings" not in {alias.name for alias in node.names}
    assert "os.environ" not in source
    assert "getenv" not in source


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        pytest.param(
            'def run(tools, args):\n'
            '    return [args["b"], args.get("a"), args.get("a", 1)]\n',
            ("a", "b"),
            id="subscript-and-get",
        ),
        pytest.param(
            'def run(tools, p):\n    return p["x"]["y"]\n', ("x",), id="second-parameter-named-p"
        ),
        pytest.param(
            'def run(tools, args):\n'
            '    def inner():\n'
            '        return args["n"]\n'
            '    return inner()\n',
            ("n",),
            id="nested-function-read",
        ),
        pytest.param(
            'def run(tools, args):\n    # args["z"]\n    return \'args["z"]\'\n',
            (),
            id="comment-and-string-only",
        ),
        pytest.param(
            'def run(tools, args):\n    return [args["a"], args["b" + "c"]]\n',
            None,
            id="computed-key",
        ),
        pytest.param(
            'def run(tools, args):\n    key = "b"\n    return [args["a"], args[key]]\n',
            None,
            id="variable-key",
        ),
        pytest.param(
            'def run(tools, args):\n    p = args\n    return [args["a"], p["b"]]\n',
            None,
            id="alias",
        ),
        pytest.param(
            'def run(tools, args):\n    return [args["a"], len(args)]\n',
            None,
            id="passed-to-function",
        ),
        pytest.param(
            'def run(tools, args):\n    return [args["a"], [k for k in args]]\n',
            None,
            id="iteration",
        ),
        pytest.param(
            'def run(tools, args):\n    return [args["a"], args.items()]\n', None, id="items"
        ),
        pytest.param(
            'def run(tools, args):\n    g = args.get\n    return [args["a"], g("b")]\n',
            None,
            id="bound-get",
        ),
        pytest.param(
            'def run(tools, args):\n    return [args["a"], "a" in args]\n',
            None,
            id="membership",
        ),
        pytest.param(
            'def run(tools, args):\n    first = args["a"]\n    args = {}\n    return first\n',
            None,
            id="rebound",
        ),
        pytest.param(
            'def run(tools, args):\n    args["a"] = 1\n    return args["a"]\n',
            None,
            id="item-store",
        ),
        pytest.param(
            'def helper(args):\n'
            '    return args["b"]\n'
            'def run(tools, args):\n'
            '    return [args["a"], helper({"b": 1})]\n',
            None,
            id="helper-own-args",
        ),
        pytest.param(
            'def run(tools, args):\n'
            '    pick = lambda args: args["b"]\n'
            '    return [args["a"], pick({"b": 1})]\n',
            None,
            id="lambda-own-args",
        ),
        pytest.param(
            'def run(tools, args):\n'
            '    return args["a"]\n'
            'def run(tools, args):\n'
            '    return args["a"]\n',
            None,
            id="two-runs",
        ),
        pytest.param(
            '@staticmethod\ndef run(tools, args):\n    return args["a"]\n',
            None,
            id="decorated-run",
        ),
        pytest.param('def run(tools, *args):\n    return args["a"]\n', None, id="star-args"),
        pytest.param(
            'def run(tools, args):\n    return [args["a"], _ad_mcp_args["b"]]\n',
            None,
            id="reserved-prefix",
        ),
        pytest.param('def run(tools, args):\n    return args["a"\n', None, id="unparseable"),
        pytest.param('def main(tools, args):\n    return args["a"]\n', None, id="no-run"),
    ],
)
def test_derive_input_names(code: str, expected: tuple[str, ...] | None) -> None:
    """Fails if a read is missed, or an unsupported form yields names instead of None."""
    assert code_wrap.derive_input_names(code) == expected


def test_cli_wrap_code_prints_operation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if wrap-code does not print the wrapped operation with its derived dependencies."""
    path = tmp_path / "bare.py"
    path.write_text(GET_CUSTOMER_CODE, encoding="utf-8")
    cli.main(["wrap-code", str(path)])
    doc = json.loads(capsys.readouterr().out)
    assert _dep_tools(doc) == ["ledger/get_customer"]
    assert doc["trust_tier"] == "generated_unreviewed"


def test_cli_wrap_code_refusal_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if a wrap-code refusal does not exit 2 with its typed reason and empty stdout."""
    path = tmp_path / "bare.py"
    path.write_text("def run(tools, args):\n    return tools.call(name, {})\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        cli.main(["wrap-code", str(path)])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("ad-mcp: wrap-code: wrap_tool_name_not_static")
    assert captured.out == ""
