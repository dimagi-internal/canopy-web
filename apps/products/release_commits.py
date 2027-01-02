"""Which release a commit went out in, when it was not itself a release: commits merged together go out as one.

A release that names itself by its commit holds every commit before it. GitHub lists those for a PUBLIC repository
(`common.github_public`, no login, 60 requests an hour for all of canopy-web), so each list is kept: a commit's history
never changes. What a caller names is only looked for in the list and never sent. Anything unknown is None.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import NamedTuple

from django.core.cache import cache
from django.db import connection

from apps.common import github_public
from apps.harness import own_release

from .models import ErrorFeed, Product

_COMMIT = re.compile(r"[0-9a-f]{7,40}")
_SHA = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"(?:https://github\.com/)?([A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}$)[A-Za-z0-9_.-]+?)(?:\.git)?/?")
#: How far back a commit is looked for: pages of a release's history, and repositories of one product.
PER_PAGE, MOST_PAGES, MOST_REPOS = 100, 2, 3
KEPT_S, UNREAD_KEPT_S = 24 * 3600, 60


class Holding(NamedTuple):
    release: str
    heard: dt.datetime
    #: What the product runs now holds the commit too.
    running: bool


def repos_of(product: Product) -> list[str]:
    """Its repositories as `owner/name`, from its own record; one named without its owner is not guessed."""
    if product.built_in:
        return [own_release.REPO]                       # whose commits `settings.CANOPY_RELEASE` names
    return [m[1] for r in product.repos or [] if (m := _REPO.fullmatch(str(r)))][:MOST_REPOS]


def first_holding(product: Product, feed: ErrorFeed | None, named: str) -> Holding | None:
    """The release first heard from, of those that hold the commit `named`; None when that cannot be known."""
    commit = named.lower()
    if feed is None or not _COMMIT.fullmatch(commit) or sum(r.startswith(commit) for r in feed.releases) > 1:
        return None
    heard = sorted((dt.datetime.fromisoformat(at), r) for r, at in feed.releases.items() if _COMMIT.fullmatch(r))
    repos = repos_of(product)
    if not heard or not repos:
        return None
    if not connection.in_atomic_block:
        connection.close()                              # GitHub may take seconds: hold no connection through them
    # While one release replaces another, the old one may be the last to have reported: then the newest is asked too.
    for release in dict.fromkeys([feed.release, heard[-1][1]]):
        for repo in repos if _COMMIT.fullmatch(release) else ():
            since = _from(repo, release, commit)
            for at, r in heard:
                if any(sha.startswith(r) for sha in since):
                    return Holding(r, at, running=release == feed.release)
    return None


def _from(repo: str, release: str, commit: str) -> set[str]:
    """Of what `release` holds, `commit` and every commit that holds it; empty when `release` is not seen to hold it."""
    parents: dict[str, list[str]] = {}
    for page in range(1, MOST_PAGES + 1):
        got = _page(repo, release, page)
        parents.update(got)
        found = [sha for sha in parents if sha.startswith(commit)]
        if len(found) == 1:
            return _holders(found[0], parents)
        if found or len(got) < PER_PAGE:
            break
    return set()


def _holders(commit: str, parents: dict[str, list[str]]) -> set[str]:
    children: dict[str, list[str]] = {}
    for sha, above in parents.items():
        for parent in above:
            children.setdefault(parent, []).append(sha)
    out, todo = set(), [commit]
    while todo:
        sha = todo.pop()
        if sha not in out:
            out.add(sha)
            todo += children.get(sha, [])
    return out


def _page(repo: str, release: str, page: int) -> dict[str, list[str]]:
    """{commit: its parents} for one page of what `release` holds, newest first; {} when GitHub does not say."""
    key = f"release-commits:{repo}:{release}:{page}"
    if (known := cache.get(key)) is not None:
        return known
    try:
        said = github_public.get(f"/repos/{repo}/commits", {"sha": release, "per_page": PER_PAGE, "page": page}, keep=False)
        got = {c["sha"]: [p["sha"] for p in c["parents"]] for c in said}
        if not all(_SHA.fullmatch(sha) for c, above in got.items() for sha in (c, *above)):
            got = {}
        if page == 1 and not next(iter(got), "").startswith(release):
            got = {}                                    # a branch or tag of that name, not the commit
    except (github_public.Unread, KeyError, TypeError, AttributeError):
        got = {}
    cache.set(key, got, KEPT_S if got else UNREAD_KEPT_S)
    return got
