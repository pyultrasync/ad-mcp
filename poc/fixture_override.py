"""Point the synthetic ledger tools at another fixture file, for POC runs only.

When POC_FIXTURE names a file, the tools read it instead of the packaged fixture. The tool
schemas and their pinned hashes are unchanged; only the data behind them differs. Unset, this
does nothing, so the 2026-10-24 run reproduces unchanged.
"""

from __future__ import annotations

import os
from pathlib import Path

from ad_mcp import synthetic_tools


def apply() -> None:
    path = os.environ.get("POC_FIXTURE", "")
    if path:
        synthetic_tools._FIXTURE_PATH = Path(path)
