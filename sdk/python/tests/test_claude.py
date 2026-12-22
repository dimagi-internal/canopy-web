"""The site's token for Claude through canopy: both halves, and what Anthropic's SDK is given."""
from __future__ import annotations

import sys
import time
import types

import pytest

from canopy_sdk import claude, site_agents
from canopy_sdk.contract import ContractError
from canopy_sdk.host import HostConfig
from canopy_sdk.jose import sign
from canopy_sdk.keys import generate_private_key

CANOPY = "https://canopy.example.org/"
AUD = "https://canopy.example.org/api/sites/anthropic"


@pytest.fixture()
def key():
    return generate_private_key("EdDSA")


def _verify(token, key):
    return claude.verify_token(token, [key.public_key()], audiences=[AUD])


def test_a_token_round_trips_and_can_be_reused(key):
    token, expires_at = claude.access_token("shop-site", key, claude.base_url(CANOPY), workspace="acme")
    for _ in range(2):
        claims = _verify(token, key)
    assert (claims["iss"], claims["aud"], claims["canopy_workspace"]) == ("shop-site", AUD, "acme")
    assert claims["exp"] == expires_at and 0 < expires_at - time.time() <= claude.LIFETIME


def test_every_other_token_is_refused(key):
    now = int(time.time())
    ok = {"iss": "shop-site", "aud": AUD, "iat": now, "exp": now + 60, "jti": "a" * 32}

    def made(headers=None, **claims):
        return sign({**ok, **claims}, key, headers=headers or {"typ": claude.TYP})

    for token, code in (
        (claude.access_token("shop-site", generate_private_key("EdDSA"), AUD)[0], "bad_signature"),
        (claude.access_token("shop-site", key, AUD, now=now - 3600)[0], "expired"),
        (claude.access_token("shop-site", key, "https://elsewhere.example.org")[0], "wrong_audience"),
        (site_agents.request_assertion("shop-site", key, AUD), "bad_typ"),
    ):
        with pytest.raises(ContractError) as exc:
            _verify(token, key)
        assert exc.value.code == code
    with pytest.raises(ContractError):
        _verify(made(exp=now + 86400), key)  # a standing token
    assert _verify(made(), key)["iss"] == "shop-site"


def test_client_options_are_what_anthropics_sdk_takes(key, monkeypatch):
    fake = types.ModuleType("anthropic.lib.credentials")
    fake.AccessToken = lambda *, token, expires_at: (token, expires_at)
    for name, module in (("anthropic", types.ModuleType("anthropic")), ("anthropic.lib", types.ModuleType("anthropic.lib")),
                         ("anthropic.lib.credentials", fake)):
        monkeypatch.setitem(sys.modules, name, module)
    options = claude.client_options(
        HostConfig(app_name="shop-site", signing_key=key, canopy_base_url=CANOPY, workspace="acme"))
    assert options["base_url"] == AUD
    first, expires_at = options["credentials"](force_refresh=True)
    assert _verify(first, key)["canopy_workspace"] == "acme" and expires_at > time.time()
    assert options["credentials"]()[0] != first
