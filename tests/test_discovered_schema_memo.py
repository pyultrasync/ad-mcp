"""The Gateway's reuse of the input-schema verdict for a discovered upstream tool.

Hermetic: the only child process is ``sys.executable -I`` on
``tests/fixtures/stdio_upstream_stub.py`` in ``serve_schemas`` mode, every path is under
tmp_path, and there is no network.
"""

import json
from contextlib import ExitStack

import pytest
from test_gateway_discovered_tools import _ok, _write_config

from ad_mcp import catalog, cli, discovered_admission, external_config, record, upstream_session
from ad_mcp.external_config import StdioCommand
from ad_mcp.gateway import Capability, Gateway, Refused

_LOOKUP = {"type": "object", "properties": {"n": {"type": "integer"}}}
_CHANGED = {"type": "object", "properties": {"n": {"type": "integer"}, "m": {"type": "string"}}}
_SCHEMAS = {
    "lookup": _LOOKUP,
    "bad_schema": {"type": "object", "properties": {"n": {"type": 12}}},
    "remote": {"type": "object", "properties": {"n": {"$ref": "https://example.invalid/n.json"}}},
}
_NAMES = ["external/lookup", "external/bad_schema", "external/remote"]
CAP = Capability("x", {t: "" for t in _NAMES}, frozenset({"read_only"}), float("inf"))


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "external").mkdir()
    (tmp_path / "external" / "schemas.json").write_text(json.dumps(_SCHEMAS))
    (tmp_path / "external" / "results.json").write_text("{}")
    _write_config(tmp_path, {"external": {"lookup": True, "bad_schema": True, "remote": True}})
    (tmp_path / "out").mkdir()
    pins = tmp_path / "out" / "pins.json"
    monkeypatch.setenv(external_config.CONFIG_ENV, str(tmp_path / "external-server.json"))
    monkeypatch.setenv("SYN_DISCOVERED_TOKEN", "synthetic-token")
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(pins))
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    cli.main(["repin-tools"])
    specs = external_config.load_upstreams()
    with ExitStack() as stack:
        sessions = {
            n: stack.enter_context(
                upstream_session.open_stdio_session(StdioCommand(s.command, s.args, s.env))
            )
            for n, s in specs.items()
        }
        gateway = Gateway(
            catalog.build_catalog(),
            tmp_path / "record.jsonl",
            "s",
            "t",
            "local",
            discovered_sessions=sessions,
            discovered_overrides={n: spec.read_only_overrides for n, spec in specs.items()},
            tool_pin_path=pins,
        )
        yield {
            "tmp": tmp_path,
            "record": tmp_path / "record.jsonl",
            "pins": pins,
            "gateway": gateway,
        }


@pytest.fixture
def counts(env, monkeypatch):
    tally = {"schema_refusal": 0, "_schema_checks": 0, "decide_all": 0, "list_tools": 0}

    def _wrap(owner, name):
        original = getattr(owner, name)

        def wrapper(*args, **kwargs):
            tally[name] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, wrapper)

    for name in ("schema_refusal", "_schema_checks", "decide_all"):
        _wrap(discovered_admission, name)
    _wrap(upstream_session.StdioUpstreamSession, "list_tools")
    return tally


def _refused(env: dict, tool: str, reason: str) -> None:
    with pytest.raises(Refused) as exc:
        env["gateway"].call(CAP, tool, {"n": 1})
    assert exc.value.reason == reason
    last = record.read(env["record"])[-1]
    assert last["kind"] == "refusal"
    assert last["error_type"] == reason


def _change_lookup(env: dict) -> None:
    schemas = dict(_SCHEMAS, lookup=_CHANGED)
    (env["tmp"] / "external" / "schemas.json").write_text(json.dumps(schemas))


class _CountingDict(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.accesses = 0

    def __contains__(self, key):
        self.accesses += 1
        return super().__contains__(key)

    def __getitem__(self, key):
        self.accesses += 1
        return super().__getitem__(key)


def test_schema_checked_once_across_calls(env, counts):
    gateway = env["gateway"]
    for i in range(3):
        assert gateway.call(CAP, "external/lookup", {"n": i}) == _ok("lookup", i)
    assert counts["schema_refusal"] == 1
    assert counts["_schema_checks"] == 1
    assert counts["decide_all"] == 3
    assert counts["list_tools"] == 3
    with pytest.raises(Refused) as exc:
        gateway.call(CAP, "external/lookup", {"n": "x"})
    assert exc.value.reason == "upstream_invalid_args"


def test_changed_schema_hits_pin_mismatch_before_memo(env, counts):
    gateway = env["gateway"]
    assert gateway.call(CAP, "external/lookup", {"n": 1}) == _ok("lookup", 1)
    memo = _CountingDict(gateway._schema_refusals)
    gateway._schema_refusals = memo
    before = counts["schema_refusal"]
    _change_lookup(env)
    _refused(env, "external/lookup", "discovered_pin_mismatch")
    assert counts["schema_refusal"] == before
    assert memo.accesses == 0


def test_repin_checks_new_schema_once(env, counts):
    gateway = env["gateway"]
    assert gateway.call(CAP, "external/lookup", {"n": 1}) == _ok("lookup", 1)
    _change_lookup(env)
    _refused(env, "external/lookup", "discovered_pin_mismatch")
    before = counts["schema_refusal"]
    cli.main(["repin-tools"])
    for i in range(3):
        assert gateway.call(CAP, "external/lookup", {"n": i}) == _ok("lookup", i)
    assert counts["schema_refusal"] == before + 1


def test_unusable_verdict_reused_with_same_reason(env, counts):
    for _ in range(3):
        _refused(env, "external/bad_schema", "discovered_schema_unusable")
    assert counts["schema_refusal"] == 1


def test_unevaluable_verdict_reused_with_same_reason(env, counts):
    for _ in range(3):
        _refused(env, "external/remote", "upstream_schema_unevaluable")
    assert counts["schema_refusal"] == 1


def _listing(env: dict) -> list:
    return sorted(p for p in env["tmp"].rglob("*") if p.name != "record.jsonl")


def test_no_setting_and_no_file_written(env):
    before = _listing(env)
    gateway = env["gateway"]
    for i in range(2):
        assert gateway.call(CAP, "external/lookup", {"n": i}) == _ok("lookup", i)
    _refused(env, "external/bad_schema", "discovered_schema_unusable")
    _refused(env, "external/remote", "upstream_schema_unevaluable")
    assert _listing(env) == before
