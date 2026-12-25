"""Outbound requests to a URL an operator typed — the host grant flow's only way out.

Every request the host grant flow makes (RFC 8414 metadata, the token endpoint,
the reply webhook, the host's MCP server) goes to a URL that came from a host
site's config or from a document that URL returned. That makes each one a request
canopy makes on an operator's word from inside a VPC with a metadata service, so
they all leave through `canopy_sdk.fetch`, which reads a site's keys too:

* **https only** — a token sent in the clear is a token handed to the path.
* **no private address space**, checked on every resolved address, because a
  public name can resolve anywhere; and **the address checked is the address
  connected to**, so the name cannot answer differently the second time.
* **no redirects** — the cheapest way around a host check, and a way to carry
  a DPoP-bound token to a URL its proof was not made for.
* **bounded time and size**.

Any port, unlike a site's keys: an issuer, an MCP server or a webhook may live on one.

`check_url` asks the same questions without a request, for a URL being saved or
about to be handed on. The MCP server is reached by an async client, which cannot
use `canopy_sdk.fetch`: it takes its addresses from `addresses_of` and connects to
those (`host_gateway._pinned_transport`).

One exception, and it is not a request: a URL that is canopy-web's OWN host
document or token endpoint (`self_host.py` — canopy is a host of its own MCP) is
answered in-process by the function that serves it publicly.
"""
from __future__ import annotations

import json
from urllib.parse import urlencode, urlparse

from canopy_sdk import fetch as sdk_fetch
from django.utils.datastructures import CaseInsensitiveMapping

from apps.embedding import jwks as _jwks
from apps.embedding.site_fields import KEYS_URL

TIMEOUT_SECONDS = 5
MAX_BYTES = 256 * 1024


class OutboundError(Exception):
    """Why canopy will not, or could not, make this request. Safe to show an operator:
    it never contains a credential."""


def refuse_private(host: str) -> None:
    try:
        _jwks._refuse_private(host)
    except _jwks.JwksError as exc:
        raise OutboundError(str(exc).replace(f"the {KEYS_URL}", "this URL")) from exc


def _host_of(url: str, what: str) -> str:
    """The host of an outbound target whose shape is allowed, or raises. Looks nothing up."""
    try:
        parsed = urlparse(url)
        parsed.port  # noqa: B018 - raises on one that is not a number
    except ValueError as exc:
        raise OutboundError(f"the {what} is not a URL") from exc
    value = url
    if parsed.scheme != "https":
        raise OutboundError(f"the {what} must be https: {value!r}")
    if not parsed.hostname:
        raise OutboundError(f"the {what} has no host: {value!r}")
    if parsed.username or parsed.password:
        raise OutboundError(f"the {what} must not carry credentials")
    return parsed.hostname


def check_url(url: str, *, what: str = "URL") -> str:
    """Validate an outbound target. Returns it unchanged, or raises."""
    value = (url or "").strip()
    from . import self_host

    if self_host.is_loopback_url(value):
        # Never leaves the process (see `_loopback_get`), so there is no
        # address to vet.
        return value
    refuse_private(_host_of(value, what))
    return value


def addresses_of(url: str, *, what: str = "URL") -> list[str]:
    """The public addresses `url`'s host has now, for a client that connects to them itself."""
    host = _host_of(url, what)
    try:
        return sdk_fetch.resolve_all_public(host)
    except sdk_fetch.FetchError as exc:
        raise OutboundError(f"could not reach the {what}: {exc}") from exc


def _request(method: str, url: str, *, what: str, **kwargs) -> tuple[int, bytes, CaseInsensitiveMapping]:
    _host_of(url, what)
    try:
        status, body, headers = sdk_fetch.request(method, url, any_port=True, **kwargs)
    except sdk_fetch.FetchError as exc:
        raise OutboundError(f"could not reach the {what}: {exc}") from exc
    # A server may write a header's name in any case (`dpop-nonce`).
    return status, body, CaseInsensitiveMapping(headers)


def _loopback_get(url: str) -> dict | None:
    """canopy-web's OWN host documents (it is a host of its own MCP too) are
    answered in-process by the functions that serve them publicly — the same
    handler, minus a round trip out through the load balancer. Nothing else is
    special-cased: every other URL takes the guarded path below."""
    from . import self_host

    return self_host.loopback_get(url)


def _loopback_post(url: str, data: dict, headers: dict):
    from . import self_host

    return self_host.loopback_post(url, data, headers)


def _object(body: bytes) -> dict:
    try:
        doc = json.loads(body or b"{}")
    except ValueError as exc:
        raise OutboundError("the response was not JSON") from exc
    if not isinstance(doc, dict):
        raise OutboundError("the response was not a JSON object")
    return doc


def get_json(url: str, *, what: str = "URL") -> dict:
    own = _loopback_get(url)
    if own is not None:
        return own
    status, body, _ = _request("GET", url, what=what, headers={"Accept": "application/json"},
                               timeout=TIMEOUT_SECONDS, max_bytes=MAX_BYTES)
    if status != 200:
        raise OutboundError(f"the {what} answered {status}")
    return _object(body)


def post_form(url: str, data: dict, *, headers: dict, what: str = "URL"):
    """POST a form. Returns `(status, json_body, response_headers)` — the caller
    reads OAuth errors from the body, so a non-200 is not raised here."""
    own = _loopback_post(url, data, headers)
    if own is not None:
        return own
    status, raw, resp_headers = _request(
        "POST", url, what=what, body=urlencode({k: v for k, v in data.items() if v is not None}, doseq=True).encode(),
        headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded", **headers},
        timeout=TIMEOUT_SECONDS, max_bytes=MAX_BYTES)
    if 300 <= status < 400:
        raise OutboundError(f"the {what} redirected ({status}); canopy does not follow")
    try:
        body = _object(raw)
    except OutboundError:
        body = {}
    return status, body, resp_headers


def post_status(url: str, body: bytes, *, headers: dict, what: str = "URL", timeout: float = TIMEOUT_SECONDS) -> int:
    """POST `body` and return only the status, a redirect's included: the answer is not read."""
    return _request("POST", url, what=what, body=body, headers=headers, timeout=timeout, max_bytes=None)[0]
