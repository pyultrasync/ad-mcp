"""Discovered-tool admission through ``Gateway.call``: admitted, refused and re-pinned per call.

Hermetic: the only child process is ``sys.executable`` on the one stdio stub in
``serve_schemas`` mode, every path is under tmp_path, and there is no network.
"""

import copy
import json
import os
import sys
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

import pytest
from test_customer_service_backend_state import CASES

from ad_mcp import catalog, cli, external_config, record, tool_pins, upstream_session
from ad_mcp.customer_service_tools import BackendState
from ad_mcp.external_config import Secret, StdioCommand
from ad_mcp.gateway import SERVER_MODULES, Capability, Gateway, Refused

STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
# The SDK will not serve a top-level {"type": 12}; a nested one lists and still fails
# Draft 2020-12 schema checking.
_BAD = {"type": "object", "properties": {"n": {"type": 12}}}
_SCHEMAS = {
    "external": {"lookup": _SCHEMA, "drifting": _SCHEMA, "writes": _SCHEMA, "scripted": _SCHEMA},
    "second": {"fetch": _SCHEMA, "bad_schema": _BAD, "unannotated": _SCHEMA},
}
_TOOLS = {
    "external": {"lookup": True, "drifting": True, "writes": False, "scripted": True},
    "second": {"fetch": True, "bad_schema": True},
}
_ALL = [
    "external/lookup",
    "external/drifting",
    "external/writes",
    "external/scripted",
    "second/fetch",
    "second/bad_schema",
    "second/unannotated",
    "second/absent",
]
CAP = Capability("x", {t: "" for t in _ALL}, frozenset({"read_only"}), float("inf"))


def _write_config(tmp_path: Path, tools: dict) -> None:
    servers = {}
    for name, flags in tools.items():
        d = tmp_path / name
        args = [
            "-I",
            str(STUB),
            str(d / "pid"),
            "serve_schemas",
            str(d / "schemas.json"),
            str(d / "results.json"),
        ]
        servers[name] = {
            "transport": "stdio",
            "command": sys.executable,
            "args": args,
            "tools": {t: {"read_only": ro} for t, ro in flags.items()},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": "SYN_DISCOVERED_TOKEN"},
        }
    (tmp_path / "external-server.json").write_text(json.dumps({"servers": servers}))


def _gateway(env: dict, specs: dict) -> Gateway:
    return Gateway(
        catalog.build_catalog(),
        env["record"],
        "s",
        "t",
        "local",
        discovered_sessions=env["sessions"],
        discovered_overrides={n: spec.read_only_overrides for n, spec in specs.items()},
        tool_pin_path=env["pins"],
    )


_STUB_STARTS: Counter = Counter()


def _open_counted(stack: ExitStack, name: str, spec):
    # The group's one spawn path: every real stub start is counted here.
    _STUB_STARTS[name] += 1
    return stack.enter_context(
        upstream_session.open_stdio_session(StdioCommand(spec.command, spec.args, spec.env))
    )


@pytest.fixture(scope="module")
def _group(tmp_path_factory):
    base = tmp_path_factory.mktemp("discovered")
    for name, schemas in _SCHEMAS.items():
        (base / name).mkdir()
        (base / name / "schemas.json").write_text(json.dumps(schemas))
        (base / name / "results.json").write_text("{}")
    _write_config(base, _TOOLS)
    (base / "out").mkdir()
    pins = base / "out" / "pins.json"
    with ExitStack() as stack:
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv(external_config.CONFIG_ENV, str(base / "external-server.json"))
            mp.setenv("SYN_DISCOVERED_TOKEN", "synthetic-token")
            mp.setenv("AD_MCP_TOOL_PIN_PATH", str(pins))
            mp.delenv("AD_MCP_WRITES_ENABLED", raising=False)
            mp.delenv("AD_MCP_CAPTURE_FILE", raising=False)
            cli.main(["repin-tools"])
            specs = external_config.load_upstreams()
            sessions = {n: _open_counted(stack, n, s) for n, s in specs.items()}
            listed = sessions["second"].list_tools()
            tool_pins.write_pins(pins, "second", tool_pins.pins_of(listed))
        yield {
            "tmp": base,
            "pins": pins,
            "sessions": sessions,
            "config_bytes": (base / "external-server.json").read_bytes(),
            "pins_bytes": pins.read_bytes(),
        }


@pytest.fixture(autouse=True)
def _fresh_state(_group, monkeypatch):
    base = _group["tmp"]
    for name, schemas in _SCHEMAS.items():
        (base / name / "schemas.json").write_text(json.dumps(schemas))
        (base / name / "results.json").write_text("{}")
    (base / "external-server.json").write_bytes(_group["config_bytes"])
    _group["pins"].write_bytes(_group["pins_bytes"])
    monkeypatch.setenv(external_config.CONFIG_ENV, str(base / "external-server.json"))
    monkeypatch.setenv("SYN_DISCOVERED_TOKEN", "synthetic-token")
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(_group["pins"]))
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)


@pytest.fixture
def env(_group, _fresh_state, tmp_path):
    specs = external_config.load_upstreams()
    state = {"tmp": _group["tmp"], "record": tmp_path / "record.jsonl", "pins": _group["pins"]}
    state |= {"sessions": _group["sessions"], "specs": specs}
    state["gateway"] = _gateway(state, specs)
    return state


def _refused(env: dict, gateway: Gateway, tool: str, reason: str, capability=CAP) -> None:
    with pytest.raises(Refused) as exc:
        gateway.call(capability, tool, {"n": 1})
    assert exc.value.reason == reason
    last = record.read(env["record"])[-1]
    assert last["kind"] == "refusal"
    assert last["error_type"] == reason
    assert last["detail"]["tool"] == tool


def _ok(name: str, n: int) -> dict:
    return {"content": [{"type": "text", "text": name}], "structuredContent": {"n": n}}


def _script(env: dict, result: dict) -> None:
    path = env["tmp"] / "external" / "results.json"
    path.write_text(json.dumps({"scripted": result}))


def test_admitted_tools_are_forwarded_and_recorded(env):
    gateway = env["gateway"]
    assert gateway.call(CAP, "external/lookup", {"n": 1}) == _ok("lookup", 1)
    assert gateway.call(CAP, "second/fetch", {"n": 2}) == _ok("fetch", 2)
    calls = [e for e in record.read(env["record"]) if e["kind"] == "tool_call"]
    assert [(e["tool"], e["outcome"]) for e in calls] == [
        ("external/lookup", "ok"),
        ("second/fetch", "ok"),
    ]


def test_unusable_schema_is_refused_and_fails_only_that_call(env):
    gateway = env["gateway"]
    _refused(env, gateway, "second/bad_schema", "discovered_schema_unusable")
    assert gateway.call(CAP, "second/fetch", {"n": 4}) == _ok("fetch", 4)


def test_pin_mismatch_is_refused_until_repinned(env):
    gateway = env["gateway"]
    changed = {**_SCHEMAS["external"], "drifting": {"type": "object", "properties": {}}}
    (env["tmp"] / "external" / "schemas.json").write_text(json.dumps(changed))
    _refused(env, gateway, "external/drifting", "discovered_pin_mismatch")
    assert gateway.call(CAP, "external/lookup", {"n": 5}) == _ok("lookup", 5)
    cli.main(["repin-tools"])
    assert gateway.call(CAP, "external/drifting", {"n": 6}) == _ok("drifting", 6)


def test_unannotated_tool_is_admitted_only_by_its_own_override(env):
    _refused(env, env["gateway"], "second/unannotated", "discovered_not_read_only")
    tools = {**_TOOLS, "second": {**_TOOLS["second"], "unannotated": True}}
    _write_config(env["tmp"], tools)
    specs = external_config.load_upstreams()
    assert _gateway(env, specs).call(CAP, "second/unannotated", {"n": 7}) == _ok("unannotated", 7)
    assert "unannotated" not in specs["external"].read_only_overrides


def test_unlisted_tool_and_tool_outside_capability_are_refused(env):
    gateway = env["gateway"]
    _refused(env, gateway, "second/absent", "external_tool_not_listed")
    narrow = Capability("y", {"second/fetch": ""}, frozenset({"read_only"}), float("inf"))
    _refused(env, gateway, "external/lookup", "tool_not_in_capability", narrow)


def test_discovered_name_colliding_with_a_synthetic_server_is_rejected(env):
    assert "ledger" in SERVER_MODULES
    with pytest.raises(ValueError):
        Gateway(
            catalog.build_catalog(),
            env["record"],
            "s",
            "t",
            "local",
            discovered_sessions={"ledger": env["sessions"]["second"]},
        )


def test_plain_text_block_is_returned_unchanged(env):
    blocks = [{"type": "text", "text": "not json, plain text"}]
    _script(env, {"content": blocks})
    result = env["gateway"].call(CAP, "external/scripted", {"n": 1})
    assert result == {"content": blocks, "structuredContent": None}


def test_several_blocks_keep_order_and_form(env):
    blocks = [
        {"type": "text", "text": "a"},
        {"type": "image", "data": "AAAA", "mimeType": "image/png"},
        {"type": "text", "text": "b"},
    ]
    _script(env, {"content": blocks})
    result = env["gateway"].call(CAP, "external/scripted", {"n": 1})
    assert result["content"] == blocks


@pytest.mark.parametrize("value", [{"k": 1}, [1, "x"], "s", 3, True, None])
def test_structured_content_of_any_json_type_is_returned_unchanged(env, value):
    _script(env, {"content": [], "structuredContent": value})
    result = env["gateway"].call(CAP, "external/scripted", {"n": 1})
    assert result == {"content": [], "structuredContent": value}
    assert type(result["structuredContent"]) is type(value)


def test_result_over_size_cap_is_refused(env):
    _script(env, {"content": [{"type": "text", "text": "x" * 500}]})
    gateway = Gateway(
        catalog.build_catalog(),
        env["record"],
        "s",
        "t",
        "local",
        discovered_sessions=env["sessions"],
        discovered_overrides={n: s.read_only_overrides for n, s in env["specs"].items()},
        tool_pin_path=env["pins"],
        max_result_bytes=100,
    )
    with pytest.raises(Refused) as exc:
        gateway.call(CAP, "external/scripted", {"n": 1})
    assert exc.value.reason == "result_too_large"
    last = record.read(env["record"])[-1]
    assert last["kind"] == "refusal"
    assert last["error_type"] == "result_too_large"


def test_successful_call_records_no_result_values(env):
    _script(
        env,
        {
            "content": [{"type": "text", "text": "VALUE-SENTINEL-1"}],
            "structuredContent": {"secret_field": "VALUE-SENTINEL-2"},
        },
    )
    env["gateway"].call(CAP, "external/scripted", {"n": 1})
    event = [
        e
        for e in record.read(env["record"])
        if e["kind"] == "tool_call" and e["tool"] == "external/scripted"
    ][-1]
    assert event["outcome"] == "ok"
    assert event["detail"] == {"execution_id": "x"}
    text = json.dumps(event)
    assert "VALUE-SENTINEL-1" not in text
    assert "VALUE-SENTINEL-2" not in text


_SECRETS = ("syn-secret-A-0001", "syn-secret-B-0002", "syn-secret-C-0003")
_CREDENTIALS = (Secret(_SECRETS[0]), Secret(""), None, Secret(_SECRETS[1]), Secret(_SECRETS[2]))


def _custom_gateway(env: dict, **kw) -> Gateway:
    return Gateway(
        catalog.build_catalog(),
        env["record"],
        "s",
        "t",
        "local",
        discovered_sessions=env["sessions"],
        discovered_overrides={n: s.read_only_overrides for n, s in env["specs"].items()},
        tool_pin_path=env["pins"],
        **kw,
    )


def _script_error(env: dict, text: str) -> dict:
    block = {"type": "text", "text": text}
    _script(env, {"content": [block], "isError": True})
    return block


def _scripted_calls(env: dict) -> list[dict]:
    return [
        e
        for e in record.read(env["record"])
        if e["kind"] == "tool_call" and e["tool"] == "external/scripted"
    ]


def _last_is_refusal(env: dict, reason: str) -> None:
    last = record.read(env["record"])[-1]
    assert (last["kind"], last["error_type"]) == ("refusal", reason)


def test_server_flagged_error_text_is_returned_with_one_error_event(env):
    block = _script_error(env, "ERR-SENTINEL-1 quota exhausted")
    result = env["gateway"].call(CAP, "external/scripted", {"n": 41})
    assert result == {"content": [block], "structuredContent": None, "isError": True}
    (event,) = _scripted_calls(env)
    assert (event["outcome"], event["error_type"]) == ("error", "server_flagged_error")


def test_error_event_records_no_error_text_or_args(env):
    _script_error(env, "ERR-SENTINEL-1 quota exhausted")
    env["gateway"].call(CAP, "external/scripted", {"n": 41})
    (event,) = _scripted_calls(env)
    assert event["detail"] == {"execution_id": "x"}
    assert event.get("args") is None
    assert "ERR-SENTINEL-1" not in env["record"].read_text(encoding="utf-8")


@pytest.mark.parametrize("secret", _SECRETS)
def test_error_text_echoing_any_credential_is_refused(env, secret):
    gateway = _custom_gateway(env, discovered_credentials=_CREDENTIALS)
    _script_error(env, f"bad token {secret}")
    with pytest.raises(Refused) as exc:
        gateway.call(CAP, "external/scripted", {"n": 1})
    assert exc.value.reason == "result_contains_credential"
    assert secret not in str(exc.value)
    assert secret not in env["record"].read_text(encoding="utf-8")
    assert [e["outcome"] for e in _scripted_calls(env)] == ["error"]
    _last_is_refusal(env, "result_contains_credential")


def test_error_text_without_credential_and_empty_credential_passes(env):
    gateway = _custom_gateway(env, discovered_credentials=(Secret(""), None))
    block = _script_error(env, "plain failure")
    result = gateway.call(CAP, "external/scripted", {"n": 1})
    assert result == {"content": [block], "structuredContent": None, "isError": True}
    assert [e for e in record.read(env["record"]) if e["kind"] == "refusal"] == []


def test_error_text_over_size_cap_is_refused(env):
    gateway = _custom_gateway(env, max_result_bytes=100)
    _script_error(env, "x" * 500)
    with pytest.raises(Refused) as exc:
        gateway.call(CAP, "external/scripted", {"n": 1})
    assert exc.value.reason == "result_too_large"
    assert [e["outcome"] for e in _scripted_calls(env)] == ["error"]
    _last_is_refusal(env, "result_too_large")


def test_success_result_echoing_credential_is_refused(env):
    gateway = _custom_gateway(env, discovered_credentials=_CREDENTIALS)
    _script(env, {"content": [{"type": "text", "text": f"token {_SECRETS[1]}"}]})
    with pytest.raises(Refused) as exc:
        gateway.call(CAP, "external/scripted", {"n": 1})
    assert exc.value.reason == "result_contains_credential"
    assert _SECRETS[1] not in env["record"].read_text(encoding="utf-8")
    _last_is_refusal(env, "result_contains_credential")


def _writes(env: dict) -> list[dict]:
    return [e for e in record.read(env["record"]) if e["kind"] == "upstream_write_forwarded"]


def _tool_calls(env: dict, tool: str) -> list[dict]:
    return [e for e in record.read(env["record"]) if e["kind"] == "tool_call" and e["tool"] == tool]


def _script_tool(env: dict, name: str, result: dict) -> None:
    path = env["tmp"] / "external" / "results.json"
    path.write_text(json.dumps({name: result}))


@pytest.mark.parametrize("value", [None, "", "   ", "0", "true", "yes"])
def test_not_read_only_refused_and_unrecorded_while_writes_off(env, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    else:
        monkeypatch.setenv("AD_MCP_WRITES_ENABLED", value)
    _refused(env, env["gateway"], "external/writes", "discovered_not_read_only")
    assert _writes(env) == []
    assert _tool_calls(env, "external/writes") == []


def test_not_read_only_forwarded_without_grant_while_writes_on(env, monkeypatch):
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    result = env["gateway"].call(CAP, "external/writes", {"n": 987654321})
    assert result == _ok("writes", 987654321)
    (event,) = _writes(env)
    assert event["tool"] == "external/writes"
    assert event["detail"] == {"upstream": "external", "tool_name": "writes"}
    assert "987654321" not in json.dumps(event)
    record.validate_event(event)
    (call,) = _tool_calls(env, "external/writes")
    assert call["outcome"] == "ok"
    assert "consent_grant_id" not in call["detail"]
    assert [e for e in record.read(env["record"]) if e["kind"] == "refusal"] == []


def test_each_forwarded_write_records_one_event(env, monkeypatch):
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    env["gateway"].call(CAP, "external/writes", {"n": 1})
    env["gateway"].call(CAP, "external/writes", {"n": 2})
    assert len(_writes(env)) == 2
    assert len(_tool_calls(env, "external/writes")) == 2


def test_server_flagged_error_write_records_one_event(env, monkeypatch):
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    _script_tool(env, "writes", {"content": [{"type": "text", "text": "no"}], "isError": True})
    result = env["gateway"].call(CAP, "external/writes", {"n": 1})
    assert result["isError"] is True
    assert len(_writes(env)) == 1
    (call,) = _tool_calls(env, "external/writes")
    assert (call["outcome"], call["error_type"]) == ("error", "server_flagged_error")


def test_refused_write_records_no_event(env, monkeypatch):
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    narrow = Capability("y", {"second/fetch": ""}, frozenset({"read_only"}), float("inf"))
    _refused(env, env["gateway"], "external/writes", "tool_not_in_capability", narrow)
    assert _writes(env) == []
    schemas = env["tmp"] / "external" / "schemas.json"
    changed = {**_SCHEMAS["external"], "writes": {"type": "object", "properties": {}}}
    schemas.write_text(json.dumps(changed))
    _refused(env, env["gateway"], "external/writes", "discovered_pin_mismatch")
    assert _writes(env) == []
    schemas.write_text(json.dumps(_SCHEMAS["external"]))
    capped = _custom_gateway(env, max_calls_per_execution=0)
    _refused(env, capped, "external/writes", "tool_call_count_exceeded")
    assert _writes(env) == []


@pytest.mark.parametrize("value", [None, "1"])
def test_read_only_discovered_tool_unchanged_and_unrecorded(env, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    else:
        monkeypatch.setenv("AD_MCP_WRITES_ENABLED", value)
    assert env["gateway"].call(CAP, "external/lookup", {"n": 3}) == _ok("lookup", 3)
    assert _writes(env) == []


def test_synthetic_write_tool_still_needs_its_grant_with_writes_on(env, monkeypatch):
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    key = "customer_service/update_ticket_status"
    built = catalog.build_catalog()
    cap = Capability(
        "w", {key: built[key].schema_sha256}, frozenset({built[key].effect_class}), float("inf")
    )
    gateway = _custom_gateway(env, tool_backend=BackendState().call)
    args = copy.deepcopy(CASES["update_ticket_status"][0])
    with pytest.raises(Refused) as exc:
        gateway.call(cap, key, args)
    assert exc.value.reason == "consent_grant_missing"
    gateway.issue_consent_grant(key, args, 60.0)
    assert isinstance(gateway.call(cap, key, args), dict)
    assert _writes(env) == []


def _assert_pristine(env: dict, group: dict) -> None:
    assert dict(_STUB_STARTS) == {"external": 1, "second": 1}
    assert env["sessions"] is group["sessions"]
    for name, schemas in _SCHEMAS.items():
        assert json.loads((env["tmp"] / name / "schemas.json").read_text()) == schemas
        assert json.loads((env["tmp"] / name / "results.json").read_text()) == {}
    assert (env["tmp"] / "external-server.json").read_bytes() == group["config_bytes"]
    assert env["pins"].read_bytes() == group["pins_bytes"]
    assert "AD_MCP_WRITES_ENABLED" not in os.environ
    assert not env["record"].exists()
    assert env["gateway"].call(CAP, "external/drifting", {"n": 8}) == _ok("drifting", 8)
    assert env["gateway"].call(CAP, "external/scripted", {"n": 9}) == _ok("scripted", 9)
    _refused(env, env["gateway"], "second/unannotated", "discovered_not_read_only")


def _dirty(env: dict, monkeypatch) -> None:
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    changed = {**_SCHEMAS["external"], "drifting": {"type": "object", "properties": {}}}
    (env["tmp"] / "external" / "schemas.json").write_text(json.dumps(changed))
    _script(env, {"content": [{"type": "text", "text": "dirty"}]})
    _write_config(env["tmp"], {**_TOOLS, "second": {**_TOOLS["second"], "unannotated": True}})
    tool_pins.write_pins(env["pins"], "external", {})


def test_group_stub_upstreams_start_once(env, _group):
    assert dict(_STUB_STARTS) == {"external": 1, "second": 1}
    assert env["sessions"] is _group["sessions"]
    assert env["gateway"].call(CAP, "second/fetch", {"n": 3}) == _ok("fetch", 3)


def test_state_isolation_a(env, _group, monkeypatch):
    _assert_pristine(env, _group)
    _dirty(env, monkeypatch)


def test_state_isolation_b(env, _group, monkeypatch):
    _assert_pristine(env, _group)
    _dirty(env, monkeypatch)
