"""Summarize a POC run directory's rows.jsonl into a markdown table (stdout)."""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("usage: python poc/summarize.py RUN_DIR")
    rows = [json.loads(line) for line in (Path(sys.argv[1]) / "rows.jsonl").open()]
    print(
        "| task | cond | correct | model turns | tool calls | input tok | output tok "
        "| cost USD | wall ms | API ms | sandbox exec ms |"
    )
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    groups = sorted({(r["task"], r["condition"]) for r in rows})
    for label, keys in [
        *[(f"{t} | {c}", [(t, c)]) for t, c in groups],
        *[(f"**all** | {c}", [g for g in groups if g[1] == c]) for c in "AB"],
    ]:
        sel = [r for r in rows if (r["task"], r["condition"]) in keys]

        def mean(field, sel=sel):
            return statistics.mean(r.get(field, 0) for r in sel)

        print(
            f"| {label} | {sum(r['correct'] for r in sel)}/{len(sel)} | {mean('turns'):.1f} "
            f"| {mean('tool_calls'):.1f} | {mean('input_tokens'):.0f} "
            f"| {mean('output_tokens'):.0f} | {mean('cost_usd'):.4f} | {mean('wall_ms'):.0f} "
            f"| {mean('api_ms'):.0f} | {mean('exec_ms'):.0f} |"
        )
    for c in "AB":
        sel = [r for r in rows if r["condition"] == c]
        walls = sorted(r["wall_ms"] for r in sel)
        print(
            f"\n{c}: runs={len(sel)} total_cost_usd={sum(r['cost_usd'] for r in sel):.4f} "
            f"retries={sum(r['attempts'] - 1 for r in sel)} "
            f"harness_errors={sum(len(r['errors']) for r in sel)} "
            f"refusals={sum(r['refusals'] for r in sel)} "
            f"tool_errors={sum(r['tool_errors'] for r in sel)} "
            f"wall_ms_median={statistics.median(walls):.0f} wall_ms_max={walls[-1]:.0f}"
        )


if __name__ == "__main__":
    main()
