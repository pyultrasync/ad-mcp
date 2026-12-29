"""The settings template must parse the way a person reads it.

python-dotenv reads `KEY=  # comment` as the comment text, so an empty key with a trailing
comment becomes a bogus value. Comments for empty keys therefore sit on their own line.
"""

from pathlib import Path

from dotenv import dotenv_values

from ad_mcp.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]


def test_template_parses_with_the_expected_keys_and_values():
    """Fails if a key is added, removed or given a non-empty default without this test changing."""
    values = dotenv_values(ROOT / ".env.example")
    assert values == {
        "AD_MCP_RECORD_PATH": "",
        "AD_MCP_PROVENANCE_DIR": "",
        "AD_MCP_RECORD_RETENTION_DAYS": "",
    }


def test_template_values_match_the_code_defaults():
    """Fails if settings.load_settings stops defaulting to the empty string."""
    values = dict(dotenv_values(ROOT / ".env.example"))
    default = load_settings({})
    assert values["AD_MCP_RECORD_PATH"] == default.record_path
    assert values["AD_MCP_PROVENANCE_DIR"] == default.provenance_dir
    assert default.container_executor is False
    assert default.monty_executor is False
    assert default.a2a_face is False
    assert values["AD_MCP_RECORD_RETENTION_DAYS"] == ""
    assert default.record_retention_days is None


def test_the_container_executor_opt_in_is_present_and_commented_out():
    """Fails if the opt-in line is dropped from the template, or becomes a live key that
    a copied .env would set."""
    lines = (ROOT / ".env.example").read_text().splitlines()
    assert "# AD_MCP_CONTAINER_EXECUTOR=" in lines
    assert "AD_MCP_CONTAINER_EXECUTOR" not in dotenv_values(ROOT / ".env.example")


def test_the_monty_executor_opt_in_is_present_and_commented_out():
    """Fails if the Monty opt-in line is dropped from the template, or becomes a live key
    that a copied .env would set."""
    lines = (ROOT / ".env.example").read_text().splitlines()
    assert "# AD_MCP_MONTY_EXECUTOR=" in lines
    assert "AD_MCP_MONTY_EXECUTOR" not in dotenv_values(ROOT / ".env.example")


def test_the_a2a_face_opt_in_is_present_and_commented_out():
    """Fails if the A2A face opt-in line is dropped from the template, or becomes a live key
    that a copied .env would set."""
    lines = (ROOT / ".env.example").read_text().splitlines()
    assert "# AD_MCP_A2A_FACE=" in lines
    assert "AD_MCP_A2A_FACE" not in dotenv_values(ROOT / ".env.example")


def test_the_capture_file_opt_in_is_present_and_commented_out():
    """Fails if the capture opt-in line is dropped or becomes a live key."""
    lines = (ROOT / ".env.example").read_text().splitlines()
    assert "# AD_MCP_CAPTURE_FILE=" in lines
    assert "AD_MCP_CAPTURE_FILE" not in dotenv_values(ROOT / ".env.example")
    assert load_settings({}).capture_file == ""


def test_the_local_settings_file_is_ignored_by_git():
    """Fails if .env is removed from .gitignore, which would risk committing real settings."""
    assert ".env" in (ROOT / ".gitignore").read_text().split()
