"""The check of a host gateway's signed claim, and the loader of its config entry.

Hermetic: claims are made here, the clock is passed in, configs sit under tmp_path. All values
are invented.
"""

import json
import logging

import jwt
import pytest
from jwt.algorithms import HMACAlgorithm
from jwt.utils import base64url_encode

from ad_mcp.external_config import (
    CONFIG_ENV,
    ConfigError,
    NotConfigured,
    Secret,
    load_host_gateway,
    load_upstreams,
)
from ad_mcp.face_access import HostClaimRefusal, check_host_claim

# 64 bytes or more, so HS512 signs with it too and no key-length warning is raised.
SECRET = "synthetic-host-secret-7d1f-" * 3
OTHER_KEY = "synthetic-other-secret-2b8e-" * 3
AUDIENCE = "synthetic-face-marker"
# Padded, mixed case and not ASCII: it must come back unchanged.
SUBJECT = " Synthetic-Caller-Ünit-7 "
ISSUER = "synthetic-issuer-marker"
# Long past on the machine clock, so a check that read that clock would refuse every claim.
NOW = 1_000_000
EXP = NOW + 60
FAR_FUTURE = 4_000_000_000
ABSENT = object()


def _claim(key=SECRET, algorithm="HS256", **changes):
    fields = {"aud": AUDIENCE, "exp": EXP, "sub": SUBJECT, "iss": ISSUER, **changes}
    kept = {name: value for name, value in fields.items() if value is not ABSENT}
    return jwt.encode(kept, key, algorithm=algorithm)


def _signed(header, payload):
    """Raw header and payload bytes under a correct HS256 signature."""
    signing_input = base64url_encode(header) + b"." + base64url_encode(payload)
    signature = HMACAlgorithm(HMACAlgorithm.SHA256).sign(signing_input, SECRET.encode())
    return (signing_input + b"." + base64url_encode(signature)).decode()


def _altered_signature():
    head, _, signature = _claim().rpartition(".")
    return f"{head}.{'B' if signature[0] == 'A' else 'A'}{signature[1:]}"


def _check(claim, now=NOW):
    return check_host_claim(claim, Secret(SECRET), AUDIENCE, now)


_HS256_HEADER = b'{"alg":"HS256","typ":"JWT"}'
_FIELDS = json.dumps({"aud": AUDIENCE, "exp": EXP, "sub": SUBJECT}).encode()

# name -> (claim, now, reason)
REFUSED = {
    "none": (None, NOW, HostClaimRefusal.MISSING),
    "empty": ("", NOW, HostClaimRefusal.MISSING),
    "exp_past": (_claim(exp=NOW - 1), NOW, HostClaimRefusal.EXPIRED),
    "exp_absent": (_claim(exp=ABSENT), NOW, HostClaimRefusal.EXPIRED),
    "exp_str": (_claim(exp=str(EXP)), NOW, HostClaimRefusal.EXPIRED),
    "exp_float": (_claim(exp=float(EXP)), NOW, HostClaimRefusal.EXPIRED),
    # True counts as 1, so at 0 only its type refuses it.
    "exp_bool": (_claim(exp=True), 0, HostClaimRefusal.EXPIRED),
    "aud_other": (_claim(aud=f"{AUDIENCE}-other"), NOW, HostClaimRefusal.OTHER_AUDIENCE),
    "aud_absent": (_claim(aud=ABSENT), NOW, HostClaimRefusal.OTHER_AUDIENCE),
    "aud_list": (_claim(aud=[AUDIENCE]), NOW, HostClaimRefusal.OTHER_AUDIENCE),
    "sub_empty": (_claim(sub=""), NOW, HostClaimRefusal.EMPTY_SUBJECT),
    "sub_absent": (_claim(sub=ABSENT), NOW, HostClaimRefusal.EMPTY_SUBJECT),
    "sub_int": (_claim(sub=7), NOW, HostClaimRefusal.EMPTY_SUBJECT),
    "sub_local": (_claim(sub="local"), NOW, HostClaimRefusal.LOCAL_SUBJECT),
    "wrong_key": (_claim(OTHER_KEY), NOW, HostClaimRefusal.FORGED),
    "wrong_key_bad_exp": (_claim(OTHER_KEY, exp=1), NOW, HostClaimRefusal.FORGED),
    "wrong_key_bad_aud": (_claim(OTHER_KEY, aud="other"), NOW, HostClaimRefusal.FORGED),
    "wrong_key_bad_sub": (_claim(OTHER_KEY, sub="local"), NOW, HostClaimRefusal.FORGED),
    "alg_none": (_claim(None, "none"), NOW, HostClaimRefusal.FORGED),
    "alg_hs384": (_claim(algorithm="HS384"), NOW, HostClaimRefusal.FORGED),
    "alg_hs512": (_claim(algorithm="HS512"), NOW, HostClaimRefusal.FORGED),
    "altered_signature": (_altered_signature(), NOW, HostClaimRefusal.FORGED),
    "not_a_jwt": ("synthetic text", NOW, HostClaimRefusal.FORGED),
    "non_ascii": (f"{_claim()}é", NOW, HostClaimRefusal.FORGED),
    "header_not_object": (_signed(b"[]", _FIELDS), NOW, HostClaimRefusal.FORGED),
    "payload_not_object": (_signed(_HS256_HEADER, b"[]"), NOW, HostClaimRefusal.FORGED),
    "payload_not_json": (_signed(_HS256_HEADER, b"{synthetic"), NOW, HostClaimRefusal.FORGED),
}


def test_valid_claim_returns_the_exact_subject_twice():
    """Fails if the subject is changed, a claim works once only, or an unread field refuses it."""
    claim = _claim(nbf=FAR_FUTURE, iat=FAR_FUTURE)
    assert [_check(claim), _check(claim)] == [SUBJECT, SUBJECT]


def test_raw_signing_helper_makes_an_accepted_claim():
    """Fails if _signed signs wrongly, which would leave its forged cases proving nothing."""
    assert _check(_signed(_HS256_HEADER, _FIELDS)) == SUBJECT


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (EXP - 0.001, SUBJECT),
        (EXP, HostClaimRefusal.EXPIRED),
        (EXP + 0.001, HostClaimRefusal.EXPIRED),
        (EXP + 60, HostClaimRefusal.EXPIRED),
    ],
)
def test_expiry_has_no_allowance(now, expected):
    """Fails if a claim is accepted at or after exp, or refused just before it."""
    assert _check(_claim(), now) == expected


@pytest.mark.parametrize("name", REFUSED)
def test_refusal_reason(name):
    """Fails if a bad claim is accepted, raises, or gets another reason."""
    claim, now, reason = REFUSED[name]
    checked = _check(claim, now)
    assert checked is reason
    assert isinstance(checked, HostClaimRefusal)
    assert not isinstance(checked, str)


def test_every_reason_is_covered():
    """Fails if a reason is added or renamed without a case here."""
    # DISAGREEMENT needs two claims, so this check of one claim never returns it.
    covered = {reason for _, _, reason in REFUSED.values()}
    assert covered == set(HostClaimRefusal) - {HostClaimRefusal.DISAGREEMENT}
    assert {reason.value for reason in HostClaimRefusal} == {
        "host_claim_missing",
        "host_claim_forged",
        "host_claim_expired",
        "host_claim_other_audience",
        "host_claim_empty_subject",
        "host_claim_local_subject",
        "host_claim_disagreement",
    }


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"id": "synthetic-id-7", "sub": ABSENT}, "synthetic-id-7"),
        ({}, HostClaimRefusal.EMPTY_SUBJECT),
        ({"id": ""}, HostClaimRefusal.EMPTY_SUBJECT),
        ({"id": 7}, HostClaimRefusal.EMPTY_SUBJECT),
        ({"id": "local"}, HostClaimRefusal.LOCAL_SUBJECT),
    ],
    ids=["id_alone", "id_absent", "id_empty", "id_int", "id_local"],
)
def test_named_caller_field_is_the_only_one_read(changes, expected):
    """Fails if the named field is not read, or a bad one falls back to a valid sub."""
    claim = _claim(**changes)
    assert check_host_claim(claim, Secret(SECRET), AUDIENCE, NOW, "id") == expected


@pytest.mark.parametrize("name", REFUSED)
def test_refusal_shows_nothing_of_the_claim(name, caplog, capfd, recwarn):
    """Fails if a refusal, a log line, output or a warning holds the secret or claim text."""
    caplog.set_level(logging.DEBUG)
    claim, now, _ = REFUSED[name]
    checked = _check(claim, now)
    captured = capfd.readouterr()
    shown = "\n".join(
        [
            repr(checked),
            str(checked),
            checked.value,
            caplog.text,
            captured.out,
            captured.err,
            *(str(warning.message) for warning in recwarn),
        ]
    )
    hidden = [SECRET, OTHER_KEY, AUDIENCE, SUBJECT, SUBJECT.strip(), ISSUER]
    if claim:
        hidden += [claim, *(segment for segment in claim.split(".") if segment)]
    assert [text for text in hidden if text in shown] == []


SERVERS = {"alpha": {"transport": "stdio", "command": "synthetic-server"}}
SINGLE = {
    "endpoint": "https://synthetic.invalid/mcp",
    "tools": {"synthetic_lookup": {"read_only": True}},
    "error_marker": "SYNTHETIC_ERROR",
    "credential": {"env": "SYN_TOKEN"},
}
ENTRY = {"audience": AUDIENCE, "secret": {"env": "SYN_HOST_SECRET"}}


def _call(loader, tmp_path, data):
    """Run a loader on ``data`` as the config, with a repository root that does not hold it."""
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    env = {CONFIG_ENV: str(path), "SYN_HOST_SECRET": SECRET, "SYN_TOKEN": "synthetic-token"}
    return loader(env=env, repo_root=tmp_path / "repo")


@pytest.mark.parametrize("kind", ["env", "file"])
def test_entry_loads_from_a_reference(tmp_path, kind):
    """Fails if a reference is not resolved, or the secret shows in the loaded entry's repr."""
    secret_file = tmp_path / "host-secret"
    secret_file.write_text(f"{SECRET}\n", encoding="utf-8")
    target = {"env": "SYN_HOST_SECRET", "file": str(secret_file)}[kind]
    entry = {"audience": AUDIENCE, "secret": {kind: target}}
    host = _call(load_host_gateway, tmp_path, {"servers": SERVERS, "host_gateway": entry})
    assert (host.audience, host.secret.reveal()) == (AUDIENCE, SECRET)
    assert SECRET not in repr(host)
    assert SECRET not in str(host)


def test_no_entry_or_no_config_is_none(tmp_path):
    """Fails if a host gateway is made up when the operator named none."""
    assert _call(load_host_gateway, tmp_path, {"servers": SERVERS}) is None
    assert load_host_gateway(env={}, repo_root=tmp_path / "repo") is None


@pytest.mark.parametrize("shape", [{"servers": SERVERS}, SINGLE], ids=["servers", "single"])
def test_entry_does_not_change_the_upstreams(tmp_path, shape):
    """Fails if the entry breaks or alters the loading of upstreams in either config shape."""
    without = _call(load_upstreams, tmp_path, shape)
    assert not isinstance(without, NotConfigured)
    assert _call(load_upstreams, tmp_path, {**shape, "host_gateway": ENTRY}) == without


@pytest.mark.parametrize(
    ("settings", "loaded"),
    [
        ({}, (None, (), "sub")),
        ({"claim_header": "X-Synthetic-Claim"}, ("X-Synthetic-Claim", (), "sub")),
        ({"claim_meta": "/a.b/c~1d"}, (None, ("a.b", "c/d"), "sub")),
        ({"caller_field": "id"}, (None, (), "id")),
    ],
    ids=["none", "claim_header", "claim_meta", "caller_field"],
)
def test_each_setting_defaults_on_its_own(tmp_path, settings, loaded):
    """Fails if a setting is lost, moves another's default, or splits its location on a dot."""
    data = {"servers": SERVERS, "host_gateway": {**ENTRY, **settings}}
    host = _call(load_host_gateway, tmp_path, data)
    assert (host.claim_header, host.claim_meta, host.caller_field) == loaded


# (setting, refused value)
BAD_SETTINGS = [
    *((name, bad) for name in ("claim_header", "claim_meta", "caller_field") for bad in ("", 7, None)),
    *(("caller_field", name) for name in ("exp", "nbf", "iat", "aud", "iss", "jti")),
    ("claim_header", "X Bad:"),
    ("claim_header", "X-Synthetic-Ünit"),
    ("claim_meta", "user"),
    ("claim_meta", "/user//x"),
]


@pytest.mark.parametrize(
    ("entry", "beside", "message"),
    [
        (None, {}, "invalid_host_gateway: host_gateway"),
        ({"secret": ENTRY["secret"]}, {}, "missing_field: host_gateway.audience"),
        ({"audience": AUDIENCE}, {}, "missing_field: host_gateway.secret"),
        ({**ENTRY, "extra": 1}, {}, "unknown_field: host_gateway.extra"),
        ({**ENTRY, "audience": 7}, {}, "invalid_host_gateway: host_gateway.audience"),
        ({**ENTRY, "audience": ""}, {}, "invalid_host_gateway: host_gateway.audience"),
        (
            {**ENTRY, "audience": f" {AUDIENCE}"},
            {},
            "invalid_host_gateway: host_gateway.audience",
        ),
        ({**ENTRY, "secret": SECRET}, {}, "invalid_credential_ref: host_gateway.secret"),
        (
            {**ENTRY, "secret": {"value": SECRET}},
            {},
            "invalid_credential_ref: host_gateway.secret",
        ),
        (
            {**ENTRY, "secret": {"env": "SYN_UNSET"}},
            {},
            "credential_unresolved: host_gateway.secret",
        ),
        (
            ENTRY,
            {
                "identity_provider": {
                    "issuer": "https://idp.example.invalid",
                    "resource": "http://127.0.0.1:8931/mcp",
                }
            },
            "host_gateway_with_identity_provider: host_gateway",
        ),
        *(
            ({**ENTRY, name: bad}, {}, f"invalid_host_gateway: host_gateway.{name}")
            for name, bad in BAD_SETTINGS
        ),
    ],
    ids=[
        "null",
        "no_audience",
        "no_secret",
        "unknown_field",
        "audience_not_str",
        "audience_empty",
        "audience_padded",
        "secret_literal",
        "secret_value_literal",
        "secret_unresolved",
        "beside_identity_provider",
        *(f"{name}={bad!a}" for name, bad in BAD_SETTINGS),
    ],
)
def test_bad_entry_is_refused_by_name_only(tmp_path, entry, beside, message):
    """Fails if a bad entry loads, or its error says more than the reason and the field."""
    data = {"servers": SERVERS, "host_gateway": entry, **beside}
    with pytest.raises(ConfigError) as refused:
        _call(load_host_gateway, tmp_path, data)
    assert str(refused.value) == message
