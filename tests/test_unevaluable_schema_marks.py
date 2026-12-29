"""Unevaluable-schema marks on the dry run and the start-up count line.

Hermetic: stdio spawns only ``sys.executable -I`` on the one stdio stub, and every path is
under tmp_path.
"""

import json
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

from ad_mcp import (
    catalog,
    cli,
    discovered_admission,
    external_config,
    list_upstream_tools,
    mcp_server,
    upstream_startup,
)
from ad_mcp.discovered_admission import ArgsOutcome, UnevaluableReason, check_args
from ad_mcp.gateway import Capability, Gateway, Refused

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
PREFIX = "ad-mcp: serve-stdio: unevaluable_input_schema: "
EVALUABLE = {"type": "object", "properties": {"n": {"type": "integer"}}}


def _obj(n: dict) -> dict:
    return {"type": "object", "properties": {"n": n}}


FAULTS = {
    "remote": (_obj({"$ref": "https://schemas.example.invalid/n.json"}), "non_local_ref"),
    "dangling": (_obj({"$ref": "#/$defs/missing"}), "unresolved_local_ref"),
    "nested": (
        _obj({"$id": "https://schemas.example.invalid/nested.json", "type": "integer"}),
        "nested_id",
    ),
}
RESOLVABLE = {
    "type": "object",
    "$defs": {"x": {"type": "integer"}},
    "properties": {"n": {"$ref": "#/$defs/x"}},
}
ROOT_REF = {"type": "object", "properties": {"child": {"$ref": "#"}}}
UNUSABLE = {"type": "object", "properties": {"n": {"type": 12}}}
ALPHA = {"plain": EVALUABLE, **{t: s for t, (s, _) in FAULTS.items()}}
UPSTREAMS = {"alpha": ALPHA, "beta": {"solo": EVALUABLE}, "broken": None}


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    monkeypatch.delenv("AD_MCP_TOOL_PIN_PATH", raising=False)
    monkeypatch.delenv("AD_MCP_RECORD_PATH", raising=False)


def _marks(*schemas) -> tuple:
    return discovered_admission.unevaluable_tools(
        [SimpleNamespace(name=f"t{i}", input_schema=s) for i, s in enumerate(schemas)]
    )


def _configure(tmp_path: Path, monkeypatch, names: list[str]) -> Path:
    """Write the stub files and config for the named upstreams; return the pin path (set)."""
    servers = {}
    for name in names:
        d = tmp_path / "stubs" / name
        d.mkdir(parents=True)
        tools = UPSTREAMS[name]
        if tools is None:
            tail, tools = ["exit_before_init"], {"lookup": EVALUABLE}
        else:
            listed = {
                t: {"inputSchema": s, "annotations": {"readOnlyHint": True}}
                for t, s in tools.items()
            }
            (d / "tools.json").write_text(json.dumps(listed))
            (d / "results.json").write_text("{}")
            tail = ["serve_tools", str(d / "tools.json"), str(d / "results.json")]
            tail.append(str(d / "calls.log"))
        servers[name] = {
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-I", str(STUB), str(d / "pid"), *tail],
            "tools": {t: {"read_only": True} for t in tools},
        }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}))
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    (tmp_path / "out").mkdir()
    pins = tmp_path / "out" / "pins.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(pins))
    return pins


def _dry_run_lines(capsys) -> dict[str, str]:
    capsys.readouterr()
    cli.main(["list-upstream-tools"])
    out = capsys.readouterr().out
    assert "#/$defs/missing" not in out and "schemas.example.invalid" not in out
    return {ln.split()[1]: ln for ln in out.splitlines()}


def test_evaluable_schemas_never_marked():
    """Fails if an evaluable schema, a resolvable local ref or a nested root ref is marked."""
    assert _marks(EVALUABLE, RESOLVABLE, ROOT_REF) == ()


@pytest.mark.parametrize("name", sorted(FAULTS))
def test_each_reason_kind_marked_exactly(name):
    """Fails if a faulted schema is not marked with exactly its reason, or a kind is untested."""
    schema, expected = FAULTS[name]
    tool = SimpleNamespace(name=name, input_schema=schema)
    assert discovered_admission.unevaluable_tools([tool]) == ((name, UnevaluableReason(expected)),)
    assert {UnevaluableReason(e) for _, e in FAULTS.values()} == set(UnevaluableReason)


def test_schema_unusable_not_marked():
    """Fails if a schema that fails schema checking, or a non-dict schema, is marked."""
    assert _marks(UNUSABLE, ["not", "a", "dict"]) == ()


def test_marks_agree_with_check_args():
    """Fails if a mark disagrees with check_args refusing the schema as unevaluable."""
    fixtures = [EVALUABLE, RESOLVABLE, ROOT_REF, UNUSABLE, *(s for s, _ in FAULTS.values())]
    for schema in fixtures:
        try:
            jsonschema.Draft202012Validator.check_schema(schema)
        except jsonschema.exceptions.SchemaError:
            continue
        marked = _marks(schema) != ()
        assert marked == (check_args(schema, {}).outcome is ArgsOutcome.UNEVALUABLE)


def test_helper_and_check_args_share_ref_fault(monkeypatch):
    """Fails if the marks and check_args do not both decide through ref_fault."""
    monkeypatch.setattr(discovered_admission, "ref_fault", lambda s: UnevaluableReason.NESTED_ID)
    assert _marks(EVALUABLE) == (("t0", UnevaluableReason.NESTED_ID),)
    assert check_args(EVALUABLE, {"n": 1}).outcome is ArgsOutcome.UNEVALUABLE


def test_dry_run_marks_pinned_and_unpinned_then_gateway_refuses(tmp_path, monkeypatch, capsys):
    """Fails if a mark depends on pin state, leaks schema text, or a marked call is not refused."""
    pins = _configure(tmp_path, monkeypatch, ["alpha"])
    for admission in ("discovered_pin_mismatch", "admitted"):
        lines = _dry_run_lines(capsys)
        for tool, (_, kind) in FAULTS.items():
            assert lines[tool].endswith(f" unevaluable_schema={kind}")
            assert f" admission={admission} " in lines[tool]
        assert "unevaluable_schema=" not in lines["plain"]
        with ExitStack() as stack:
            upstream_startup.open_all(external_config.load_upstreams(), stack)
    spec = external_config.load_upstreams()["alpha"]
    cap = Capability("x", {f"alpha/{t}": "" for t in ALPHA}, frozenset({"read_only"}), float("inf"))
    with list_upstream_tools.open_spec(spec) as session:
        gateway = Gateway(
            catalog.build_catalog(),
            tmp_path / "r.jsonl",
            "s",
            "t",
            "local",
            discovered_sessions={"alpha": session},
            discovered_overrides={"alpha": spec.read_only_overrides},
            tool_pin_path=pins,
        )
        for tool in FAULTS:
            with pytest.raises(Refused) as exc:
                gateway.call(cap, f"alpha/{tool}", {"n": 5})
            assert exc.value.reason == "upstream_schema_unevaluable"
        gateway.call(cap, "alpha/plain", {"n": 5})
    assert (tmp_path / "stubs" / "alpha" / "calls.log").read_text() == "plain\n"


def test_dry_run_unconfigured_prints_no_marks(monkeypatch, capsys):
    """Fails if an unconfigured dry run prints a line or a mark, or does not exit 2."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(["list-upstream-tools"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "unevaluable_schema=" not in captured.err


def test_startup_count_line_per_connected_upstream(tmp_path, monkeypatch, capsys):
    """Fails if a connected upstream lacks its count line, a failed one has one, or a line leaks."""
    _configure(tmp_path, monkeypatch, ["alpha", "beta", "broken"])
    capsys.readouterr()
    with ExitStack() as stack:
        upstream_startup.open_all(external_config.load_upstreams(), stack)
    lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith(PREFIX)]
    assert lines == [PREFIX + f"alpha: {len(FAULTS)}", PREFIX + "beta: 0"]
    for line in lines:
        for leak in [*ALPHA, "solo", "#/$defs/missing", "schemas.example.invalid", "$id"]:
            assert leak not in line


def test_startup_no_config_prints_nothing(capsys):
    """Fails if start-up with no upstream configured writes anything to stderr."""
    capsys.readouterr()
    with ExitStack() as stack:
        assert upstream_startup.open_all({}, stack) == ()
    assert capsys.readouterr().err == ""


def test_served_tools_and_admission_unchanged_by_count(tmp_path, monkeypatch):
    """Fails if the marks change what is listed, admitted or served."""
    pins = _configure(tmp_path, monkeypatch, ["alpha", "beta"])
    specs = external_config.load_upstreams()

    def served() -> tuple:
        with ExitStack() as stack:
            connected = upstream_startup.open_all(specs, stack)
            listed = {u.name: sorted(t.name for t in u.tools) for u in connected}
            return sorted(mcp_server.admitted_upstream_tools(connected, specs, pins, False)), listed

    first = served()
    monkeypatch.setattr(discovered_admission, "unevaluable_tools", lambda tools: ())
    assert served() == first
    expected = ["alpha__dangling", "alpha__nested", "alpha__plain", "alpha__remote", "beta__solo"]
    assert first[0] == expected
