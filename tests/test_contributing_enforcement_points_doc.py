"""Each enforcement-point function that CONTRIBUTING.md names exists in the code and is callable."""

import importlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BULLET_HEAD = "- **A real policy decision point.**"
_DOTTED = re.compile(r"`([a-z_][a-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)`")
_PEP = re.compile(r"`gateway\.(pep_[a-z0-9_]+)`")
EXPECTED = {
    "gateway.pep_execute",
    "gateway.pep_tool_call",
    "gateway.pep_write_setting",
    "gateway.pep_account_binding",
    "gateway.pep_record_ownership",
    "gateway.pep_response_attribution",
    "store._visible_to",
    "promotion.promote",
}


def _contributing() -> str:
    return (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")


def enforcement_bullet(text: str) -> str:
    assert text.count(BULLET_HEAD) == 1
    return text.split(BULLET_HEAD, 1)[1].split("\n- **", 1)[0]


def named_functions(text: str) -> list[str]:
    dotted = {f"{m}.{n}" for m, n in _DOTTED.findall(enforcement_bullet(text))}
    peps = {f"gateway.{n}" for n in _PEP.findall(text)}
    return sorted(dotted | peps)


def unresolved(names: list[str]) -> list[str]:
    missing = []
    for dotted in names:
        module_name, name = dotted.split(".", 1)
        try:
            module = importlib.import_module(f"ad_mcp.{module_name}")
        except ImportError:
            missing.append(dotted)
            continue
        obj = getattr(module, name, None)
        if obj is None or not callable(obj):
            missing.append(dotted)
    return missing


def test_every_named_enforcement_function_exists():
    """Fails if CONTRIBUTING.md names an enforcement function the code does not define."""
    names = named_functions(_contributing())
    assert names
    assert unresolved(names) == []


def test_named_set_is_exact():
    """Fails if CONTRIBUTING.md names more or fewer enforcement functions than the pinned set."""
    assert set(named_functions(_contributing())) == EXPECTED


def test_fixed_allow_claim_gone():
    """Fails if CONTRIBUTING.md again says every decision is a fixed allow."""
    flat = " ".join(_contributing().split())
    assert "every decision in this milestone is a fixed allow" not in flat


def test_missing_function_is_caught():
    """Fails if a named function that does not exist would go unnoticed."""
    text = f"{BULLET_HEAD} PEP-1 is `gateway.pep_ingress`.\n- **Next.**"
    assert unresolved(named_functions(text)) == ["gateway.pep_ingress"]


def test_non_callable_and_unknown_module_caught():
    """Fails if a non-callable name or an unknown module would go unnoticed."""
    text = f"{BULLET_HEAD} `gateway.WITHHELD_REASON` and `nomodule.check`.\n- **Next.**"
    assert unresolved(named_functions(text)) == ["gateway.WITHHELD_REASON", "nomodule.check"]


def test_pep_name_outside_bullet_is_checked():
    """Fails if a missing `gateway.pep_*` name outside the bullet would go unnoticed."""
    text = f"{BULLET_HEAD} `gateway.pep_execute`.\n- **Next.** `gateway.pep_missing`."
    assert unresolved(named_functions(text)) == ["gateway.pep_missing"]
