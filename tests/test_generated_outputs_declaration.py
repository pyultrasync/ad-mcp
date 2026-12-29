"""The root generated_outputs.json declares the A2A v1.0.1 spec fixtures as one set."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

A2A_V1_0_1_FIXTURES = frozenset(
    {
        "tests/fixtures/a2a/v1.0.1/README.md",
        "tests/fixtures/a2a/v1.0.1/a2a.proto",
        "tests/fixtures/a2a/v1.0.1/adr-001-protojson-serialization.md",
        "tests/fixtures/a2a/v1.0.1/agent-card.json",
        "tests/fixtures/a2a/v1.0.1/jsonrpc-error-task-not-found.json",
        "tests/fixtures/a2a/v1.0.1/jsonrpc-get-task-request.json",
        "tests/fixtures/a2a/v1.0.1/jsonrpc-send-message-request.template.txt",
        "tests/fixtures/a2a/v1.0.1/jsonrpc-send-message-response.template.txt",
        "tests/fixtures/a2a/v1.0.1/manifest.json",
        "tests/fixtures/a2a/v1.0.1/rest-send-message-request.json",
        "tests/fixtures/a2a/v1.0.1/rest-send-message-response-completed.json",
        "tests/fixtures/a2a/v1.0.1/specification-excerpt-capabilities-and-version.md",
        "tests/fixtures/a2a/v1.0.1/specification-excerpt-methods-and-errors.md",
    }
)


def _load():
    return json.loads((ROOT / "generated_outputs.json").read_text(encoding="utf-8"))


def test_declaration_has_schema_version_1_and_one_set():
    data = _load()
    assert set(data) == {"schema_version", "sets"}
    assert data["schema_version"] == 1
    assert isinstance(data["sets"], dict)
    assert list(data["sets"]) == ["a2a_spec_v1_0_1"]


def test_a2a_set_members_are_exactly_the_thirteen_fixture_paths():
    members = _load()["sets"]["a2a_spec_v1_0_1"]
    assert len(members) == len(set(members)) == 13
    assert set(members) == A2A_V1_0_1_FIXTURES
