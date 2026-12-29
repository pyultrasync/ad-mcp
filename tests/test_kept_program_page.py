"""``ad-mcp write-kept-program-page``: one kept program as one static HTML review page.

Every test runs the command through ``cli.main`` and parses the file it wrote. Hermetic: the
upstreams are stdio stubs, every path is under tmp_path, synthetic data only.
"""

from __future__ import annotations

import html
import json
import re
from html.parser import HTMLParser
from pathlib import Path

import drift_harness
import operator_terminal
import pytest
from reviewed_signing import signed_approval, trust_public_key
from test_agent_approval import _keys, _promote
from test_e2e_serve_stdio_upstreams import SCHEMA
from test_kept_program_served_run import _ready, _seed
from test_kept_programs import _fetch_code, _invoke, _root, _run
from test_operator_key import _P, _create, _sign_argv
from test_run_attended_code import _DECLARED

from ad_mcp import (
    contract,
    cs_task_replay,
    external_admission,
    external_config,
    kept_program_view,
    kept_programs,
    record,
)

PIN = external_admission.listed_schema_sha256(SCHEMA)
CODE = _fetch_code(1)
SHA = contract.code_sha256(CODE)
NAME = kept_programs.kept_name(SHA)
VERSION = kept_programs.VERSION


class _Page(HTMLParser):
    """The elements, the text of each element with an id, and each tool row's cells."""

    def __init__(self, source: str) -> None:
        super().__init__()
        self.source = source
        self.elements: list[tuple[str, list[tuple[str, str | None]]]] = []
        self.text: dict[str, str] = {}
        self.rows: list[list[str]] = []
        self._open: list[tuple[str, str | None]] = []
        self._in_row = False
        self.feed(source)
        self.close()
        # As a browser does, drop the one newline that directly follows <pre>.
        self.text["code"] = self.text["code"].removeprefix("\n")

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, attrs))
        if tag == "meta":
            return
        element_id = dict(attrs).get("id")
        self._open.append((tag, element_id))
        if element_id is not None:
            self.text[element_id] = ""
        if tag == "tr":
            self._in_row = dict(attrs).get("class") == "tool"
            if self._in_row:
                self.rows.append([])
        if tag == "td" and self._in_row:
            self.rows[-1].append("")

    def handle_endtag(self, tag):
        assert self._open.pop()[0] == tag
        if tag == "tr":
            self._in_row = False

    def handle_data(self, data):
        for _, element_id in self._open:
            if element_id is not None:
                self.text[element_id] += data
        if self._in_row and self._open[-1][0] == "td":
            self.rows[-1][-1] += data


@pytest.fixture(autouse=True)
def _opt_in_off(monkeypatch):
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")


@pytest.fixture
def stubs(tmp_path, monkeypatch, capsys) -> Path:
    """One program kept by a clean run against the pinned alpha stub; the stubs root."""
    root = drift_harness.baseline(tmp_path, monkeypatch, _DECLARED)
    assert _run(tmp_path, CODE) == 0
    capsys.readouterr()
    return root


def _argv(out: Path, name: str = NAME) -> list[str]:
    return ["write-kept-program-page", name, VERSION, "--out", str(out)]


def _write(tmp_path: Path, name: str = NAME, file: str = "page.html") -> _Page:
    """Run the command, require exit 0 and return the parsed page."""
    out = tmp_path / file
    assert _invoke(_argv(out, name)) == 0
    return _Page(out.read_bytes().decode("utf-8"))


def _keep(tmp_path: Path, code: str, pins: dict[str, str | None], need: str | None = None) -> str:
    """Keep ``code`` as calling the tools of ``pins``, each with its stored pin; return its name."""
    sha = contract.code_sha256(code)
    operation = {
        "trust_tier": "generated_unreviewed",
        "code_sha256": sha,
        "code": code,
        "dependencies": [{"tool": tool, "schema_sha256": pin} for tool, pin in pins.items()],
    }
    kept_programs.keep(_root(tmp_path), operation, list(pins), need)
    return kept_programs.kept_name(sha)


def test_writes_one_page_and_changes_nothing_else(tmp_path, stubs):
    """Fails if the page is not the one file written, misses the code or the equal fingerprints,
    or the command changes the kept file or the pin file."""
    kept, pins = _root(tmp_path) / f"{NAME}@{VERSION}.json", drift_harness.pins_path(tmp_path)
    before = kept.read_bytes(), pins.read_bytes()
    files = {p for p in tmp_path.rglob("*") if p.is_file()}
    page = _write(tmp_path)
    assert {p for p in tmp_path.rglob("*") if p.is_file()} - files == {tmp_path / "page.html"}
    assert page.source.startswith("<!DOCTYPE html>")
    assert page.rows == [["alpha/fetch", PIN, PIN, "unchanged", ""]]
    assert page.text["code"] == CODE
    assert (kept.read_bytes(), pins.read_bytes()) == before


def test_page_is_static_and_self_contained(tmp_path, stubs):
    """Fails if the page can run, submit, link to or load anything, or declares no charset."""
    page = _write(tmp_path)
    tags = {tag for tag, _ in page.elements}
    assert not tags & {"script", "button", "form", "input", "iframe", "link", "img", "a"}
    names = {name for _, attrs in page.elements for name, _ in attrs}
    assert not names & {"src", "href"}
    assert not [name for name in names if name.startswith("on")]
    assert "url(" not in page.source
    assert "@import" not in page.source
    assert ("meta", [("charset", "utf-8")]) in page.elements


def test_hostile_markup_stays_text(tmp_path, monkeypatch):
    """Fails if markup in the code, need, tool or upstream name reaches the page unescaped or
    adds an element or attribute that a harmless program's page does not have."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    code = "</pre><script>alert(\"1\" + '&amp;')</script>"
    need = '</p><img src="x" onerror="alert(2)">'
    upstream, bare = "<svg onload='alert(3)'>", '</td><a href="x">fetch&</a>'
    harmless = _write(tmp_path, _keep(tmp_path, "x = 1", {"alpha/fetch": None}, "n"), "a.html")
    name = _keep(tmp_path, code, {f"{upstream}/{bare}": None}, need)
    page = _write(tmp_path, name, "b.html")
    for hostile in (code, need, upstream, bare):
        assert hostile not in page.source
        assert html.escape(hostile) in page.source
    assert page.elements == harmless.elements
    assert page.text["code"] == code
    assert page.text["need"] == need
    assert page.rows[0][0] == f"{upstream}/{bare}"


def test_hash_equals_the_one_the_sign_command_prints(tmp_path, stubs):
    """Fails if the page's hash is not the one the operator sees when signing, or its marked
    tail is not the last 6 characters."""
    _create(tmp_path)
    argv = _sign_argv(NAME, tmp_path / "approval.json")
    code, shown = operator_terminal.run(tmp_path, argv, [_P])
    assert code == 0, shown
    (signed,) = re.findall(r"^signing: .* code_sha256=(\w+)$", shown, re.MULTILINE)
    page = _write(tmp_path)
    assert page.text["hash-head"] + page.text["hash-tail"] == signed
    assert page.text["hash-tail"] == signed[-6:]
    assert '</span><span id="hash-tail">' in page.source


def test_changed_schema_shows_both_fingerprints(tmp_path, stubs):
    """Fails if a changed input schema is not marked, or either fingerprint is missing."""
    drift_harness.input_schema_changed(stubs, drift_harness.pins_path(tmp_path))
    listed = drift_harness.listing()[drift_harness.UPSTREAM][drift_harness.TOOL]
    now = external_admission.listed_schema_sha256(listed.input_schema)
    assert now != PIN
    assert _write(tmp_path).rows == [["alpha/fetch", PIN, now, "changed", ""]]


def test_removed_tool_is_not_listed(tmp_path, stubs):
    """Fails if a tool its upstream no longer lists is not marked, or loses its fingerprint."""
    drift_harness.tool_removed(stubs, drift_harness.pins_path(tmp_path))
    assert _write(tmp_path).rows == [["alpha/fetch", PIN, "not obtained", "not listed", ""]]


def test_one_unreachable_upstream_does_not_hide_the_other(tmp_path, stubs):
    """Fails if an upstream that cannot start stops the page or the other upstream's check."""
    # Only alpha is pinned, so beta has no recorded identity for the new command to differ from.
    config = tmp_path / "external-server.json"
    doc = json.loads(config.read_text(encoding="utf-8"))
    doc["servers"]["beta"]["command"] = str(tmp_path / "no-such-command")
    config.write_text(json.dumps(doc), encoding="utf-8")
    name = _keep(tmp_path, "x = 1", {"alpha/fetch": PIN, "beta/fetch": PIN})
    reason = "transport_failed:stdio_spawn_failed"
    assert _write(tmp_path, name).rows == [
        ["alpha/fetch", PIN, PIN, "unchanged", ""],
        ["beta/fetch", PIN, "not obtained", "not checked", reason],
    ]


def test_no_stored_fingerprint_is_not_checked(tmp_path, monkeypatch):
    """Fails if a listed tool with no stored fingerprint reads as unchanged."""
    _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, CODE, reviewed=False)
    assert _write(tmp_path, name).rows == [
        ["alpha/fetch", "not recorded", PIN, "not checked", "no stored fingerprint"]
    ]


@pytest.mark.parametrize("kind", ["operator", "agent"])
def test_approval_names_the_key_kind(tmp_path, monkeypatch, kind):
    """Fails if an accepted approval is not shown as exactly its own key's kind."""
    _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, CODE, reviewed=False)
    approvals = dict(zip(("operator", "agent"), _keys(tmp_path, name), strict=True))
    assert _promote(tmp_path, name, approvals[kind]) == 0
    assert _write(tmp_path, name).text["approval"] == f"approved ({kind} key)"


def test_missing_or_no_longer_valid_approval(tmp_path, monkeypatch):
    """Fails if a program with no approval, or one signed by a replaced key, reads approved."""
    _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, CODE, reviewed=False)
    operator, _ = _keys(tmp_path, name)
    page = _write(tmp_path, name, "missing.html")
    assert page.text["approval"] == "not approved: approval_missing"
    assert _promote(tmp_path, name, operator) == 0
    entry = kept_programs.load(_root(tmp_path), name, VERSION)
    _, other_key = signed_approval(entry, tmp_path / "other")
    trust_public_key(other_key)
    page = _write(tmp_path, name, "replaced.html")
    assert page.text["approval"] == "not approved: signature_invalid"


def test_reads_no_execution_record(tmp_path, stubs, monkeypatch):
    """Fails if the command reads a record file or the page shows a run count."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("an execution record was read")

    monkeypatch.setattr(record, "read", refuse)
    monkeypatch.setattr(record, "read_skipping_damaged", refuse)
    monkeypatch.setattr(kept_program_view, "count_runs", refuse)
    source = _write(tmp_path).source
    for label in ("runs:", "record_files_read", "runs_coverage"):
        assert label not in source


def test_unknown_program_writes_nothing(tmp_path, capsys):
    """Fails if an unknown program exits 0, is not named on stderr or leaves a file."""
    name = "kept.get_" + "0" * 64
    assert _invoke(_argv(tmp_path / "page.html", name)) != 0
    err = capsys.readouterr().err
    assert "kept_not_found" in err
    assert name in err
    assert list(tmp_path.iterdir()) == []


def test_refused_output_paths(tmp_path, stubs, monkeypatch, capsys):
    """Fails if an existing file is overwritten or a page is written inside the repository."""
    out = tmp_path / "page.html"
    out.write_bytes(b"existing page")
    assert _invoke(_argv(out)) == 2
    assert "output_exists" in capsys.readouterr().err
    assert out.read_bytes() == b"existing page"
    # A stand-in repository root, so a failure here writes nothing into the real one.
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(cs_task_replay, "_REPO_ROOT", repo.resolve())
    assert _invoke(_argv(repo / "page.html")) == 2
    assert "output_inside_repository" in capsys.readouterr().err
    assert list(repo.iterdir()) == []


def test_control_characters_are_shown_escaped(tmp_path, monkeypatch):
    """Fails if a character that acts on or hides text reaches the page as itself."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    # Built with chr: ruff PLE2502 refuses the bidirectional character as a literal.
    escape, override = chr(27), chr(0x202E)
    code = f"x = '{escape}[2J{override}'\n"
    page = _write(tmp_path, _keep(tmp_path, code, {"alpha/fetch": None}))
    assert escape not in page.source
    assert override not in page.source
    assert "\\u001b[2J\\u202e" in page.text["code"]
    assert json.loads(page.text["code"]) == code
