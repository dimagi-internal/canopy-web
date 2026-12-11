"""PS256 over RSA-4096: the algorithm the crypto policy moves every party to.

The algorithm follows the key, so moving a party is swapping its configured key;
the legacy EdDSA / ES256 keep verifying until a verifier's policy turns them off.
"""
from __future__ import annotations

import base64
import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from canopy_sdk import consumer, contract
from canopy_sdk.contract import ContractError
from canopy_sdk.host import ClientKeyResolver, GrantHandler, HostConfig, ResourceVerifier, issue_id_jag
from canopy_sdk.host.grant import GrantRefused
from canopy_sdk.jose import make_dpop_proof, sign, verify_dpop_proof
from canopy_sdk.keys import (
    alg_for,
    generate_private_key,
    load_private_key,
    private_pem,
    public_jwk,
    public_key_for,
    public_pem,
    too_weak_for,
)
from canopy_sdk.stores import MemoryCache, MemoryJtiStore, MemoryTokenStore

from .helpers import CANOPY, CLIENT_ID, ISSUER, JWKS_URI, RESOURCE, SCOPE_TOOLS, TOKEN_ENDPOINT


@pytest.fixture(scope="module")
def rsa_key():
    return generate_private_key()


@pytest.fixture(scope="module")
def rsa_key_2():
    return generate_private_key("PS256")


@pytest.fixture(scope="module")
def rsa_key_3():
    return generate_private_key()


@pytest.fixture(scope="module")
def small_rsa():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# --- keys ------------------------------------------------------------------------------


def test_a_new_key_is_rsa_4096_and_signs_ps256(rsa_key):
    assert isinstance(rsa_key, rsa.RSAPrivateKey) and rsa_key.key_size == 4096
    assert alg_for(rsa_key) == alg_for(rsa_key.public_key()) == "PS256"
    assert load_private_key(private_pem(rsa_key)).key_size == 4096


def test_an_rsa_key_under_4096_bits_is_refused_for_signing(small_rsa):
    with pytest.raises(ContractError) as info:
        load_private_key(private_pem(small_rsa))
    assert "4096" in info.value.message


def test_the_published_jwk_is_public_with_an_rfc_7638_kid(rsa_key):
    import hashlib
    import json

    jwk = public_jwk(rsa_key)
    assert jwk["kty"] == "RSA" and jwk["alg"] == "PS256"
    assert not contract.PRIVATE_JWK_MEMBERS & set(jwk)
    canonical = json.dumps({"e": jwk["e"], "kty": "RSA", "n": jwk["n"]}, separators=(",", ":"))
    expected = base64.urlsafe_b64encode(hashlib.sha256(canonical.encode()).digest()).rstrip(b"=").decode()
    assert jwk["kid"] == expected == contract.jwk_thumbprint(jwk)


def test_the_signature_is_rsassa_pss_sha256_mgf1_sha256_salt_32(rsa_key):
    token = sign({"x": 1}, rsa_key)
    header, payload, sig = token.split(".")
    assert jwt.get_unverified_header(token)["alg"] == "PS256"
    # Checked with `cryptography` directly, with the exact parameters the policy
    # names — not by PyJWT, which would agree with itself whatever they were.
    rsa_key.public_key().verify(
        _b64d(sig), f"{header}.{payload}".encode(),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32), hashes.SHA256())


def test_public_key_for_takes_an_rsa_4096_jwk_for_ps256_only(rsa_key, small_rsa):
    jwk = public_jwk(rsa_key)
    assert public_key_for(jwk, "PS256").key_size == 4096
    for alg in ("EdDSA", "ES256", "RS256"):
        with pytest.raises(ContractError):
            public_key_for(jwk, alg)
    with pytest.raises(ContractError) as info:
        public_key_for(public_jwk(small_rsa), "PS256")
    assert "4096" in info.value.message
    with pytest.raises(ContractError):
        public_key_for(jwk, "PS256", algorithms=("EdDSA",))


def test_too_weak_for_names_only_small_rsa_under_ps256(rsa_key, small_rsa):
    assert too_weak_for(public_pem(small_rsa), "PS256")
    assert too_weak_for(small_rsa.public_key(), "PS256")
    assert not too_weak_for(public_pem(small_rsa), "RS256")
    assert not too_weak_for(public_pem(rsa_key), "PS256")
    assert not too_weak_for("not a pem", "PS256")


# --- policy -------------------------------------------------------------------------------


def test_policy_narrows_and_never_widens():
    base = contract.GRANT_ALGORITHMS
    assert contract.restrict_algorithms(base, None) == base
    assert contract.restrict_algorithms(base, "PS256") == ("PS256",)
    assert contract.restrict_algorithms(base, ["PS256", "ES256", "RS256"]) == ("PS256", "ES256")
    with pytest.raises(ValueError):
        contract.restrict_algorithms(base, ["RS256"])        # nothing of base left
    with pytest.raises(ValueError):
        contract.restrict_algorithms(base, "PS265")          # a typo is not "accept none"


# --- the visitor assertion and the ID-JAG, canopy's side ------------------------------------


def _assertion(key, **over):
    now = int(time.time())
    claims = {"iss": "connect-labs", "sub": "42", "aud": CANOPY, "iat": now, "exp": now + 60,
              "jti": str(uuid.uuid4()), **over}
    return sign(claims, key)


def test_canopy_verifies_a_ps256_assertion_beside_a_legacy_key(rsa_key):
    legacy = generate_private_key("EdDSA")
    keys = [public_pem(legacy), public_pem(rsa_key)]
    for signer in (rsa_key, legacy):
        assert consumer.verify_visitor_assertion(_assertion(signer), keys, audience=CANOPY)["sub"] == "42"
    # Policy off for EdDSA: the legacy key's assertion is refused, the RSA one is not.
    with pytest.raises(consumer.AssertionRefused):
        consumer.verify_visitor_assertion(_assertion(legacy), keys, audience=CANOPY,
                                          algorithms=("PS256",))
    consumer.verify_visitor_assertion(_assertion(rsa_key), keys, audience=CANOPY, algorithms=("PS256",))


def test_a_ps256_assertion_is_not_verified_by_a_small_rsa_key(small_rsa):
    token = jwt.encode({"iss": "x", "sub": "1", "aud": CANOPY, "iat": int(time.time()),
                        "exp": int(time.time()) + 60, "jti": "j"}, small_rsa, algorithm="PS256")
    with pytest.raises(consumer.AssertionRefused) as info:
        consumer.verify_visitor_assertion(token, [public_pem(small_rsa)], audience=CANOPY)
    assert info.value.code == "bad_signature"


# --- DPoP --------------------------------------------------------------------------------------


def test_a_software_rsa_key_makes_a_ps256_dpop_proof(rsa_key):
    proof = make_dpop_proof(rsa_key, "POST", TOKEN_ENDPOINT)
    assert jwt.get_unverified_header(proof)["alg"] == "PS256"
    assert len(proof) < contract.MAX_JWT_BYTES
    jkt, _jti, _iat = verify_dpop_proof(proof, htm="POST", htu=TOKEN_ENDPOINT)
    assert jkt == public_jwk(rsa_key)["kid"]


def test_a_verifier_that_turned_es256_off_refuses_an_es256_proof():
    proof = make_dpop_proof(generate_private_key("ES256"), "POST", TOKEN_ENDPOINT)
    verify_dpop_proof(proof, htm="POST", htu=TOKEN_ENDPOINT)
    with pytest.raises(ContractError) as info:
        verify_dpop_proof(proof, htm="POST", htu=TOKEN_ENDPOINT, algorithms=("PS256",))
    assert info.value.code == "bad_alg"


# --- a whole grant, every key RSA ----------------------------------------------------------------


def _world(host_key, client_key, dpop_key, *, accepted=None, retired=()):
    client = consumer.ClientCredentials(CLIENT_ID, client_key, dpop_key)
    config = HostConfig(signing_key=private_pem(host_key), canopy_base_url=CANOPY, app_name="connect-labs",
                        issuer=ISSUER, resource=RESOURCE, token_endpoint=TOKEN_ENDPOINT,
                        canopy_client_id=CLIENT_ID, scope_tools=SCOPE_TOOLS, accepted_algorithms=accepted,
                        retired_keys=retired)
    docs = {CLIENT_ID: client.metadata(JWKS_URI), JWKS_URI: client.jwks()}
    resolver = ClientKeyResolver(fetch_json=docs.__getitem__, cache=MemoryCache())
    handler = GrantHandler(config, jti_store=MemoryJtiStore(), token_store=MemoryTokenStore(),
                           client_keys=resolver, subject_active=lambda s: s == "42")
    return client, config, handler


def _redeem(client, config, handler, id_jag=None):
    form = {
        "grant_type": contract.JWT_BEARER_GRANT,
        "assertion": id_jag or issue_id_jag(config, "42", ["marketplace:read"]),
        "client_id": CLIENT_ID,
        "client_assertion_type": contract.CLIENT_ASSERTION_TYPE,
        "client_assertion": consumer.client_assertion(client.client_key, CLIENT_ID, ISSUER),
        "resource": RESOURCE,
    }
    return handler.handle(form, consumer.dpop_proof(client.dpop_key, "POST", TOKEN_ENDPOINT))


def test_a_grant_round_trips_with_every_key_rsa(rsa_key, rsa_key_2, rsa_key_3):
    client, config, handler = _world(rsa_key, rsa_key_2, rsa_key_3, accepted=["PS256"])
    assert config.jwks()["keys"][0]["kty"] == "RSA"
    assert config.accepted_algorithms == ("PS256",)
    result = _redeem(client, config, handler)
    assert result.token.cnf_jkt == public_jwk(rsa_key_3)["kid"]
    verifier = ResourceVerifier(config, token_store=handler.token_store, replay_store=MemoryJtiStore(),
                                subject_active=lambda s: s == "42")
    token = result.body()["access_token"]
    principal = verifier.authenticate(
        f"DPoP {token}", [consumer.dpop_proof(rsa_key_3, "POST", RESOURCE, access_token=token)], "POST")
    assert principal.subject == "42"


def test_a_host_on_rsa_still_honours_its_retired_eddsa_key_in_flight(rsa_key):
    old = generate_private_key("EdDSA")
    _client, old_config, _ = _world(old, generate_private_key("EdDSA"), generate_private_key("ES256"))
    in_flight = issue_id_jag(old_config, "42", ["marketplace:read"])
    client, config, handler = _world(rsa_key, generate_private_key("EdDSA"), generate_private_key("ES256"),
                                     retired=(public_pem(old),))
    assert {k["kty"] for k in config.jwks()["keys"]} == {"RSA", "OKP"}
    assert _redeem(client, config, handler, id_jag=in_flight).token.subject == "42"


def test_a_host_that_accepts_only_ps256_refuses_a_legacy_canopy_client(rsa_key):
    client, config, handler = _world(rsa_key, generate_private_key("EdDSA"), generate_private_key("ES256"),
                                     accepted=["PS256"])
    with pytest.raises(GrantRefused) as info:
        _redeem(client, config, handler)
    assert info.value.code == "invalid_client" and info.value.reason == "bad_alg"


def test_conformance_accepts_an_rsa_4096_jwks_for_grants_and_refuses_a_small_one(rsa_key, small_rsa):
    from canopy_sdk.conformance import checks

    good = checks.check_jwks("https://h/jwks.json", fetch_json=lambda _u: {"keys": [public_jwk(rsa_key)]})
    assert all(c.ok for c in good.checks), [c for c in good.checks if not c.ok]
    small = {**public_jwk(small_rsa), "alg": "RS256"}
    bad = checks.check_jwks("https://h/jwks.json", fetch_json=lambda _u: {"keys": [small]})
    assert not all(c.ok for c in bad.checks)
    legacy = checks.check_jwks("https://h/jwks.json", fetch_json=lambda _u: {"keys": [small]}, allow_rsa=True)
    assert all(c.ok for c in legacy.checks)
