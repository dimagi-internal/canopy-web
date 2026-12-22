"""Claude for a host site, through canopy: Anthropic's own API at a canopy address.

A canopy runner makes the call on its Claude subscription, so the site uses Anthropic's own SDK,
model ids and documentation, and holds no Anthropic key. No agent, page or conversation is
involved. A canopy superuser turns it on for the site first::

    import anthropic
    from canopy_sdk import claude

    client = anthropic.Anthropic(**claude.client_options(host_config))
    client.messages.create(model="claude-sonnet-5-6", max_tokens=1024, messages=[...])

``anthropic.AsyncAnthropic`` takes the same options. Served: ``messages.create`` and
``messages.stream``; canopy's ``docs/architecture/site-claude.md`` lists what differs from
Anthropic's own. Never pass ``api_key`` beside them: Anthropic's SDK then sends the key instead.

For a site that is not in Python: base URL ``<canopy>/api/sites/anthropic`` and ``Authorization:
Bearer <JWS>``, a compact JWS signed with the site's key, ``typ`` ``canopy-claude+jwt``, claims
``iss`` (the site's name in canopy), ``aud`` (that base URL), ``iat``, ``exp`` (at most 15 minutes
later), ``jti`` and optionally ``canopy_workspace``. It may be reused until it expires.
"""
from __future__ import annotations

import time
from collections.abc import Iterable, Sequence

from . import contract
from .contract import ContractError, normalize_url
from .jose import new_jti, sign, unverified_header
from .keys import load_private_key, public_jwk, too_weak_for

#: Under canopy's base URL: what Anthropic's SDK takes as ``base_url``.
PATH = "/api/sites/anthropic"
#: Distinct from every other token a site signs, so none can be replayed as another.
TYP = "canopy-claude+jwt"
#: Anthropic's SDK renews a token two minutes before it expires.
LIFETIME = 600
#: The longest-lived token canopy accepts.
MAX_LIFETIME = 900
REQUIRED_CLAIMS: tuple[str, ...] = ("iss", "aud", "iat", "exp", "jti")


def base_url(canopy_url: str) -> str:
    """The address for Anthropic's SDK, and the token's ``aud``."""
    return normalize_url(canopy_url) + PATH


def access_token(site_name: str, site_key, audience: str, *, workspace: str = "",
                 now: float | None = None) -> tuple[str, int]:
    """``(token, expires_at)``: the site's signed token for ``audience`` (``base_url``)."""
    name = str(site_name or "").strip()
    if not name:
        raise ValueError("the token needs the site's host-site name")
    key = load_private_key(site_key, what="the site signing key")
    issued = int(time.time() if now is None else now)
    claims = {"iss": name, "aud": audience, "iat": issued, "exp": issued + LIFETIME, "jti": new_jti()}
    workspace = contract.parse_workspace_claim(workspace or None)
    if workspace:
        claims[contract.WORKSPACE_CLAIM] = workspace
    return sign(claims, key, headers={"kid": public_jwk(key)["kid"], "typ": TYP}), claims["exp"]


class SiteCredentials:
    """Anthropic's SDK ``credentials=``: a fresh site-signed token each time the SDK asks for one."""

    def __init__(self, canopy_url: str, site_name: str, signing_key, *, workspace: str = ""):
        self._audience = base_url(canopy_url)
        self._site, self._key, self._workspace = site_name, signing_key, workspace

    def __call__(self, *, force_refresh: bool = False):
        from anthropic.lib.credentials import AccessToken

        token, expires_at = access_token(self._site, self._key, self._audience, workspace=self._workspace)
        return AccessToken(token=token, expires_at=expires_at)


def client_options(config) -> dict:
    """``base_url`` and ``credentials`` for ``anthropic.Anthropic`` / ``AsyncAnthropic``, from the
    ``canopy_sdk.host.HostConfig`` the site already has."""
    return {"base_url": base_url(config.canopy_base_url),
            "credentials": SiteCredentials(config.canopy_base_url, config.app_name, config.signing_key,
                                           workspace=config.workspace)}


def verify_token(token: str, keys: Sequence, *, audiences: Iterable[str],
                 algorithms: Sequence[str] = contract.ASSERTION_ALGORITHMS,
                 leeway: int = contract.LEEWAY_SECONDS) -> dict:
    """canopy's check of a site's token against that site's ``keys``: OUR algorithm list, ``typ``,
    ``aud`` one of ``audiences``, the life capped. Returns the claims or raises ``ContractError``."""
    import jwt

    header = unverified_header(token, algorithms=algorithms)
    if header.get("typ") != TYP:
        raise ContractError("bad_typ", f"a site's Claude token must have typ {TYP}")
    wanted = [a for a in (normalize_url(x) for x in audiences) if a]
    claims = None
    for key in keys:
        if too_weak_for(key, header.get("alg")):
            continue
        try:
            claims = jwt.decode(token, key, algorithms=list(algorithms), audience=wanted, leeway=leeway,
                                options={"require": list(REQUIRED_CLAIMS), "verify_aud": True, "verify_exp": True})
            break
        except jwt.InvalidAudienceError as exc:
            raise ContractError("wrong_audience", "the token is addressed to a different canopy") from exc
        except jwt.ExpiredSignatureError as exc:
            raise ContractError("expired", "the token has expired") from exc
        except jwt.MissingRequiredClaimError as exc:
            raise ContractError("incomplete", f"the token is missing {exc.claim!r}") from exc
        except Exception:  # noqa: BLE001, S112 - try the next key
            continue
    if claims is None:
        raise ContractError("bad_signature", "no key registered for this site verifies the token")
    contract.check_lifetime(claims, MAX_LIFETIME, leeway=leeway, what="a site's Claude token")
    contract.check_jti(claims)
    return claims
