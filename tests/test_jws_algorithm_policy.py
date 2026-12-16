"""canopy's accepted JWS algorithms: PS256 over RSA-4096 beside the legacy EdDSA / ES256,
narrowed by `CANOPY_ACCEPTED_JWS_ALGORITHMS` so a legacy algorithm is turned off by
configuration, not a release. And canopy's own keys: an RSA key signs PS256 and is
published with its thumbprint as `kid`, its retired predecessor beside it.
"""
from __future__ import annotations

import time
import uuid

import jwt
import pytest
from canopy_sdk import contract
from canopy_sdk.jose import sign
from canopy_sdk.keys import generate_private_key, private_pem, public_jwk, public_pem
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import override_settings

from apps.embedding import assertions
from apps.host_grants import client_identity, host_grants, self_host
from apps.tokens.models import AppCredential
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(scope="module")
def rsa_key():
    return generate_private_key("PS256")


def test_by_default_canopy_accepts_every_contract_algorithm():
    assert assertions.allowed_algorithms() == list(contract.ASSERTION_ALGORITHMS)
    assert host_grants.id_jag_algorithms() == list(contract.GRANT_ALGORITHMS)
    assert "PS256" in assertions.allowed_algorithms() and "PS256" in host_grants.id_jag_algorithms()


@override_settings(CANOPY_ACCEPTED_JWS_ALGORITHMS=["PS256", "RS256"])
def test_the_policy_turns_the_legacy_algorithms_off():
    assert assertions.allowed_algorithms() == ["PS256", "RS256"]
    assert host_grants.id_jag_algorithms() == ["PS256"]


@override_settings(CANOPY_ACCEPTED_JWS_ALGORITHMS=["PS265"])
def test_a_mistyped_policy_fails_closed():
    with pytest.raises(ValueError):
        assertions.allowed_algorithms()


def _site(*keys):
    owner = User.objects.create_user("boss", "boss@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=owner)
    app = AppCredential.create_credential(name="connect-labs", created_by=owner, workspace=ws)
    app.public_keys = [public_pem(k) for k in keys]
    app.save(update_fields=["public_keys"])
    return app


def _assertion(key):
    now = int(time.time())
    claims = {"iss": "connect-labs", "sub": "u-42", "aud": assertions.audience(), "iat": now,
              "exp": now + 60, "jti": str(uuid.uuid4())}
    return sign(claims, key)


def test_a_ps256_assertion_verifies_beside_a_retiring_eddsa_key(rsa_key):
    legacy = generate_private_key("EdDSA")
    app = _site(rsa_key, legacy)
    assert jwt.get_unverified_header(_assertion(rsa_key))["alg"] == "PS256"
    assert assertions.verify(_assertion(rsa_key), app=app)["sub"] == "u-42"
    assert assertions.verify(_assertion(legacy), app=app)["sub"] == "u-42"
    with override_settings(CANOPY_ACCEPTED_JWS_ALGORITHMS=["PS256"]):
        with pytest.raises(assertions.AssertionError_):
            assertions.verify(_assertion(legacy), app=app)
        assert assertions.verify(_assertion(rsa_key), app=app)["sub"] == "u-42"


def test_canopy_on_an_rsa_client_key_signs_ps256_and_publishes_both_keys(rsa_key):
    old = generate_private_key("EdDSA")
    with override_settings(CANOPY_OAUTH_CLIENT_KEY=private_pem(rsa_key),
                           CANOPY_OAUTH_CLIENT_RETIRED_PUBLIC_KEYS=public_pem(old)):
        published = client_identity.published_jwks()["keys"]
        assert [k["kty"] for k in published] == ["RSA", "OKP"]
        assert published[0]["kid"] == public_jwk(rsa_key)["kid"] == contract.jwk_thumbprint(published[0])
        assert published[0]["alg"] == "PS256"
        header = jwt.get_unverified_header(client_identity.client_assertion("https://host.test"))
        assert header["alg"] == "PS256" and header["kid"] == published[0]["kid"]


def test_canopy_as_its_own_host_keeps_a_retired_key_verifiable(rsa_key):
    old = generate_private_key("EdDSA")
    with override_settings(CANOPY_HOST_SIGNING_KEY=private_pem(rsa_key),
                           CANOPY_HOST_RETIRED_PUBLIC_KEYS=public_pem(old)):
        config = self_host.config()
        assert config.signing_key.key_size == 4096
        assert {k["kty"] for k in config.jwks()["keys"]} == {"RSA", "OKP"}


def test_a_configured_pem_is_parsed_once_per_process(rsa_key, monkeypatch):
    """An RSA-4096 parse costs ~200 ms of CPU, and the request path asks for
    canopy's keys several times per proxied MCP call; parsing each time pegged
    the web tasks the day the keys moved to RSA-4096. A rotated PEM is a new
    entry, so rotation still takes effect without a restart."""
    from cryptography.hazmat.primitives import serialization

    calls = []
    real = serialization.load_pem_private_key
    monkeypatch.setattr(serialization, "load_pem_private_key",
                        lambda *a, **kw: calls.append(1) or real(*a, **kw))
    client_identity.parse_pem.cache_clear()
    dpop, host = generate_private_key("EdDSA"), generate_private_key("EdDSA")
    with override_settings(CANOPY_OAUTH_CLIENT_KEY=private_pem(rsa_key),
                           CANOPY_OAUTH_DPOP_KEY=private_pem(dpop),
                           CANOPY_HOST_SIGNING_KEY=private_pem(host)):
        for _ in range(5):
            assert self_host.configured()
            client_identity.dpop_jkt()
        assert len(calls) == 3
        rotated = generate_private_key("PS256")
        with override_settings(CANOPY_OAUTH_CLIENT_KEY=private_pem(rotated)):
            assert client_identity.published_jwks()["keys"][0]["n"] == public_jwk(rotated)["n"]
        assert len(calls) == 4
