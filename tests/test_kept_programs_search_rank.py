"""kept_programs.search ranks first what run_kept_program would start now and says why every other
match is not runnable.

Hermetic: stdio stubs, one ephemeral 127.0.0.1 port, every path under tmp_path, synthetic data
only. A kept name is a code hash, so a test picks code variants by their sorted names.
"""

from __future__ import annotations

import base64
import json
from contextlib import contextmanager
from pathlib import Path

import httpx2
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from reviewed_signing import trust_public_key
from test_http_face import _connect, _dump, _face
from test_mcp_server_upstream_tools import _through_cli
from test_run_operation_named_upstreams import _calls, _repin, _setup

from ad_mcp import (
    cli,
    contract,
    external_config,
    http_transport,
    kept_approval,
    kept_programs,
    list_upstream_tools,
    mcp_server,
    record,
    reviewed_approval,
    spend_ledger,
    store,
    tool_pins,
)
from ad_mcp.discovered_admission import DiscoveredRefusal
from ad_mcp.upstream_code_run_gate import GateRefusal

NEED = "synthetic totals per customer"
WORD = "customer"
QUESTION = "Which customer has overdue invoices?"
SEARCH_WAIT_S = 120
VERDICT_FIELDS = {"runnable", "not_runnable_code", "not_runnable_reason"}
ALLOWED = {"code_runs_allowed": True}
BOTH = {"alpha": ALLOWED, "beta": ALLOWED}
TOOL_FREE = "def run(tools, args):\n    return 1\n"


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    for name in (
        "AD_MCP_WRITES_ENABLED",
        "AD_MCP_RECORD_PATH",
        "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
    ):
        monkeypatch.delenv(name, raising=False)


def _code(upstream: str, n: int) -> str:
    return (
        "def run(tools, args):\n"
        f'    a = tools.call("{upstream}/fetch", {{"n": {n}}})\n'
        '    return a["structuredContent"]["n"]\n'
    )


def _name(code: str) -> str:
    return kept_programs.kept_name(contract.code_sha256(code))


def _codes(upstream: str, count: int) -> list[str]:
    """``count`` code variants calling one upstream, in the order of their kept names."""
    return sorted((_code(upstream, n) for n in range(count)), key=_name)


def _free_codes(count: int) -> list[str]:
    """``count`` code variants calling no tool, in the order of their kept names."""
    return sorted((f"def run(tools, args):\n    return {n}\n" for n in range(count)), key=_name)


def _seed(code: str, called: tuple[str, ...] = ("alpha/fetch",), need: str = NEED) -> str:
    """Keep one unreviewed program and return its kept name."""
    sha = contract.code_sha256(code)
    kept_programs.keep(
        kept_programs.store_root(),
        {"code": code, "code_sha256": sha, "trust_tier": "generated_unreviewed"},
        list(called),
        need,
    )
    return kept_programs.kept_name(sha)


def _mark_reviewed(name: str, key: Ed25519PrivateKey | None) -> None:
    """Mark a kept entry reviewed, with an approval signed by ``key``, or none when it is None."""
    root = kept_programs.store_root()
    entry = kept_programs.load(root, name, kept_programs.VERSION)
    entry["trust_tier"] = reviewed_approval.REVIEWED_TIER
    if key is not None:
        signature = key.sign(
            reviewed_approval.signed_bytes(name, kept_programs.VERSION, entry["code_sha256"])
        )
        entry["approval"] = {
            "name": name,
            "version": kept_programs.VERSION,
            "code_sha256": entry["code_sha256"],
            "tier": reviewed_approval.REVIEWED_TIER,
            "signature": base64.b64encode(signature).decode("ascii"),
        }
    store.put(root, entry)


def _approve(*names: str) -> None:
    """Sign every named entry with one fresh key and trust that key once."""
    key = Ed25519PrivateKey.generate()
    trust_public_key(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    for name in names:
        _mark_reviewed(name, key)


def _search(query: str = WORD) -> list[dict]:
    return kept_programs.search(
        kept_programs.store_root(), query, external_config.load_upstreams()
    )


def _ranks(results: list[dict]) -> list[tuple[str, bool, int]]:
    return [(r["name"], r["runnable"], r["shared_word_count"]) for r in results]


def _by_name(results: list[dict]) -> dict[str, dict]:
    return {r["name"]: r for r in results}


def _change_schema(root: Path, upstream: str) -> None:
    path = root / upstream / "tools.json"
    tools = json.loads(path.read_text(encoding="utf-8"))
    tools["fetch"]["inputSchema"] = {
        "type": "object",
        "properties": {"n": {"type": "integer"}, "extra": {"type": "string"}},
    }
    path.write_text(json.dumps(tools), encoding="utf-8")


def _count_opens(monkeypatch, failing: str | None = None) -> list[str]:
    """Record every open_spec entry by upstream name; ``failing`` raises a transport error."""
    opened: list[str] = []
    real = list_upstream_tools.open_spec

    @contextmanager
    def _open(spec):
        opened.append(spec.name)
        if spec.name == failing:
            raise http_transport.HttpTransportError("synthetic_failure")
        with real(spec) as session:
            yield session

    monkeypatch.setattr(list_upstream_tools, "open_spec", _open)
    return opened


def test_served_search_puts_the_runnable_program_first(tmp_path, monkeypatch):
    """Fails if a served search does not rank the runnable match first, does not say why the
    others are not runnable, or calls a tool, writes an event or changes a pin."""
    stubs = _setup(tmp_path, monkeypatch, BOTH)
    # gamma too: the face pins a first listing at start-up, and the pin file is compared below.
    _repin(tmp_path, "alpha", "beta", "gamma")
    *_, unreviewed_code, runnable_code = _codes("alpha", 12)
    changed_code = _codes("beta", 12)[0]
    runnable, unreviewed = _seed(runnable_code), _seed(unreviewed_code)
    changed = _seed(changed_code, ("beta/fetch",))
    assert runnable == max(runnable, unreviewed, changed)
    _approve(runnable, changed)
    _change_schema(stubs, "beta")
    pins = (tmp_path / "pins.json").read_bytes()

    # The first call loads the detector and the search starts two stub processes: on a loaded
    # machine that outlasts the shared 30 s guard, which only stops a hung test.
    monkeypatch.setattr("test_http_face.WAIT_S", SEARCH_WAIT_S)

    class _PatientClient(httpx2.AsyncClient):
        def __init__(self, **kwargs):
            super().__init__(**{"timeout": SEARCH_WAIT_S, **kwargs})

    monkeypatch.setattr(httpx2, "AsyncClient", _PatientClient)

    async def scenario(client):
        return await client.call_tool(mcp_server.KEPT_SEARCH_TOOL, {"word": WORD})

    face_record = tmp_path / "face.jsonl"
    with _face(monkeypatch, face_record) as line:
        answer = _connect(line, scenario)
    assert not answer.is_error
    programs = answer.structured_content["programs"]
    assert [p["name"] for p in programs] == [runnable, *sorted([unreviewed, changed])]
    assert [p["runnable"] for p in programs] == [True, False, False]
    found = _by_name(programs)
    assert found[runnable]["not_runnable_code"] is None
    assert found[runnable]["not_runnable_reason"] is None
    assert found[changed]["not_runnable_code"] == "code_run_pin_mismatch"
    assert "beta/fetch" in found[changed]["not_runnable_reason"]
    assert found[unreviewed]["not_runnable_code"] == "kept_not_reviewed"
    assert "not reviewed" in found[unreviewed]["not_runnable_reason"]
    assert not list(stubs.glob("*/calls.log"))
    assert not face_record.exists() or record.read(face_record) == []
    assert (tmp_path / "pins.json").read_bytes() == pins


@pytest.mark.parametrize("runnable", [True, False])
def test_closest_match_comes_first_in_its_group(tmp_path, monkeypatch, runnable):
    """Fails if a group lists a match sharing fewer query words ahead of one sharing more."""
    _setup(tmp_path, monkeypatch, BOTH)
    weak_code, close_code = _free_codes(2)
    weak = _seed(weak_code, (), "customer list")
    close = _seed(close_code, (), "overdue invoices per customer")
    assert weak < close
    if runnable:
        _approve(weak, close)
    assert _ranks(_search(QUESTION)) == [(close, runnable, 3), (weak, runnable, 1)]


def test_equal_counts_keep_name_and_version_order(tmp_path, monkeypatch):
    """Fails if equal counts leave name and version order, or a repeated word counts twice."""
    _setup(tmp_path, monkeypatch, BOTH)
    first_code, second_code = _free_codes(2)
    second = _seed(second_code, (), "customer customer list")
    first = _seed(first_code, (), "overdue list")
    root = kept_programs.store_root()
    store.put(root, {**kept_programs.load(root, first, kept_programs.VERSION), "version": "1.0.1"})
    found = [(r["name"], r["version"], r["shared_word_count"]) for r in _search(QUESTION)]
    assert found == [(first, "1.0.0", 1), (first, "1.0.1", 1), (second, "1.0.0", 1)]


def test_both_faces_rank_runnable_first_then_by_shared_words(tmp_path, monkeypatch):
    """Fails if either served face ranks a count above runnability or differs from the other."""
    _setup(tmp_path, monkeypatch, BOTH)
    _repin(tmp_path, "alpha", "beta", "gamma")
    far_code, near_code, weak_code, close_code = _free_codes(4)
    far = _seed(far_code, (), "customer list")
    near = _seed(near_code, (), "overdue invoices per customer")
    weak = _seed(weak_code, (), "customer list")
    close = _seed(close_code, (), "overdue customer list")
    _approve(weak, close)

    async def scenario(client):
        answer = await client.call_tool(mcp_server.KEPT_SEARCH_TOOL, {"word": QUESTION})
        assert not answer.is_error
        return _ranks(answer.structured_content["programs"])

    (stdio,) = _through_cli(tmp_path, monkeypatch, scenario)
    with _face(monkeypatch, tmp_path / "face.jsonl") as line:
        http = _connect(line, scenario)
    assert stdio == [(close, True, 2), (weak, True, 1), (near, False, 3), (far, False, 1)]
    assert http == stdio


def test_unverified_approval_is_not_runnable(tmp_path, monkeypatch):
    """Fails if a missing approval, or one signed by an untrusted key, counts as an approval."""
    _setup(tmp_path, monkeypatch, BOTH)
    _repin(tmp_path, "alpha")
    good, missing, foreign = (_seed(code) for code in _codes("alpha", 3))
    _approve(good)
    _mark_reviewed(missing, None)
    _mark_reviewed(foreign, Ed25519PrivateKey.generate())
    results = _search()
    assert results[0]["name"] == good
    assert results[0]["runnable"] is True
    found = _by_name(results)
    for name, code in ((missing, "approval_missing"), (foreign, "signature_invalid")):
        assert found[name]["runnable"] is False
        assert found[name]["not_runnable_code"] == code
        assert "approval does not verify" in found[name]["not_runnable_reason"]


def test_a_raising_check_fails_closed_for_that_match_only(tmp_path, monkeypatch):
    """Fails if a check that raises marks its match runnable, shows the error or stops the
    search."""
    _setup(tmp_path, monkeypatch, BOTH)
    _repin(tmp_path, "alpha")
    broken, good, unreviewed = (_seed(code) for code in _codes("alpha", 3))
    _approve(broken, good)
    real = kept_approval.decide

    def _decide(entry, *args):
        if entry["name"] == broken:
            raise RuntimeError("SECRETMARK_31")
        return real(entry, *args)

    monkeypatch.setattr(kept_approval, "decide", _decide)
    results = _search()
    assert [(r["name"], r["not_runnable_code"]) for r in results] == [
        (good, None),
        (broken, kept_programs.CHECK_FAILED),
        (unreviewed, "kept_not_reviewed"),
    ]
    assert [r["runnable"] for r in results] == [True, False, False]
    assert "SECRETMARK_31" not in json.dumps(results)


def test_unreachable_upstream_marks_only_its_own_programs(tmp_path, monkeypatch):
    """Fails if one unreachable upstream affects another's match, or is tried twice."""
    _setup(tmp_path, monkeypatch, BOTH)
    _repin(tmp_path, "alpha", "beta")
    alpha = _seed(_code("alpha", 1))
    betas = [_seed(code, ("beta/fetch",)) for code in _codes("beta", 2)]
    _approve(alpha, *betas)
    opened = _count_opens(monkeypatch, failing="beta")
    results = _search()
    assert [r["name"] for r in results] == [alpha, *betas]
    assert results[0]["runnable"] is True
    for result in results[1:]:
        assert result["runnable"] is False
        assert result["not_runnable_code"] == "transport_failed"
        assert result["not_runnable_reason"].endswith(": beta")
        assert "synthetic_failure" not in result["not_runnable_reason"]
    assert sorted(opened) == ["alpha", "beta"]


def test_each_upstream_is_opened_once_per_search(tmp_path, monkeypatch):
    """Fails if two approved programs open their shared upstream more than once."""
    _setup(tmp_path, monkeypatch, BOTH)
    _repin(tmp_path, "alpha")
    names = [_seed(code) for code in _codes("alpha", 2)]
    _approve(*names)
    opened = _count_opens(monkeypatch)
    assert [(r["name"], r["runnable"]) for r in _search()] == [(n, True) for n in names]
    assert opened == ["alpha"]


def test_unreviewed_matches_open_nothing(tmp_path, monkeypatch):
    """Fails if a search with no approved match opens an upstream."""
    _setup(tmp_path, monkeypatch, BOTH)
    _repin(tmp_path, "alpha")
    names = [_seed(code) for code in _codes("alpha", 2)]
    opened = _count_opens(monkeypatch)
    assert [(r["name"], r["runnable"]) for r in _search()] == [(n, False) for n in names]
    assert opened == []


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("runnable", None),
        ("unreviewed", "kept_not_reviewed"),
        ("approval_missing", "approval_missing"),
        ("pin_changed", "code_run_pin_mismatch"),
        ("write_tool", "code_run_write_attempted"),
        ("spent_total", "code_call_bound_reached"),
        ("identity_changed", "discovered_identity_changed"),
        ("undeclared", "code_run_upstream_not_declared"),
    ],
)
def test_verdict_equals_the_run_refusal(tmp_path, monkeypatch, case, expected):
    """Fails if a search verdict differs from what run_reviewed then does."""
    alpha = {
        "write_tool": {**ALLOWED, "tools": {"fetch": {"read_only": False}}},
        "spent_total": {**ALLOWED, "code_call_bound": 1},
        "undeclared": {},
    }.get(case, ALLOWED)
    stubs = _setup(tmp_path, monkeypatch, {"alpha": alpha})
    _repin(tmp_path, "alpha")
    name = _seed(_code("alpha", 1))
    if case == "approval_missing":
        _mark_reviewed(name, None)
    elif case != "unreviewed":
        _approve(name)
    if case == "pin_changed":
        _change_schema(stubs, "alpha")
    elif case == "write_tool":
        monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    elif case == "spent_total":
        spend_ledger.append(spend_ledger.CountedCall("alpha"))
    elif case == "identity_changed":
        pins = tmp_path / "pins.json"
        recorded = tool_pins.read_pins(pins, "alpha")
        tool_pins.write_pins(pins, "alpha", recorded, identity="0" * 64)

    (found,) = _search()
    assert found["not_runnable_code"] == expected
    assert found["runnable"] is (expected is None)
    assert _calls(stubs, "alpha") == ""

    def _run():
        return kept_programs.run_reviewed(
            tmp_path / "r.jsonl", name, kept_programs.VERSION, external_config.load_upstreams()
        )

    if expected is None:
        assert _run().ok is True
        assert _calls(stubs, "alpha") == "fetch\n"
        return
    with pytest.raises(kept_programs.KeptRunRefused) as refused:
        _run()
    assert found["not_runnable_code"] == refused.value.reason
    assert _calls(stubs, "alpha") == ""


@pytest.mark.parametrize("declared", [False, True])
def test_tool_free_program_needs_a_declared_upstream(tmp_path, monkeypatch, declared):
    """Fails if a program that calls no tool is runnable where no upstream allows code runs."""
    _setup(tmp_path, monkeypatch, {"alpha": ALLOWED} if declared else {})
    name = _seed(TOOL_FREE, ())
    _approve(name)
    opened = _count_opens(monkeypatch)
    (found,) = _search()
    assert found["runnable"] is declared
    assert found["not_runnable_code"] == (
        None if declared else GateRefusal.UPSTREAM_NOT_DECLARED.value
    )
    assert opened == []


def test_results_hold_the_listed_fields_and_the_verdict_only(tmp_path, monkeypatch):
    """Fails if a result lacks a field or holds the code or the approval."""
    _setup(tmp_path, monkeypatch, BOTH)
    _repin(tmp_path, "alpha")
    approved, _unreviewed = (_seed(code) for code in _codes("alpha", 2))
    _approve(approved)
    entry = kept_programs.load(kept_programs.store_root(), approved, kept_programs.VERSION)
    results = _search()
    assert len(results) == 2
    for result in results:
        assert set(result) == set(kept_programs.LISTED_FIELDS) | VERDICT_FIELDS | {
            "shared_word_count"
        }
    text = json.dumps(results)
    assert "tools.call" not in text
    assert entry["approval"]["signature"] not in text


def test_reason_texts_are_keyed_by_the_refusal_values():
    """Fails if a refusal value is renamed without its text, or a text has no refusal."""
    assert set(kept_programs.NOT_RUNNABLE_TEXT) == {
        kept_programs.RunRefusal.NOT_REVIEWED.value,
        kept_programs.LoadRefusal.CODE_HASH_MISMATCH.value,
        GateRefusal.PIN_MISMATCH.value,
        GateRefusal.UPSTREAM_NOT_CONFIGURED.value,
        GateRefusal.UPSTREAM_NOT_DECLARED.value,
        GateRefusal.TOOL_NOT_READ_ONLY.value,
        GateRefusal.WRITE_ATTEMPTED.value,
        DiscoveredRefusal.IDENTITY_CHANGED.value,
        "transport_failed",
        spend_ledger.REFUSAL_REASON,
        kept_programs.CHECK_FAILED,
    }


def test_no_entries_give_no_refusals():
    """Fails if an empty batch gives anything."""
    assert cli.kept_run_refusals([], {}) == []


@pytest.mark.parametrize("declared", [True, False])
def test_configured_stdio_looks_up_as_the_http_face_does(tmp_path, monkeypatch, declared):
    """Fails if configured stdio does not list the lookup tools or answers unlike serve-http."""
    _setup(tmp_path, monkeypatch, BOTH if declared else {})
    _repin(tmp_path, "alpha", "beta", "gamma")
    approved, _unreviewed = (_seed(code) for code in _codes("alpha", 2))
    _approve(approved)
    version = kept_programs.VERSION
    calls = (
        (mcp_server.KEPT_SEARCH_TOOL, {"word": WORD}),
        (mcp_server.KEPT_SEARCH_TOOL, {"word": "nomatch"}),
        (mcp_server.KEPT_DESCRIBE_TOOL, {"name": approved, "version": version}),
        (mcp_server.KEPT_DESCRIBE_TOOL, {"name": "kept.get_" + "0" * 64, "version": version}),
    )

    async def scenario(client):
        tools = (await client.list_tools()).tools
        kept = [_dump(t) for t in tools if t.name in mcp_server.KEPT_TOOLS]
        answers = [_dump(await client.call_tool(name, args)) for name, args in calls]
        return [t.name for t in tools], kept, answers

    (result,) = _through_cli(tmp_path, monkeypatch, scenario)
    with _face(monkeypatch, tmp_path / "face.jsonl") as line:
        assert result == _connect(line, scenario)
    names, kept, (matched, unmatched, described, unknown) = result
    assert [t["name"] for t in kept] == list(mcp_server.KEPT_TOOLS)
    assert (mcp_server.KEPT_RUN_TOOL in names) is declared
    programs = matched["structuredContent"]["programs"]
    assert len(programs) == 2
    assert _by_name(programs)[approved]["runnable"] is declared
    assert unmatched["structuredContent"] == {"programs": []}
    assert described["structuredContent"]["program"]["name"] == approved
    assert unknown["isError"] is True
    assert unknown["content"][0]["text"] == "kept_not_found"


def test_configured_stdio_lookup_runs_nothing_and_records_nothing(tmp_path, monkeypatch):
    """Fails if a lookup runs a program, calls a tool, re-lists the upstreams or writes an event."""
    stubs = _setup(tmp_path, monkeypatch, BOTH)
    _repin(tmp_path, "alpha", "beta", "gamma")
    approved = _seed(_code("alpha", 1))
    _approve(approved)
    _seed(_code("beta", 1), called=("beta/fetch",))
    runs: list[tuple] = []
    monkeypatch.setattr(cli, "_attended_need_run", lambda *args, **kwargs: runs.append(args))
    opened = _count_opens(monkeypatch)
    relisted: list[int] = []
    real_relist = mcp_server._relist

    def _counted_relist(*args, **kwargs):
        relisted.append(1)
        return real_relist(*args, **kwargs)

    monkeypatch.setattr(mcp_server, "_relist", _counted_relist)
    record_path = tmp_path / "r.jsonl"

    async def scenario(client):
        fetched = await client.call_tool("alpha__fetch", {"n": 1})
        assert not fetched.is_error
        before = record_path.read_bytes()
        opened.clear()
        relisted.clear()
        found = await client.call_tool(mcp_server.KEPT_SEARCH_TOOL, {"word": WORD})
        described = await client.call_tool(
            mcp_server.KEPT_DESCRIBE_TOOL, {"name": approved, "version": kept_programs.VERSION}
        )
        return found, described, before, list(opened), len(relisted)

    (result,) = _through_cli(tmp_path, monkeypatch, scenario)
    found, described, before, lookup_opens, lookup_relists = result
    assert not found.is_error
    assert len(found.structured_content["programs"]) == 2
    assert not described.is_error
    assert described.structured_content["program"]["name"] == approved
    assert lookup_opens == ["alpha"]
    assert lookup_relists == 0
    assert runs == []
    assert [_calls(stubs, name) for name in ("alpha", "beta", "gamma")] == ["fetch\n", "", ""]
    assert before
    assert record_path.read_bytes() == before
