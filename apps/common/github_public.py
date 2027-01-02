"""What GitHub says about a PUBLIC repository to anyone who asks, read with no credential.

canopy-web holds no GitHub login of its own (a turn gets its agent owner's, sealed to the machine), so everything
here is what the public can read: never a private repository. GitHub allows 60 such requests an hour for one
address, shared by every reader in canopy-web, so an answer is kept for `FRESH_S` (GitHub's own max-age) and, once
the allowance is nearly gone, nobody asks again until it resets.
"""
from __future__ import annotations

import logging
import time
from urllib.parse import urlencode

import requests
from django.core.cache import cache

logger = logging.getLogger(__name__)

API = "https://api.github.com"
TIMEOUT = 5
FRESH_S = 60
#: Requests left in the hour at which reading stops, so no reader runs into GitHub's refusal.
KEEP_LEFT = 3
_SPENT = "github-public:spent"


class Unread(Exception):
    """GitHub did not answer: it is down, slow, refusing, or the hour's allowance is used up."""


class NotPublic(Unread):
    """There is no such thing, or not for the public: a private repository answers the same."""


def _raw_get(path: str, params: dict | None):
    """One request. A seam, so tests never reach GitHub (conftest.py)."""
    return requests.get(f"{API}{path}", params=params, timeout=TIMEOUT,
                        headers={"Accept": "application/vnd.github+json"})


def get(path: str, params: dict | None = None, *, keep: bool = True, fresh: bool = False):
    """The JSON at `path` ("/repos/<owner>/<repo>/…"). Raises NotPublic or Unread. `keep=False` for an answer too big
    to put in the cache; `fresh=True` when one from a moment ago would mislead: then GitHub, which answers the same
    address from its own copy for a minute, is asked at one it has not seen (measured 2 Jan 2027: a push showed after
    10 seconds, not 60)."""
    key = f"github-public:{path}?{urlencode(params or {})}"
    if not fresh and (known := cache.get(key)) is not None:
        return known["body"]
    if cache.get(_SPENT):
        raise Unread("the hour's allowance for reading GitHub is used up")
    try:
        resp = _raw_get(path, {**(params or {}), "_": time.time_ns()} if fresh else params)
        headers = getattr(resp, "headers", None) or {}
        left = str(headers.get("X-RateLimit-Remaining") or "")
        if left.isdecimal() and int(left) <= KEEP_LEFT:
            reset = str(headers.get("X-RateLimit-Reset") or "")
            wait = int(reset) - int(time.time()) if reset.isdecimal() else 600
            cache.set(_SPENT, True, min(max(wait, 60), 3600))
        if resp.status_code == 404:
            raise NotPublic(path)
        if resp.status_code != 200:
            raise Unread(f"GitHub answered {resp.status_code}")
        body = resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.info("could not read %s from GitHub", path)
        raise Unread("GitHub did not answer") from exc
    if keep:
        cache.set(key, {"body": body}, FRESH_S)
    return body


def pull_request(repo: str, number: int | str) -> dict:
    return get(f"/repos/{repo}/pulls/{number}")


def pull_request_files(repo: str, number: int | str) -> list[dict]:
    """The first 100 files a pull request changed."""
    return get(f"/repos/{repo}/pulls/{number}/files", {"per_page": 100})
