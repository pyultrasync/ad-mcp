"""The schema's kind enum must equal EXPERIMENT.md section 6's table, so the two
documents of record (the prose table and the machine-readable schema) cannot drift
apart from each other without one of them visibly failing.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPERIMENT = (
    ROOT / "docs" / "2026-10-22_stage-0-experiment-definition" / "EXPERIMENT.md"
).read_text()
EVENT_SCHEMA = json.loads((ROOT / "src" / "ad_mcp" / "schemas" / "event.schema.json").read_text())


def _section_6_kinds() -> list[str]:
    """Pull every `` `kind` `` named in the first column of section 6's table."""
    block = EXPERIMENT.split("## 6. Counting rules", 1)[1].split("## 7.", 1)[0]
    return re.findall(r"^\|\s*`([a-z_]+)`\s*\|", block, re.MULTILINE)


def test_schema_kind_enum_equals_experiment_section_6_table():
    """Fails if event.schema.json's kind enum and EXPERIMENT.md section 6 drift apart."""
    documented_kinds = _section_6_kinds()
    assert documented_kinds, "could not find any kind row in EXPERIMENT.md section 6"
    assert set(EVENT_SCHEMA["properties"]["kind"]["enum"]) == set(documented_kinds)
