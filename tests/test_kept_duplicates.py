"""Tests for the read-only `list-duplicate-kept-programs` report over the kept store."""

from __future__ import annotations

from pathlib import Path

from test_kept_programs import _fetch_code, _invoke, _root

from ad_mcp import contract, kept_duplicates, kept_programs

_COMMAND = ["list-duplicate-kept-programs"]
_NO_GROUP = "no likely duplicate kept programs found"


def _keep(tmp_path: Path, n: int, called: list[str], need: str | None) -> str:
    code = _fetch_code(n)
    sha = contract.code_sha256(code)
    operation = {"trust_tier": "generated_unreviewed", "code": code, "code_sha256": sha}
    kept_programs.keep(_root(tmp_path), operation, called, need)
    return kept_programs.kept_name(sha)


def _snapshot(tmp_path: Path) -> dict[str, tuple[bytes, int, int]]:
    home = tmp_path / "home"
    return {
        str(path.relative_to(home)): (
            path.read_bytes(),
            path.stat().st_mode,
            path.stat().st_mtime_ns,
        )
        for path in home.rglob("*")
        if path.is_file()
    }


def _assert_two_read_and_not_grouped(out: str) -> None:
    lines = out.splitlines()
    assert lines[0] == _NO_GROUP
    assert "programs_read: 2" in lines
    assert "programs_left_out: 0 (no stated need or no recorded tool call)" in lines
    assert "group: " not in out
    assert "program: " not in out


def test_true_pair_is_printed_in_full(tmp_path, capsys):
    """Fails if a pair differing only in tool order, letter case and whitespace is not reported
    exactly."""
    first = _keep(tmp_path, 1, ["beta/list", "alpha/fetch", "beta/list"], "Fetch  the Number")
    second = _keep(tmp_path, 2, ["alpha/fetch", "beta/list"], " fetch the\n\tnumber ")
    low, high = sorted([first, second])
    assert _invoke(_COMMAND) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "group: 1 of 1\n"
        'need: "fetch the number"\n'
        "tool: alpha/fetch\n"
        "tool: beta/list\n"
        f"program: {low} {kept_programs.VERSION}\n"
        f"program: {high} {kept_programs.VERSION}\n"
        "\n"
        "programs_read: 2\n"
        "programs_left_out: 0 (no stated need or no recorded tool call)\n"
        "files_left_out: 0 (could not be read or checked)\n"
        "note: a suggestion only; compare the programs before retiring one; "
        "nothing was changed\n"
    )
    assert captured.err == ""


def test_different_tool_sets_are_not_grouped(tmp_path, capsys):
    """Fails if programs with the same need but different tool sets are grouped."""
    _keep(tmp_path, 1, ["alpha/fetch"], "fetch the number")
    _keep(tmp_path, 2, ["alpha/fetch", "alpha/list"], "fetch the number")
    assert _invoke(_COMMAND) == 0
    _assert_two_read_and_not_grouped(capsys.readouterr().out)


def test_same_tool_name_on_two_upstreams_is_not_grouped(tmp_path, capsys):
    """Fails if tools with the same name on different upstreams count as the same tool."""
    _keep(tmp_path, 1, ["alpha/fetch"], "fetch the number")
    _keep(tmp_path, 2, ["beta/fetch"], "fetch the number")
    assert _invoke(_COMMAND) == 0
    _assert_two_read_and_not_grouped(capsys.readouterr().out)


def test_different_needs_are_not_grouped(tmp_path, capsys):
    """Fails if programs with the same tools but different needs are grouped."""
    _keep(tmp_path, 1, ["alpha/fetch"], "fetch the number")
    _keep(tmp_path, 2, ["alpha/fetch"], "fetch the total")
    assert _invoke(_COMMAND) == 0
    _assert_two_read_and_not_grouped(capsys.readouterr().out)


def test_missing_need_or_tools_is_left_out_and_counted(tmp_path, capsys):
    """Fails if a missing need, a blank need or an empty tool list is taken as a match."""
    _keep(tmp_path, 1, ["alpha/fetch"], None)
    _keep(tmp_path, 2, ["alpha/fetch"], None)
    _keep(tmp_path, 3, ["alpha/fetch"], " \t\n")
    _keep(tmp_path, 4, ["alpha/fetch"], " \t\n")
    _keep(tmp_path, 5, [], "fetch the number")
    _keep(tmp_path, 6, [], "fetch the number")
    assert _invoke(_COMMAND) == 0
    out = capsys.readouterr().out
    assert _NO_GROUP in out
    assert "group: " not in out
    assert "programs_read: 6\n" in out
    assert "programs_left_out: 6 (" in out


def test_groups_are_in_need_order_and_stable(tmp_path, capsys):
    """Fails if a single program is listed, or the groups depend on the order of the entries."""
    later = [_keep(tmp_path, n, ["alpha/fetch"], "read the total") for n in (1, 2)]
    earlier = [_keep(tmp_path, n, ["alpha/fetch"], "count the rows") for n in (3, 4)]
    single = _keep(tmp_path, 5, ["alpha/fetch"], "find the owner")
    assert _invoke(_COMMAND) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert [line for line in lines if line.startswith("group: ")] == [
        "group: 1 of 2",
        "group: 2 of 2",
    ]
    assert [line for line in lines if line.startswith("need: ")] == [
        'need: "count the rows"',
        'need: "read the total"',
    ]
    assert [line.split(" ")[1] for line in lines if line.startswith("program: ")] == [
        *sorted(earlier),
        *sorted(later),
    ]
    assert single not in out
    assert _invoke(_COMMAND) == 0
    assert capsys.readouterr().out == out

    entries = kept_programs.list_kept(_root(tmp_path))[0]
    assert len(entries) == 5
    assert kept_duplicates.find_groups(entries[::-1]) == kept_duplicates.find_groups(entries)


def test_store_is_unchanged(tmp_path, capsys):
    """Fails if a run that prints a group adds, removes or changes any file under the home."""
    _keep(tmp_path, 1, ["alpha/fetch"], "fetch the number")
    _keep(tmp_path, 2, ["alpha/fetch"], "fetch the number")
    before = _snapshot(tmp_path)
    assert len(before) >= 2
    assert _invoke(_COMMAND) == 0
    assert "group: 1 of 1\n" in capsys.readouterr().out
    assert _snapshot(tmp_path) == before


def test_missing_store_is_not_created(tmp_path, capsys):
    """Fails if a missing store is an error or is created by the report."""
    assert not _root(tmp_path).exists()
    assert _invoke(_COMMAND) == 0
    lines = capsys.readouterr().out.splitlines()
    assert _NO_GROUP in lines
    assert "programs_read: 0" in lines
    assert not _root(tmp_path).exists()


def test_damaged_file_is_reported_beside_the_group(tmp_path, capsys):
    """Fails if a damaged file hides the group, goes unreported, exits 0 or is changed."""
    _keep(tmp_path, 1, ["alpha/fetch"], "fetch the number")
    _keep(tmp_path, 2, ["alpha/fetch"], "fetch the number")
    damaged = _root(tmp_path) / "x.json"
    damaged.write_bytes(b"{not json")
    assert _invoke(_COMMAND) == 1
    captured = capsys.readouterr()
    assert "group: 1 of 1\n" in captured.out
    assert captured.out.count("program: ") == 2
    assert "files_left_out: 1 (" in captured.out
    assert (
        "ad-mcp: list-duplicate-kept-programs: bad_file: x.json: not_json"
        in captured.err.splitlines()
    )
    assert damaged.read_bytes() == b"{not json"


def test_printed_member_loads(tmp_path, capsys):
    """Fails if a printed name and version do not load the program they stand for."""
    codes = {_keep(tmp_path, n, ["alpha/fetch"], "fetch the number"): _fetch_code(n) for n in (1, 2)}
    assert _invoke(_COMMAND) == 0
    printed = [
        line.split(" ")[1:]
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("program: ")
    ]
    assert len(printed) == 2
    for name, version in printed:
        entry = kept_programs.load(_root(tmp_path), name, version)
        assert entry["name"] == name
        assert entry["operation"]["code"] == codes[name]
