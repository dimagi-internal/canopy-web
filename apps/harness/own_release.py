"""Is a pull request of canopy-web's own in the canopy-web that is running?

The running one is `settings.CANOPY_RELEASE` (the commit its image was built from). GitHub says the rest, read with no
login as the repository is public (`common.github_public`). Whatever it does not say is "" here: not knowing never
keeps an investigation open.
"""
from __future__ import annotations

import re

from django.conf import settings

from apps.common import github_public

REPO = "dimagi-internal/canopy-web"
_PR = re.compile(r"(?:https://github\.com/dimagi-internal/canopy-web/pull/|(?:dimagi-internal/)?canopy-web#)(\d+)(?!\d)",
                 re.IGNORECASE)


def not_live(pr: str) -> str:
    """The number of canopy-web's own pull request `pr` names when it is KNOWN not to be in what is running, else ""."""
    release, named = settings.CANOPY_RELEASE, _PR.match(pr.strip())
    if not release or named is None:
        return ""
    number = named[1]
    try:
        pull = github_public.pull_request(REPO, number)
        if pull.get("merged") is False:
            return number
        merge = pull.get("merge_commit_sha")
        if not merge:
            return ""
        # Page 2 leaves out the changed files, which come only with page 1.
        said = github_public.get(f"/repos/{REPO}/compare/{merge}...{release}", {"per_page": 1, "page": 2})
    except github_public.Unread:
        return ""
    return number if said.get("status") in ("behind", "diverged") else ""
