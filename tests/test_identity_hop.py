"""live/identity_hop.py's token tampering: a changed payload keeps the signature (so the signature
check is what refuses it), and an unsigned token says `alg: none`."""

import base64
import importlib.util
import json
import pathlib

import pytest
from margin_copilot_shared.security.tokens import TokenRejected
from margin_copilot_shared.testing.issuer import LocalIssuer

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "live" / "identity_hop.py"


def load():
    spec = importlib.util.spec_from_file_location("identity_hop", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def decode(segment: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))


def test_a_forged_token_keeps_the_signature_but_not_the_claims():
    issuer = LocalIssuer()
    token = issuer.issue(audience="api", azp="cli")
    forged = load().forged(token, oid="x")
    assert forged.split(".")[0] == token.split(".")[0]
    assert forged.split(".")[2] == token.split(".")[2]
    assert "=" not in forged
    assert decode(forged.split(".")[1])["oid"] == "x"
    validator = issuer.validator(audience="api", allowed_callers=frozenset({"cli"}))
    with pytest.raises(TokenRejected, match=r"invalid token \(InvalidSignatureError\)"):
        validator.validate(forged)


def test_an_unsigned_token_says_alg_none():
    issuer = LocalIssuer()
    token = issuer.issue(audience="api", azp="cli")
    unsigned = load().unsigned(token)
    assert decode(unsigned.split(".")[0])["alg"] == "none"
    assert unsigned.split(".")[1] == token.split(".")[1]
    assert unsigned.endswith(".")
    validator = issuer.validator(audience="api", allowed_callers=frozenset({"cli"}))
    with pytest.raises(TokenRejected, match=r"invalid token \(InvalidAlgorithmError\)"):
        validator.validate(unsigned)
