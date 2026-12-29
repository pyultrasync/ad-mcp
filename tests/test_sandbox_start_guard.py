"""Every place that can start a sandbox passes the model-code guard first, or is exempt by name.

A static check over source text only: no scanned module is imported, nothing runs. A site is
an AST node: the attribute ``run`` on a name ``monty_executor``, ``executor`` or
``container_executor``; an import of ``run`` from one of those modules; or any import of
``pydantic_monty``. Each site must be in GUARDED (its guard function calls
``refuse_model_code_run`` before the start call) or in EXEMPT (with the reason); a site in
neither, or a table entry with no site, fails.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNED_DIRS = ("src/ad_mcp", "poc", "scripts")

_EXECUTOR_NAMES = frozenset({"monty_executor", "executor", "container_executor"})
_EXECUTOR_MODULES = frozenset(
    {"ad_mcp.monty_executor", "ad_mcp.executor", "ad_mcp.container_executor"}
)
_SANDBOX_MODULE = "pydantic_monty"
_GUARD = "refuse_model_code_run"

# site -> (guard file, guard function, name of the start call inside the guard function)
GUARDED = {
    ("src/ad_mcp/runner.py", "_select_executor"): (
        "src/ad_mcp/runner.py",
        "run_task",
        "_select_executor",
    ),
    ("poc/harness.py", "execute_b"): ("poc/harness.py", "execute_b", "run"),
    ("poc/scale_harness.py", "execute_b_args"): (
        "poc/scale_harness.py",
        "execute_b_args",
        "run",
    ),
}

EXEMPT = {
    ("src/ad_mcp/contract.py", "_check_one_example"): (
        "validate_behaviour builds its own Gateway with no external, discovered_sessions or "
        "tool_backend"
    ),
    ("scripts/monty_escape_attempts.py", "main"): (
        "runs only the script's own fixed attempt bodies, taking no operation or code input, "
        "against its invented in-process tool; builds no Gateway and opens no upstream"
    ),
}


def _is_site(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute):
        return (
            node.attr == "run"
            and isinstance(node.value, ast.Name)
            and node.value.id in _EXECUTOR_NAMES
        )
    if isinstance(node, ast.ImportFrom):
        if node.module == _SANDBOX_MODULE:
            return True
        if node.module in _EXECUTOR_MODULES and any(a.name == "run" for a in node.names):
            return True
        return any(a.name == _SANDBOX_MODULE for a in node.names)
    if isinstance(node, ast.Import):
        return any(a.name == _SANDBOX_MODULE for a in node.names)
    return False


def find_sites(sources: dict[str, str]) -> set[tuple[str, str]]:
    """(relpath, enclosing top-level def name or '<module>') for every sandbox-start site."""
    sites: set[tuple[str, str]] = set()
    for relpath, text in sources.items():
        tree = ast.parse(text)
        for top in tree.body:
            owner = (
                top.name
                if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                else "<module>"
            )
            for node in ast.walk(top):
                if _is_site(node):
                    sites.add((relpath, owner))
    return sites


def _top_level_function(tree: ast.Module, name: str) -> ast.AST | None:
    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and top.name == name:
            return top
    return None


def _call_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _guard_precedes_start(function: ast.AST, start_name: str) -> bool:
    calls = [n for n in ast.walk(function) if isinstance(n, ast.Call)]
    starts = [c.lineno for c in calls if _call_name(c) == start_name]
    guards = [
        c.lineno
        for c in calls
        if isinstance(c.func, ast.Attribute) and c.func.attr == _GUARD
    ]
    return bool(starts) and bool(guards) and min(guards) < min(starts)


def find_violations(sources: dict[str, str]) -> list[str]:
    """One message per site that is neither guarded nor exempt, or whose guard is missing."""
    violations: list[str] = []
    for site in sorted(find_sites(sources)):
        path, func = site
        if site in EXEMPT:
            continue
        if site not in GUARDED:
            violations.append(f"unguarded: {path}::{func}")
            continue
        guard_path, guard_func, start_name = GUARDED[site]
        text = sources.get(guard_path)
        function = (
            _top_level_function(ast.parse(text), guard_func) if text is not None else None
        )
        if function is None or not _guard_precedes_start(function, start_name):
            violations.append(f"guard missing: {path}::{func}")
    return violations


def _repository_sources() -> dict[str, str]:
    sources: dict[str, str] = {}
    for folder in SCANNED_DIRS:
        for path in sorted((ROOT / folder).rglob("*.py")):
            sources[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")
    return sources


def test_repository_sites_all_guarded():
    """Fails if a sandbox start is unguarded, or a table entry names a site that is gone."""
    sources = _repository_sources()
    assert find_violations(sources) == []
    assert find_sites(sources) == set(GUARDED) | set(EXEMPT)


def test_contract_exemption_holds():
    """Fails if validate_behaviour's own Gateway can be joined to an upstream."""
    tree = ast.parse((ROOT / "src/ad_mcp/contract.py").read_text(encoding="utf-8"))
    function = _top_level_function(tree, "validate_behaviour")
    assert function is not None
    gateways = [
        n for n in ast.walk(function) if isinstance(n, ast.Call) and _call_name(n) == "Gateway"
    ]
    assert len(gateways) == 1
    keywords = {k.arg for k in gateways[0].keywords}
    assert not keywords & {"external", "discovered_sessions", "tool_backend"}
    assert all(k.arg is not None for k in gateways[0].keywords)


def test_check_bites_on_unguarded_entry():
    """Fails if a new direct sandbox start goes unnoticed."""
    sources = {
        "poc/new_entry.py": (
            "from ad_mcp import monty_executor\n"
            "def start(code, gw, cap):\n"
            '    return monty_executor.run(code, "run", {}, None, 1.0)\n'
        )
    }
    assert find_violations(sources) == ["unguarded: poc/new_entry.py::start"]


def test_check_bites_on_missing_guard_call():
    """Fails if removing the guard call from a guarded path goes unnoticed."""
    text = (ROOT / "poc/harness.py").read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    kept = [line for line in lines if _GUARD not in line]
    assert len(kept) == len(lines) - 1
    # The guard's result is no longer bound; keep the source valid.
    stripped = "".join(kept).replace("    if refused is not None:", "    if False:")
    violations = find_violations({"poc/harness.py": stripped})
    assert "guard missing: poc/harness.py::execute_b" in violations


def test_old_claim_gone():
    """Fails if a doc still says no code checks the synthetic-only limit."""
    for name in ("docs/SETUP.md",):
        raw = (ROOT / name).read_text(encoding="utf-8")
        text = " ".join(raw.split())
        assert "no code checks" not in text, name
        assert "not a code check" not in text, name
        assert "model_code_upstream_joined" in text, name
        assert "assumed invented" in text, name
