"""``ad-mcp serve-http``: the admitted upstream tools over local Streamable HTTP, behind a minted
credential, on the same paths as serve-stdio and with no tool that runs new model-written code.

Hermetic: an ephemeral 127.0.0.1 port, the stdio stub as the only upstream, every path under
tmp_path. Waits are on events and bounded joins only.
"""

import asyncio
import contextlib
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx2
import pytest
import test_kept_program_served_run as kept_run
import test_mcp_server_kept_program_tools as kept
import test_mcp_server_upstream_tools as served
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from test_kept_programs import _fetch_code
from test_rerun_kept_program import _redescribe

from ad_mcp import (
    cli,
    external_config,
    http_face,
    kept_programs,
    mcp_server,
    record,
    upstream_startup,
)

REPO = Path(__file__).resolve().parents[1]
WAIT_S = 30
ARG_MARKER = "synthetic-argument-marker"
RESULT_MARKER = "synthetic-result-marker"


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    for name in (
        "AD_MCP_TOOL_PIN_PATH",
        "AD_MCP_RECORD_PATH",
        "AD_MCP_WRITES_ENABLED",
        external_config.CONFIG_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


class _Out(io.StringIO):
    """The start-up line's stream; its flush says the line is complete."""

    def __init__(self):
        super().__init__()
        self.ready = threading.Event()

    def flush(self):
        super().flush()
        self.ready.set()


@contextlib.contextmanager
def _face(monkeypatch, record_path):
    """Run the face in a thread and yield its parsed start-up line."""
    out, servers, errors = _Out(), [], []

    class _Captured(uvicorn.Server):
        def __init__(self, config):
            super().__init__(config)
            servers.append(self)

    monkeypatch.setattr(http_face, "_HTTP_SERVER", _Captured)

    def run():
        try:
            http_face.serve("127.0.0.1", 0, record_path, out=out)
        except BaseException as error:  # noqa: BLE001
            errors.append(error)
        finally:
            out.ready.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert out.ready.wait(WAIT_S), "the face printed no start-up line"
        assert errors == []
        (line,) = out.getvalue().splitlines()
        yield json.loads(line)
    finally:
        for server in servers:
            server.should_exit = True
        thread.join(WAIT_S)
    assert not thread.is_alive()
    assert errors == []


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _connect(line, scenario, mode="auto"):
    async def go():
        async with httpx2.AsyncClient(headers=_bearer(line["token"]), timeout=WAIT_S) as http:
            transport = streamable_http_client(line["url"], http_client=http)
            async with Client(transport, mode=mode) as client:
                return await scenario(client)

    async def bounded():
        return await asyncio.wait_for(go(), WAIT_S)

    return asyncio.run(bounded())


def _comparable(events):
    dropped = {"event_id", "ts", "latency_ms", "provenance_ref", "session_id", "task_id"}
    kept_events = []
    for event in events:
        event = {k: v for k, v in event.items() if k not in dropped}
        if isinstance(event.get("detail"), dict):
            event["detail"] = {k: v for k, v in event["detail"].items() if k != "execution_id"}
        kept_events.append(event)
    return kept_events


def _dump(result):
    return result.model_dump(by_alias=True, exclude_none=True, mode="json")


async def _names(client):
    return [t.name for t in (await client.list_tools()).tools]


def _assert_refused(result, reason):
    assert result.is_error is True
    assert result.content[0].text == reason


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_lists_and_calls_an_upstream_tool(tmp_path, monkeypatch, mode):
    """Fails if a client in either mode cannot list and call, or anything else is listed."""
    logs = served._configure(tmp_path, monkeypatch, {"alpha": {"fetch": served._tool()}})

    async def scenario(client):
        return await _names(client), await client.call_tool("alpha__fetch", {"n": 424242})

    with _face(monkeypatch, tmp_path / "face.jsonl") as line:
        names, result = _connect(line, scenario, mode)
    assert names == ["alpha__fetch", *mcp_server.KEPT_TOOLS]
    assert not result.is_error
    assert result.structured_content == {"n": 424242}
    assert logs["alpha"].read_text() == "fetch\n"


def test_results_refusals_and_record_equal_stdio(tmp_path, monkeypatch):
    """Fails if the face answers, refuses or records a call differently from serve-stdio."""
    fetched = {
        "content": [{"type": "text", "text": RESULT_MARKER}],
        "structuredContent": {"n": 424242},
    }
    logs = served._configure(
        tmp_path,
        monkeypatch,
        {"alpha": {"fetch": served._tool(), "writer": served._tool()}},
        read_only={"alpha": {"writer": False}},
        results={"alpha": {"fetch": fetched}},
    )

    async def scenario(client):
        assert "alpha__writer" in await _names(client)
        monkeypatch.delenv("AD_MCP_WRITES_ENABLED")
        return [
            await client.call_tool("alpha__fetch", {"n": 424242}),
            await client.call_tool("alpha__writer", {"n": 424242}),
            await client.call_tool("alpha__fetch", {"n": ARG_MARKER}),
            await client.call_tool("nope__x", {"n": 424242}),
        ]

    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    (over_stdio,) = served._through_cli(tmp_path, monkeypatch, scenario)
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    face_record = tmp_path / "face.jsonl"
    with _face(monkeypatch, face_record) as line:
        over_http = _connect(line, scenario)

    assert [_dump(r) for r in over_http] == [_dump(r) for r in over_stdio]
    assert not over_http[0].is_error
    assert over_http[0].content[0].text == RESULT_MARKER
    reasons = ["discovered_not_read_only", "upstream_invalid_args", "tool_not_in_capability"]
    # The argument refusal's text also names the field and the rule, never the value.
    texts = [reasons[0], 'upstream_invalid_args: {"field":["n"],"rule":"type"}', reasons[2]]
    for result, text in zip(over_http[1:], texts, strict=True):
        _assert_refused(result, text)
    assert logs["alpha"].read_text() == "fetch\nfetch\n"

    events = record.read(face_record)
    assert _comparable(events) == _comparable(served._events(tmp_path))
    assert [e["kind"] for e in events] == ["tool_call"] + ["refusal"] * 3
    assert [e["error_type"] for e in events[1:]] == reasons
    assert {(e["session_id"], e["task_id"]) for e in events} == {("mcp-http", "mcp-http")}
    text = json.dumps(_comparable(events))
    for marker in ("424242", ARG_MARKER, RESULT_MARKER):
        assert marker not in text
    assert line["token"] not in face_record.read_text()


def test_unlisted_writer_is_refused_as_on_stdio(tmp_path, monkeypatch):
    """Fails if a write tool is served with writes off, or is refused differently from stdio."""
    logs = served._configure(
        tmp_path,
        monkeypatch,
        {"alpha": {"fetch": served._tool(), "writer": served._tool()}},
        read_only={"alpha": {"writer": False}},
    )

    async def scenario(client):
        return await _names(client), await client.call_tool("alpha__writer", {"n": 1})

    ((stdio_names, over_stdio),) = served._through_cli(tmp_path, monkeypatch, scenario)
    with _face(monkeypatch, tmp_path / "face.jsonl") as line:
        names, over_http = _connect(line, scenario)
    assert "alpha__writer" not in stdio_names + names
    _assert_refused(over_http, "tool_not_in_capability")
    assert _dump(over_http) == _dump(over_stdio)
    assert not logs["alpha"].exists()


def test_kept_lookup_returns_no_code_and_writes_no_record(tmp_path, monkeypatch):
    """Fails if a kept search or describe fails, shows code or writes an event."""
    served._configure(tmp_path, monkeypatch, {"alpha": {"fetch": served._tool()}})
    name = kept._seed(
        kept_programs.store_root(), kept.CODE_A, "overdue invoices per customer", reviewed=False
    )

    async def scenario(client):
        return (
            await client.call_tool(mcp_server.KEPT_SEARCH_TOOL, {"word": "customer"}),
            await client.call_tool(
                mcp_server.KEPT_DESCRIBE_TOOL, {"name": name, "version": kept_programs.VERSION}
            ),
        )

    face_record = tmp_path / "face.jsonl"
    with _face(monkeypatch, face_record) as line:
        search, describe = _connect(line, scenario)
    assert not search.is_error
    assert [p["name"] for p in search.structured_content["programs"]] == [name]
    assert not describe.is_error
    assert describe.structured_content["program"]["name"] == name
    for result in (search, describe):
        assert "CODEMARK_A_91" not in json.dumps(_dump(result))
    assert not face_record.exists() or record.read(face_record) == []


_ECHO_CODE = (
    "def run(tools, args):\n"
    '    a = tools.call("alpha/fetch", {"n": 1})\n'
    '    return {"given": args["given"], "text": a["content"][0]["text"]}\n'
)


def _run_arguments(name, **more):
    return {"name": name, "version": kept_programs.VERSION, **more}


def test_kept_run_tool_is_listed_and_no_tool_takes_code(tmp_path, monkeypatch):
    """Fails if the face does not list run_kept_program, or any tool lists or accepts code."""
    root = kept_run._ready(tmp_path, monkeypatch)
    name = kept_run._seed(tmp_path, _fetch_code(1))
    code = _fetch_code(2)

    async def scenario(client):
        return (
            (await client.list_tools()).tools,
            await client.call_tool("run_attended_code", {"code": code}),
            await client.call_tool("run_submitted_code", {"code": code}),
            await client.call_tool(mcp_server.KEPT_RUN_TOOL, _run_arguments(name, code=code)),
        )

    with _face(monkeypatch, tmp_path / "face.jsonl") as line:
        tools, attended, submitted, with_code = _connect(line, scenario)
    assert [t.name for t in tools] == [
        "alpha__fetch",
        "beta__fetch",
        "gamma__fetch",
        mcp_server.KEPT_RUN_TOOL,
        *mcp_server.KEPT_TOOLS,
    ]
    for tool in tools:
        assert "code" not in tool.input_schema["properties"]
    _assert_refused(attended, "tool_not_in_capability")
    _assert_refused(submitted, "tool_not_in_capability")
    _assert_refused(with_code, mcp_server.KEPT_INVALID_ARGS)
    assert kept_run._calls(root, "alpha") == ""


def test_reviewed_program_runs_and_its_record_is_value_free(tmp_path, monkeypatch):
    """Fails if a reviewed program does not run once over HTTP, or its record holds a value."""
    root = kept_run._ready(tmp_path, monkeypatch)
    kept_run._answer(root, RESULT_MARKER)
    name = kept_run._seed(tmp_path, _ECHO_CODE)

    async def scenario(client):
        return await client.call_tool(
            mcp_server.KEPT_RUN_TOOL, _run_arguments(name, inputs={"given": ARG_MARKER})
        )

    face_record = tmp_path / "face.jsonl"
    with _face(monkeypatch, face_record) as line:
        result = _connect(line, scenario)
    assert result.structured_content == {"value": {"given": ARG_MARKER, "text": RESULT_MARKER}}
    assert kept_run._calls(root, "alpha") == "fetch\n"
    events = record.read(face_record)
    kinds = [e["kind"] for e in events]
    for kind, count in (("reuse_hit", 1), ("tool_call", 1), ("result", 1), ("refusal", 0)):
        assert kinds.count(kind) == count, kind
    assert {e["caller"] for e in events} == {"local"}
    text = face_record.read_text(encoding="utf-8")
    for absent in (ARG_MARKER, RESULT_MARKER, line["token"]):
        assert absent not in text


@pytest.mark.parametrize(
    ("reviewed", "reason"), [(False, "kept_not_reviewed"), (True, "code_run_pin_mismatch")]
)
def test_kept_run_is_refused_as_on_stdio(tmp_path, monkeypatch, reviewed, reason):
    """Fails if an unreviewed or changed-tool program runs, or is refused unlike on stdio."""
    root = kept_run._ready(tmp_path, monkeypatch)
    name = kept_run._seed(tmp_path, _fetch_code(1), reviewed=reviewed)
    if reviewed:
        _redescribe(root)
    scenario = kept_run._call_run(name)
    over_stdio = kept_run._serve(tmp_path, monkeypatch, scenario)
    face_record = tmp_path / "face.jsonl"
    with _face(monkeypatch, face_record) as line:
        over_http = _connect(line, scenario)
    _assert_refused(over_http, reason)
    assert _dump(over_http) == _dump(over_stdio)
    events = record.read(face_record)
    assert [e["error_type"] for e in events] == [reason]
    assert _comparable(events) == _comparable(served._events(tmp_path))
    assert kept_run._calls(root, "alpha") == ""


def test_overlapping_kept_runs_keep_the_call_total(tmp_path, monkeypatch):
    """Fails if two kept runs at once make more calls than the upstream's call total allows."""
    entries = {"alpha": {"code_runs_allowed": True, "code_call_bound": 1}}
    root = kept_run._ready(tmp_path, monkeypatch, entries)
    scenario = kept_run._call_run(kept_run._seed(tmp_path, _fetch_code(1)))
    face_record = tmp_path / "face.jsonl"
    with _face(monkeypatch, face_record) as line, ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(_connect, line, scenario) for _ in range(2)]
        results = [future.result(WAIT_S) for future in futures]
    (refused,) = [r for r in results if r.is_error]
    _assert_refused(refused, "code_call_bound_reached")
    assert kept_run._calls(root, "alpha") == "fetch\n"
    assert [e["kind"] for e in record.read(face_record)].count("tool_call") == 1


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "localhost", "::1", "::", ""])
def test_other_bind_hosts_are_refused_first(tmp_path, monkeypatch, capsys, host):
    """Fails if a host other than 127.0.0.1 is accepted, or refused after any start-up work."""
    served._configure(tmp_path, monkeypatch, {"alpha": {"fetch": served._tool()}})
    reached = []

    def spy(label):
        def _raise(*args, **kwargs):
            reached.append(label)
            raise AssertionError(label)

        return _raise

    monkeypatch.setattr(http_face, "_listen", spy("_listen"))
    monkeypatch.setattr(external_config, "load_upstreams", spy("load_upstreams"))
    monkeypatch.setattr(upstream_startup, "open_all", spy("open_all"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve-http", "--host", host, "--record", str(tmp_path / "face.jsonl")])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.err.splitlines() == ["ad-mcp: serve-http refused: bind_host_not_loopback"]
    assert captured.out == ""
    assert reached == []


def test_credential_host_and_origin_are_checked_before_serving(tmp_path, monkeypatch):
    """Fails if a request without this start's credential, or from elsewhere, reaches the tools."""
    logs = served._configure(tmp_path, monkeypatch, {"alpha": {"fetch": served._tool()}})
    reached = []
    for method in ("recompute", "current"):
        real = getattr(mcp_server.ServedList, method)

        def spied(self, _real=real, _method=method):
            reached.append(_method)
            return _real(self)

        monkeypatch.setattr(mcp_server.ServedList, method, spied)

    bodies = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "alpha__fetch", "arguments": {"n": 1}},
        },
    ]
    accept = {"Accept": "application/json, text/event-stream"}

    with _face(monkeypatch, tmp_path / "first.jsonl") as first:
        pass
    face_record = tmp_path / "second.jsonl"
    with _face(monkeypatch, face_record) as line:
        assert line["token"] != first["token"]
        good = _bearer(line["token"])
        with httpx2.Client(timeout=WAIT_S, trust_env=False) as http:

            def post(body, headers):
                return http.post(line["url"], json=body, headers={**accept, **headers})

            for body in bodies:
                for headers in (
                    {},
                    _bearer("wrong"),
                    _bearer(first["token"]),
                    {"Authorization": line["token"]},
                ):
                    reply = post(body, headers)
                    assert reply.status_code == 401
                    assert reply.json() == {"refusal": "credential_missing_or_wrong"}
                reply = post(body, {**good, "Host": "attacker.example"})
                assert reply.status_code == 403
                assert reply.json() == {"refusal": "host_not_local"}
                reply = post(body, {**good, "Origin": "http://attacker.example"})
                assert reply.status_code == 403
            assert reached == []
            assert not logs["alpha"].exists()
            assert not face_record.exists() or record.read(face_record) == []

            listing, call = (post(body, good) for body in bodies)
    assert listing.status_code == call.status_code == 200
    assert "alpha__fetch" in [t["name"] for t in listing.json()["result"]["tools"]]
    assert call.json()["result"]["structuredContent"] == {"n": 1}
    assert reached == ["recompute", "current"]


def test_command_without_config_exits_2(tmp_path, capsys):
    """Fails if the face starts, or serves the synthetic tools, with no upstream configured."""
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve-http", "--record", str(tmp_path / "face.jsonl")])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [
        f"ad-mcp: serve-http: not_configured: {external_config.CONFIG_ENV} is not set"
    ]
    assert captured.out == ""


def test_command_passes_record_and_port(tmp_path, monkeypatch):
    """Fails if the record order or the port given does not reach the face."""
    started = []
    monkeypatch.setattr(http_face, "serve", lambda *args: started.append(args))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cli.main(["serve-http"])
    monkeypatch.setenv("AD_MCP_RECORD_PATH", str(tmp_path / "set.jsonl"))
    cli.main(["serve-http"])
    cli.main(["serve-http", "--port", "8931", "--record", str(tmp_path / "given.jsonl")])
    default = tmp_path / "home" / "ad-mcp-records" / "serve-http" / "record.jsonl"
    assert started == [
        ("127.0.0.1", 0, default),
        ("127.0.0.1", 0, tmp_path / "set.jsonl"),
        ("127.0.0.1", 8931, tmp_path / "given.jsonl"),
    ]


def test_record_inside_the_repository_is_refused(monkeypatch, capsys):
    """Fails if the face may write its record inside the repository."""
    started = []
    monkeypatch.setattr(http_face, "serve", lambda *args: started.append(args))
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve-http", "--record", str(REPO / "face.jsonl")])
    assert exc.value.code == 2
    assert capsys.readouterr().err.splitlines() == ["ad-mcp: serve-http: output_inside_repository"]
    assert started == []


def test_startup_lines_name_serve_http_and_hold_no_token(tmp_path, monkeypatch, capsys):
    """Fails if a start-up line names the other command or shows the credential."""
    served._configure(tmp_path, monkeypatch, {"alpha": {"fetch": served._tool()}})
    with _face(monkeypatch, tmp_path / "face.jsonl") as line:
        pass
    err = capsys.readouterr().err
    assert err.splitlines() == [
        "ad-mcp: serve-http: annotation_only_read_only: alpha: 0",
        "ad-mcp: serve-http: unevaluable_input_schema: alpha: 0",
    ]
    assert line["token"] not in err


def test_refused_exposed_name_names_serve_http(tmp_path, monkeypatch, capsys):
    """Fails if a name collision at start-up is not typed, or names the other command."""
    served._configure(
        tmp_path, monkeypatch, {"a": {"b__c": served._tool()}, "a__b": {"c": served._tool()}}
    )
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve-http", "--record", str(tmp_path / "face.jsonl")])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert (
        'ad-mcp: serve-http: exposed_name_refused: name_collision: "a__b__c"' in err.splitlines()
    )
    assert "serve-stdio" not in err


def test_setup_doc_section():
    """Fails if docs/SETUP.md stops stating how the face starts, binds and what it leaves out."""
    text = (REPO / "docs" / "SETUP.md").read_text(encoding="utf-8")
    heading = "## Serving the upstream tools over local Streamable HTTP\n"
    assert text.count(heading) == 1
    section = text.split(heading)[1].split("\n## ")[0]
    for phrase in (
        "uv run ad-mcp serve-http",
        "`127.0.0.1` only",
        "lists and answers `run_kept_program`",
        "Only a reviewed kept program whose tools match their recorded pins runs",
        "It runs no new model-written code",
        mcp_server.KEPT_SEARCH_TOOL,
        mcp_server.KEPT_DESCRIBE_TOOL,
        mcp_server.KEPT_RUN_TOOL,
    ):
        assert phrase in section
