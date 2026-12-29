"""Hermetic checks of the multi-credential echo check, ``external_admission.credentials_in``.

All secrets are synthetic. The gateway check reuses the in-process stub of
tests/test_external_admission.py; no socket and no subprocess.
"""

import json

import pytest
import test_external_admission as base

from ad_mcp import external_admission
from ad_mcp.external_config import Secret
from ad_mcp.gateway import Refused

_A = "planted-multi-a-1f2e"
_B = "planted-multi-b-3c4d"
_C = "planted-multi-c-5a6b"


def _creds() -> tuple[Secret, ...]:
    return (Secret(_A), Secret(_B), Secret(_C))


@pytest.mark.parametrize(
    "value",
    [{"echo": _A}, [_A, _B], f"token={_C}", json.dumps({"echo": _B})],
    ids=["dict", "list", "str", "json-str"],
)
def test_zero_credentials_never_refuse(value):
    """Fails if no credentials, or only None, refuses any value."""
    assert external_admission.credentials_in((), value) is False
    assert external_admission.credentials_in((None,), value) is False


def test_empty_credential_never_matches():
    """Fails if an empty credential matches a value."""
    assert external_admission.credential_in(Secret(""), {"x": "anything"}) is False
    assert external_admission.credentials_in((Secret(""),), "anything") is False


def test_one_credential():
    """Fails if one credential misses its echo or matches an unrelated value."""
    creds = (Secret(_A),)
    assert external_admission.credentials_in(creds, {"echo": f"token={_A}"}) is True
    assert external_admission.credentials_in(creds, {"echo": "unrelated"}) is False


@pytest.mark.parametrize("secret", [_A, _B, _C])
def test_several_credentials_any_one_refuses(secret):
    """Fails if any one of several credentials is missed, or an unrelated value matches."""
    assert external_admission.credentials_in(_creds(), {"echo": f"x={secret};"}) is True
    assert external_admission.credentials_in(_creds(), {"echo": "none here"}) is False
    assert external_admission.credentials_in((None, Secret(_B)), {"echo": _B}) is True


def test_plain_error_text():
    """Fails if a credential in a plain error-text string is missed, or clean text matches."""
    echoed = f"upstream error: bad token {_B}"
    assert external_admission.credentials_in(_creds(), echoed) is True
    assert external_admission.credentials_in(_creds(), "upstream error: bad token") is False


def test_gateway_refusal_carries_no_credential(tmp_path):
    """Fails if an echoed credential is not refused, or the refusal or record carries it."""
    with base._external(tmp_path) as (stub, gateway, record_path):
        stub.call_result = base._structured({"echo": f"token={base._SECRET}"})
        with pytest.raises(Refused) as caught:
            gateway.call(base._capability(), "external/lookup", {"key": "k"})
    assert caught.value.reason == external_admission.RESULT_CONTAINS_CREDENTIAL
    assert base._SECRET not in str(caught.value)
    assert base._SECRET not in record_path.read_text()
