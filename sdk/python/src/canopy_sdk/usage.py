"""What a host site's visitors spent with canopy's agents, for the site to meter and charge.

canopy counts the tokens of every turn, on a subscription as well as on an API key, and
prices them at Anthropic's list price. A site reads its OWN visitors' share: it signs
``read_token`` with its own key (the one canopy verifies its visitor assertions with) and
POSTs it as the body (``Content-Type: application/jwt``). Both halves of the wire are here:

* ``SUMMARY_PATH``: totals, one row per day, and the spend grouped by ``group_by``.
* ``RECORDS_PATH``: every record, in the order it last changed. Keep the newest copy of each
  ``id`` and pass ``next_cursor`` back as ``after``; a record may grow while its turn runs, and one
  that no longer holds comes back with zeros.

The request is a compact JWS: ``typ`` ``READ_TYP``, ``iss`` the host-site name, ``aud`` the
URL, at most 60 seconds, a single-use ``jti``, optional ``canopy_workspace``, and ``query``.

``canopy_sdk.host.usage`` (``usage_summary`` / ``usage_records``) sends them.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence

from . import contract
from .contacts import MEDIA_TYPE, _sign, _verify, post
from .contacts import ContactRecordError as UsageError
from .contract import normalize_url

__all__ = ["MEDIA_TYPE", "READ_TYP", "RECORDS_PATH", "SUMMARY_PATH", "UsageError", "check_query", "post", "read_token",
           "records_url", "summary_url", "verify_read"]

SUMMARY_PATH = "/api/sites/usage"
RECORDS_PATH = "/api/sites/usage/records"
READ_TYP = "canopy-usage-read+jwt"
REQUIRED_CLAIMS: tuple[str, ...] = ("iss", "aud", "iat", "exp", "jti", "query")

_WORDS = {"since": 10, "until": 10, "sub": 200, "agent": 64, "group_by": 20, "after": 60}


def _plain(value: str) -> bool:
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return "\x00" not in value


def check_query(query) -> dict:
    """``query`` with only the keys there are: ``since`` and ``until`` (UTC days, ``YYYY-MM-DD``, both
    included), ``sub`` (one visitor, by the site's id), ``agent``, ``group_by`` (a summary), ``after``
    and ``limit`` (records). None and "" are left out, except a ``sub`` with nothing in it, which is
    refused: without one, a read is about every visitor."""
    if not isinstance(query, Mapping):
        raise UsageError("malformed", "query must be a JSON object")
    out = {}
    for key, value in query.items():
        if key == "sub" and not value:
            raise UsageError("bad_sub", "sub names no one; leave it out to read every visitor")
        if value is None or value == "":
            continue
        if key == "limit":
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1000:
                raise UsageError("malformed", "limit must be a whole number from 1 to 1000")
        elif key not in _WORDS:
            raise UsageError("malformed", f"unknown key {key!r} in query")
        elif not isinstance(value, str) or len(value) > _WORDS[key] or not _plain(value):
            raise UsageError("malformed", f"{key} must be text of at most {_WORDS[key]} characters")
        out[key] = value
    return out


def summary_url(canopy_url: str) -> str:
    return normalize_url(canopy_url) + SUMMARY_PATH


def records_url(canopy_url: str) -> str:
    return normalize_url(canopy_url) + RECORDS_PATH


def read_token(site_name: str, site_key, audience: str, query: Mapping, *, workspace: str = "",
               now: float | None = None) -> str:
    """The host's signed read: ``audience`` is ``summary_url`` or ``records_url``."""
    return _sign(site_name, site_key, audience, READ_TYP, {"query": check_query(query)}, workspace=workspace, now=now)


def verify_read(token: str, keys: Sequence, *, audiences: Iterable[str],
                spend_jti: Callable[[dict], None] | None = None,
                algorithms: Sequence[str] = contract.ASSERTION_ALGORITHMS,
                leeway: int = contract.LEEWAY_SECONDS) -> dict:
    """canopy's check of a host's read against that host's ``keys``. The claims, or ``UsageError``."""
    claims = _verify(token, keys, READ_TYP, REQUIRED_CLAIMS, audiences=audiences, algorithms=algorithms, leeway=leeway)
    claims["query"] = check_query(claims.get("query"))
    if spend_jti is not None:
        spend_jti(claims)
    return claims
