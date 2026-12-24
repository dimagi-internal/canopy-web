"""Whether a finding's fix is done, for the conversation asked to fix it (`fixes.start`): what lets that session close
itself (`canopy_sessions.close_policy`, work kind `WORK`).

Done means the finding is `done` (asking for a fix sets it `accepted`, so it was set since) and names what fixed it
(`fix_refs`). A pull request among those that GitHub says is still open, or was closed with none of them merged, is not
a fix that shipped.
GitHub is asked without a credential, so only for a public repository; one it cannot read is taken on the agent's word.
"""
from __future__ import annotations

import logging
import re

import requests
from django.core.cache import cache

from apps.agents.credentials.delegations import GITHUB_API
from apps.canopy_sessions import close_policy
from apps.canopy_sessions.models import Session

from . import evidence, findings
from .models import BrainOutput

logger = logging.getLogger(__name__)

WORK = findings.FIX_WORK
MERGED, OPEN, CLOSED, UNKNOWN = "merged", "open", "closed", "unknown"
_PR = re.compile(r"^https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/pull/(?P<number>\d+)")
#: The settle runs as a turn ends: a slow GitHub costs it no more than this.
TIMEOUT = 5
#: A merge is final; anything else is asked again after this.
RECHECK_S = 5 * 60
MERGED_FOR_S = 24 * 3600


def outcome(session: Session) -> close_policy.Outcome:
    out = BrainOutput.objects.filter(pk=session.work_ref).first() if session.work_ref.isdecimal() else None
    if out is None:
        return close_policy.Outcome(False, "the finding it was asked to fix is gone")
    if out.status != findings.DONE:
        return close_policy.Outcome(False, f"finding {out.pk} is {out.status}, not done")
    refs = [r for r in (out.fix_refs or []) if isinstance(r, dict)]
    if not refs:
        return close_policy.Outcome(False, f"finding {out.pk} is done, but nothing says what fixed it")
    states = [pull_request_state(str(r.get("url") or "")) for r in refs if r.get("kind") == evidence.PR]
    if OPEN in states:
        return close_policy.Outcome(False, f"finding {out.pk} is done, but a pull request that fixes it is not merged")
    if CLOSED in states and MERGED not in states:
        return close_policy.Outcome(False, f"finding {out.pk} is done, but its pull request was closed unmerged")
    return close_policy.Outcome(True, f"finding {out.pk} is done")


def pull_request_state(url: str) -> str:
    """Whether a pull request is merged, open or closed, or UNKNOWN when GitHub does not say. Never raises."""
    m = _PR.match(url)
    if m is None or ".." in m["repo"]:
        return UNKNOWN
    key = f"brain:fix-pr:{m['repo'].lower()}:{m['number']}"
    if known := cache.get(key):
        return known
    state = _ask_github(m["repo"], m["number"])
    cache.set(key, state, MERGED_FOR_S if state == MERGED else RECHECK_S)
    return state


def _ask_github(repo: str, number: str) -> str:
    try:
        resp = requests.get(f"{GITHUB_API}/repos/{repo}/pulls/{number}", timeout=TIMEOUT,
                            headers={"Accept": "application/vnd.github+json"})
        if resp.status_code != 200:
            return UNKNOWN
        body = resp.json()
    except (requests.RequestException, ValueError):
        logger.info("could not read the state of a pull request of a finding's fix")
        return UNKNOWN
    if body.get("merged"):
        return MERGED
    return {"open": OPEN, "closed": CLOSED}.get(body.get("state"), UNKNOWN)
