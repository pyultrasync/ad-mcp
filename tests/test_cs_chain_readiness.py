"""The chain arm's readiness decision, ``cs_chain_arm.off_required_settings``, pinned on
its own: empty means ready, otherwise the off settings' env names in ``REQUIRED_SETTINGS``
order. Hermetic: no network, record file, model or subprocess."""

import dataclasses

import pytest

from ad_mcp import cs_chain_arm
from ad_mcp.settings import Settings, load_settings

ON = {
    "AD_MCP_MONTY_EXECUTOR": "1",
    "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED": "1",
    "AD_MCP_DATA_FLOW_CHECK": "1",
}


def test_all_on_is_ready():
    assert cs_chain_arm.off_required_settings(load_settings(ON)) == ()


@pytest.mark.parametrize("key", list(ON))
def test_single_off_names_exactly_it(key):
    env = {k: v for k, v in ON.items() if k != key}
    assert cs_chain_arm.off_required_settings(load_settings(env)) == (key,)


def test_all_off_names_all_in_order():
    result = cs_chain_arm.off_required_settings(load_settings({}))
    assert result == tuple(env for _, env in cs_chain_arm.REQUIRED_SETTINGS)
    assert result == (
        "AD_MCP_MONTY_EXECUTOR",
        "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
        "AD_MCP_DATA_FLOW_CHECK",
    )


def test_reads_only_given_settings(monkeypatch):
    for key in ON:
        monkeypatch.setenv(key, "1")
    assert cs_chain_arm.off_required_settings(load_settings({})) == tuple(ON)
    for key in ON:
        monkeypatch.delenv(key)
    assert cs_chain_arm.off_required_settings(load_settings(ON)) == ()


def test_settings_not_modified():
    for s in (load_settings(ON), load_settings({})):
        copy = dataclasses.replace(s)
        cs_chain_arm.off_required_settings(s)
        assert s == copy


def test_required_fields_exist_on_settings():
    required = {f for f, _ in cs_chain_arm.REQUIRED_SETTINGS}
    assert required <= {f.name for f in dataclasses.fields(Settings)}
