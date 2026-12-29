"""A declared upstream changes no refusal at any non-attended code entry.

Hermetic: no network, no socket, no sleep; configs and records live under tmp_path. The tests
configure an upstream with ``code_runs_allowed`` true and pin today's refusal at the MCP
server, the A2A face, ``run-submitted-code``, the runner (called without a ``code_run_scope``)
and both poc harness paths, with the synthetic opt-in on and off. No stub upstream gets a
call.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import test_mcp_server_upstream_tools as served
import test_upstream_joined_model_code_refusal as standing

from ad_mcp import a2a_face, cli, contract, external_config, mcp_server, record

poc = standing.poc
FLAG = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
EXAMPLE = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)

both_settings = pytest.mark.parametrize("on", [True, False], ids=["opt_in_on", "opt_in_off"])


def _flag(monkeypatch, on):
    monkeypatch.setenv(FLAG, "1" if on else "")
    return on


def _declared_servers():
    return {
        "servers": {
            "alpha": {
                "transport": "streamable_http",
                "url": "https://alpha.invalid/mcp",
                "code_runs_allowed": True,
            }
        }
    }


def _declared_specs(tmp_path):
    path = standing._write_config(tmp_path, _declared_servers())
    return external_config.load_upstreams(
        {external_config.CONFIG_ENV: str(path)}, standing._repo(tmp_path)
    )


def _declare_stub(tmp_path, monkeypatch):
    for name in (
        "AD_MCP_TOOL_PIN_PATH",
        "AD_MCP_RECORD_PATH",
        "AD_MCP_WRITES_ENABLED",
        external_config.CONFIG_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    logs = served._configure(tmp_path, monkeypatch, {"alpha": {"fetch": served._tool()}})
    path = tmp_path / "external-server.json"
    config = json.loads(path.read_text())
    config["servers"]["alpha"]["code_runs_allowed"] = True
    path.write_text(json.dumps(config))
    assert external_config.load_upstreams()["alpha"].code_runs_allowed is True
    return tmp_path / "stubs" / "alpha" / "pid", logs["alpha"]


def _submission(declared):
    operation = json.loads(EXAMPLE.read_text())
    code = 'def run(tools, args):\n    return tools.call("alpha/fetch", {"n": 1})\n'
    operation["trust_tier"] = "primitive"
    operation["visibility"] = "session:s1"
    operation["provenance"]["session_id"] = "s1"
    operation["code"] = code
    operation["code_sha256"] = contract.code_sha256(code)
    if declared:
        operation["dependencies"] = [
            {"tool": "alpha/fetch", "schema_sha256": "0" * 64, "effect_class": "read_only"}
        ]
    return operation


def _tool_calls(record_path):
    if not record_path.exists():
        return []
    return [e for e in record.read(record_path) if e["kind"] == "tool_call"]


def test_declared_config_loads_allowed(tmp_path):
    """Fails if the declaration these pins rely on is not loaded as allowed."""
    specs = _declared_specs(tmp_path)
    assert specs["alpha"].code_runs_allowed is True


@both_settings
def test_mcp_server_lists_and_runs_no_code(tmp_path, monkeypatch, on):
    """Fails if serve-stdio lists or runs a code-running tool for a declared upstream other
    than the reviewed kept-program tool, which takes no code."""
    _flag(monkeypatch, on)
    _, calls_log = _declare_stub(tmp_path, monkeypatch)
    names = (
        "run-submitted-code",
        "run_submitted_code",
        "run-operation",
        "wrap-code",
        "execute_b",
        "run-attended-code",
        "run_attended_code",
    )

    async def scenario(client):
        listed = [t.name for t in (await client.list_tools()).tools]
        results = [await client.call_tool(n, {"code": standing._NOOP_CODE}) for n in names]
        return listed, results

    ((listed, results),) = served._through_cli(tmp_path, monkeypatch, scenario)
    assert listed == ["alpha__fetch", mcp_server.KEPT_RUN_TOOL, *mcp_server.KEPT_TOOLS]
    for result in results:
        assert result.is_error is True
        assert result.content[0].text == "tool_not_in_capability"
    events = served._events(tmp_path)
    assert [(e["kind"], e["error_type"]) for e in events] == [
        ("refusal", "tool_not_in_capability")
    ] * 7
    assert calls_log.exists() is False


@both_settings
@pytest.mark.parametrize("declared", [True, False])
def test_a2a_face_refuses(tmp_path, monkeypatch, on, declared):
    """Fails if the A2A face stops refusing code that reaches a declared upstream."""
    _flag(monkeypatch, on)
    pid_path, calls_log = _declare_stub(tmp_path, monkeypatch)
    monkeypatch.setenv("AD_MCP_A2A_FACE", "1")
    captured = {}
    monkeypatch.setattr(a2a_face, "serve", lambda *args, **kwargs: captured.update(kwargs))
    rp = tmp_path / "a2a.jsonl"
    cli.main(["serve-a2a", "--record", str(rp)])
    data = {"operation": _submission(declared), "arguments": {"customer_id": "c-001"}}
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendMessage",
        "params": {"message": {"parts": [{"data": data}]}},
    }
    reply = a2a_face.handle_request(
        "POST",
        a2a_face.RPC_PATH,
        {
            "host": "127.0.0.1:1",
            "authorization": "Bearer t",
            "A2A-Version": a2a_face.SUPPORTED_VERSION,
        },
        json.dumps(body).encode(),
        token="t",
        port=1,
        tasks=captured["tasks"],
    )
    assert reply.status == 200
    task = reply.payload["result"]["task"]
    expected = {
        (True, False): ("TASK_STATE_REJECTED", "model_written_code"),
        (True, True): ("TASK_STATE_REJECTED", "contract_invalid: DEPENDENCY_UNKNOWN"),
        (False, False): ("TASK_STATE_REJECTED", "model_written_code"),
        (False, True): ("TASK_STATE_FAILED", "tool_not_in_capability"),
    }
    assert (task["status"]["state"], task["metadata"]["reason"]) == expected[(declared, on)]
    assert _tool_calls(rp) == []
    assert not pid_path.exists()
    assert not calls_log.exists()


@both_settings
@pytest.mark.parametrize("declared", [True, False])
def test_submitted_code_command_refuses(tmp_path, monkeypatch, capsys, on, declared):
    """Fails if run-submitted-code stops refusing code that reaches a declared upstream."""
    _flag(monkeypatch, on)
    pid_path, calls_log = _declare_stub(tmp_path, monkeypatch)
    sub = tmp_path / "sub.json"
    sub.write_text(json.dumps(_submission(declared)))
    rp = tmp_path / "record.jsonl"
    capsys.readouterr()
    argv = ["run-submitted-code", str(sub), "--record", str(rp)]
    with pytest.raises(SystemExit) as exc:
        cli.main([*argv, "--arg", 'customer_id="c-001"'])
    invalid = (2, "ad-mcp: run-submitted-code: contract_invalid: DEPENDENCY_UNKNOWN")
    expected = {
        (True, True): invalid,
        (True, False): invalid,
        (False, False): (1, "ad-mcp: run-submitted-code failed: model_written_code"),
        (False, True): (1, "ad-mcp: run-submitted-code failed: tool_not_in_capability at line 2"),
    }
    last_line = capsys.readouterr().err.splitlines()[-1]
    assert (exc.value.code, last_line) == expected[(declared, on)]
    assert _tool_calls(rp) == []
    assert not pid_path.exists()
    assert not calls_log.exists()


@both_settings
@pytest.mark.parametrize("path", ["execute_b", "execute_b_args"])
def test_harness_paths_refused(tmp_path, monkeypatch, poc, on, path):
    """Fails if a declaration lets a direct harness path start model-written code."""
    _flag(monkeypatch, on)
    standing._monty_raises(monkeypatch)
    specs = _declared_specs(tmp_path)
    assert specs["alpha"].code_runs_allowed is True
    rp = tmp_path / "record.jsonl"
    stub = standing.CountingUpstream()
    gw = standing._gateway(rp, discovered_sessions={"alpha": stub})
    cap = standing._capability()
    if path == "execute_b":
        result = poc.harness.execute_b(standing._NOOP_CODE, gw, None, cap)
    else:
        result = poc.execute_b_args(standing._NOOP_CODE, gw, {}, cap)
    assert result.error_type == result.tool_refusal_reason == standing.REFUSAL
    events = record.read(rp)
    assert [e["error_type"] for e in events if e["kind"] == "refusal"] == [standing.REFUSAL]
    assert _tool_calls(rp) == []
    assert stub.requests == []


@both_settings
def test_runner_refused(tmp_path, monkeypatch, on):
    """Fails if the runner, given no code-run scope, starts model-written code."""
    _flag(monkeypatch, on)
    standing._monty_raises(monkeypatch)
    rp = tmp_path / "record.jsonl"
    stub = standing.CountingUpstream()
    gw = standing._gateway(rp, discovered_sessions={"alpha": stub})
    result = standing._run(rp, gw, use_monty_executor=True, monty_runs_generated_unreviewed=on)
    if on:
        standing._assert_refused(result, rp, stub.requests)
    else:
        assert result.ok is False
        assert result.error_type == "model_written_code"
        assert _tool_calls(rp) == []
        assert stub.requests == []
