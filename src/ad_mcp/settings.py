"""Settings read from the process environment, mirroring ``.env.example``."""

from __future__ import annotations

import os
from dataclasses import dataclass

RETIRED_SETTINGS = ("AD_MCP_MONTY_DATA_FLOW_CHECK", "AD_MCP_DATA_FLOW_EXIT_CHECK")


class RetiredSettingError(ValueError):
    """A retired setting name is set to a non-blank value; ``name`` is that name."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"{name} is retired; set AD_MCP_DATA_FLOW_CHECK instead")


@dataclass(frozen=True)
class Settings:
    record_path: str
    provenance_dir: str
    container_executor: bool
    monty_executor: bool
    monty_runs_generated_unreviewed: bool
    tool_listing_record_path: str
    a2a_face: bool = False
    return_size_limit_bytes: int | None = None
    writes_enabled: bool = False
    data_flow_check: bool = False
    record_retention_days: int | None = None
    tool_pin_path: str = ""
    capture_file: str = ""


def load_settings(env: dict[str, str] | None = None) -> Settings:
    """Read settings from ``env`` (default: ``os.environ``).

    Both path settings default to the empty string, matching ``.env.example``:
    neither is wired to a default value of its own. A whitespace-only value
    (for example a stray space left in a deployed ``.env``) is treated the
    same as unset, rather than being used as a literal path later.
    ``AD_MCP_CONTAINER_EXECUTOR`` is on only when it is exactly ``"1"``; any
    other value, or the variable being unset, is off.
    ``AD_MCP_MONTY_EXECUTOR`` follows the same rule.
    ``AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED`` follows the same rule; it has an effect only while the Monty executor is selected.
    ``AD_MCP_TOOL_LISTING_RECORD_PATH`` names the tool-listing record outside the repository; unset or whitespace-only is off.
    ``AD_MCP_TOOL_PIN_PATH`` names the per-upstream tool pin file outside the repository; unset or whitespace-only is off; it has an effect only on ``ad-mcp run-operation`` and ``ad-mcp repin-tools``.
    ``AD_MCP_CAPTURE_FILE`` names the upstream call capture file outside the repository; unset or whitespace-only is off; read by every upstream session (``upstream_capture.capture_path``).
    ``AD_MCP_A2A_FACE`` follows the same on-only-when-exactly-1 rule; it has an effect only on ``ad-mcp serve-a2a``.
    ``AD_MCP_RETURN_SIZE_LIMIT_BYTES`` is a whole number of bytes above 0; unset, blank or any other value is off (None).
    ``AD_MCP_WRITES_ENABLED`` follows the on-only-when-exactly-1 rule; while off, the gateway refuses every call to a catalog tool whose effect class is not read_only (`gateway.pep_write_setting`).
    ``AD_MCP_DATA_FLOW_CHECK`` follows the on-only-when-exactly-1 rule; it has an effect only on the runner (Monty: admits fully declared multi-account results and checks all seven exits; other executors: the tool-name, tool-argument and return-value exits only, foreign results withheld as when off).
    ``RETIRED_SETTINGS`` set to a non-blank value raise ``RetiredSettingError`` naming the retired name and AD_MCP_DATA_FLOW_CHECK.
    ``AD_MCP_RECORD_RETENTION_DAYS`` is a whole number of days above 0; unset, blank, 0, negative or any other value is None (no retention period, nothing selected); it has an effect only on ``ad-mcp erase-records --past-retention``.
    """
    source = env if env is not None else os.environ
    for name in RETIRED_SETTINGS:
        if source.get(name, "").strip():
            raise RetiredSettingError(name)
    raw_limit = source.get("AD_MCP_RETURN_SIZE_LIMIT_BYTES", "").strip()
    raw_retention = source.get("AD_MCP_RECORD_RETENTION_DAYS", "").strip()
    return Settings(
        record_path=source.get("AD_MCP_RECORD_PATH", "").strip(),
        provenance_dir=source.get("AD_MCP_PROVENANCE_DIR", "").strip(),
        container_executor=source.get("AD_MCP_CONTAINER_EXECUTOR", "").strip() == "1",
        monty_executor=source.get("AD_MCP_MONTY_EXECUTOR", "").strip() == "1",
        monty_runs_generated_unreviewed=source.get(
            "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", ""
        ).strip()
        == "1",
        tool_listing_record_path=source.get("AD_MCP_TOOL_LISTING_RECORD_PATH", "").strip(),
        a2a_face=source.get("AD_MCP_A2A_FACE", "").strip() == "1",
        return_size_limit_bytes=int(raw_limit)
        if raw_limit.isascii() and raw_limit.isdigit() and int(raw_limit) > 0
        else None,
        writes_enabled=source.get("AD_MCP_WRITES_ENABLED", "").strip() == "1",
        data_flow_check=source.get("AD_MCP_DATA_FLOW_CHECK", "").strip() == "1",
        record_retention_days=int(raw_retention)
        if raw_retention.isascii() and raw_retention.isdigit() and int(raw_retention) > 0
        else None,
        tool_pin_path=source.get("AD_MCP_TOOL_PIN_PATH", "").strip(),
        capture_file=source.get("AD_MCP_CAPTURE_FILE", "").strip(),
    )
