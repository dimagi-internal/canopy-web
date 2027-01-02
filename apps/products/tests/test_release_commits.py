"""`since_release` with a commit that was never a release itself: answered from the first release that holds it."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone

from apps.common import github_public
from apps.products import release_commits
from apps.products.models import ErrorFeed, Product
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


def sha(n: int) -> str:
    return f"{n:07x}".ljust(40, "e")


class GitHub:
    """A repository whose main line is commits 0..500, with `side` commits ({sha: parents}) beside it."""

    def __init__(self):
        self.asked, self.side, self.status, self.repo = [], {}, 200, "acme/shop"

    def __call__(self, path, params):
        self.asked.append((path, params["sha"], params["page"]))
        status = self.status if path == f"/repos/{self.repo}/commits" else 404
        line, at = [], params["sha"]
        while at in self.side:
            line.append((at, self.side[at]))
            at = self.side[at][0]
        line += [(sha(n), [sha(n - 1)] if n else []) for n in range(int(at[:7], 16), -1, -1)]
        start = (params["page"] - 1) * params["per_page"]
        body = [{"sha": s, "parents": [{"sha": p} for p in above]} for s, above in line[start:start + params["per_page"]]]

        class _Answer:
            status_code, headers = status, {}

            def json(self):
                return body
        return _Answer()


@pytest.fixture
def github(monkeypatch):
    cache.clear()
    fake = GitHub()
    monkeypatch.setattr(github_public, "_raw_get", fake)
    yield fake
    cache.clear()


@pytest.fixture
def shop():
    user = get_user_model().objects.create(username="viewer", email="viewer@acme.org")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role="viewer")
    return Product.objects.create(slug="shop", name="Shop", workspace=ws, repos=["acme/shop"])


def hear(product, *releases, live=None):
    """The releases heard from, an hour apart, oldest first; `live` reported last."""
    start = timezone.now() - dt.timedelta(hours=len(releases))
    heard = {r: (start + i * dt.timedelta(hours=1)).isoformat() for i, r in enumerate(releases)}
    ErrorFeed.objects.update_or_create(product=product, defaults={
        "releases": heard, "release": live or releases[-1], "last_report_at": timezone.now()})


def ask(client, commit, user="viewer"):
    client.force_login(get_user_model().objects.get(username=user))
    return client.get("/api/products/shop/problems", {"since_release": commit})


def test_a_commit_inside_a_later_release_is_answered_from_the_first_that_holds_it(client, shop, github):
    hear(shop, sha(300), sha(310), sha(320), sha(330))
    r = ask(client, sha(305))
    assert r.status_code == 200, r.content
    since = r.json()["since"]
    assert (since["release"], since["for_commit"], since["running"]) == (sha(310), sha(305), True)
    assert ask(client, sha(325)[:9]).json()["since"]["release"] == sha(330)
    assert ask(client, sha(299).upper()).json()["since"]["release"] == sha(300)
    assert len(github.asked) == 1                               # one list of commits answers every question of a release


def test_a_release_itself_is_answered_as_before_and_github_is_not_asked(client, shop, github):
    hear(shop, sha(300), sha(310))
    since = ask(client, sha(300)).json()["since"]
    assert (since["release"], since["for_commit"], since["running"]) == (sha(300), "", False)
    assert github.asked == []


def test_an_old_copy_heard_from_late_is_not_taken_for_a_release_that_holds_it(client, shop, github):
    """An installed copy of an old release may be heard from first after newer ones."""
    hear(shop, sha(300), sha(310), sha(250), sha(320), sha(240), live=sha(320))
    assert ask(client, sha(305)).json()["since"]["release"] == sha(310)


def test_a_commit_that_is_not_live_is_still_refused(client, shop, github):
    hear(shop, sha(300), sha(310))
    github.side = {sha(900): [sha(305)]}
    for commit in (sha(311), sha(900), "f" * 40):               # merged after it, on a branch, unknown
        r = ask(client, commit)
        assert r.status_code == 409 and r.json()["error"] == "release_not_heard" and sha(310) in r.json()["detail"]
    assert len(github.asked) == release_commits.MOST_PAGES


def test_a_commit_merged_with_its_branch_is_found_through_the_merge(client, shop, github):
    merge, later = sha(901), sha(902)
    github.side = {later: [merge], merge: [sha(305), sha(900)], sha(900): [sha(300)]}
    listed = github.__call__

    def with_branch(path, params):
        answer = listed(path, params)
        body = answer.json() + [{"sha": sha(900), "parents": [{"sha": sha(300)}]}]
        answer.json = lambda: body
        return answer
    github_public._raw_get = with_branch                        # put back by the fixture
    hear(shop, sha(305), merge, later)
    assert ask(client, sha(900)).json()["since"]["release"] == merge


def test_a_new_release_counts_while_the_old_one_was_the_last_to_report(client, shop, github):
    hear(shop, sha(300), sha(310), live=sha(300))
    since = ask(client, sha(305)).json()["since"]
    assert (since["release"], since["running"]) == (sha(310), False)


@pytest.mark.parametrize("status", [403, 404, 422, 429, 500])
def test_when_github_does_not_say_the_refusal_stands(client, shop, github, status):
    github.status = status
    hear(shop, sha(310))
    for _ in range(3):
        assert ask(client, sha(305)).status_code == 409
    assert len(github.asked) == 1                               # nor is it asked again at once


@pytest.mark.parametrize("commit", ["00001", "main", "../../user", "0000131?x=1", "e" * 41, "0000131/../x"])
def test_what_is_not_a_commit_asks_github_nothing(client, shop, github, commit):
    hear(shop, sha(310))
    assert ask(client, commit).status_code == 409
    assert github.asked == []


def test_a_branch_named_like_a_release_is_not_read_as_it(client, shop, github, monkeypatch):
    hear(shop, sha(310))
    monkeypatch.setattr(github_public, "_raw_get", lambda path, params: github(path, {**params, "sha": sha(400)}))
    assert ask(client, sha(305)).status_code == 409


@pytest.mark.parametrize(("repos", "known"), [
    (["shop"], []), ([], []), (["acme/.."], []), (["acme/shop/x"], []), (["https://evil.example/acme/shop"], []),
    (["https://github.com/acme/shop.git"], ["acme/shop"]), (["docs", "acme/docs", "acme/shop"], ["acme/docs", "acme/shop"]),
])
def test_only_a_repository_the_product_names_in_full_is_asked(client, shop, github, repos, known):
    Product.objects.filter(pk=shop.pk).update(repos=repos)
    hear(shop, sha(310))
    assert ask(client, sha(305)).status_code == (200 if "acme/shop" in known else 409)
    assert [path for path, *_ in github.asked] == [f"/repos/{r}/commits" for r in known]


def test_canopy_itself_is_read_from_its_own_repository(client, shop, github):
    Product.objects.filter(pk=shop.pk).update(built_in=True, repos=["canopy-web"])
    github.repo = "dimagi-internal/canopy-web"
    hear(shop, sha(310))
    assert ask(client, sha(305)).json()["since"]["release"] == sha(310)


def test_who_may_not_read_the_product_makes_canopy_ask_nothing(client, shop, github):
    get_user_model().objects.create(username="other", email="other@x.org")
    hear(shop, sha(310))
    assert ask(client, sha(305), user="other").status_code == 404
    assert github.asked == []


@pytest.mark.parametrize("odd", [{"sha": None, "parents": []}, {"sha": 7, "parents": []}, {"sha": "abc", "parents": []},
                                 {"sha": sha(1), "parents": [{"sha": [sha(0)]}]}, {"sha": sha(1), "parents": [{"sha": None}]},
                                 {"sha": sha(1), "parents": None}, None])
def test_a_list_that_is_not_all_commits_is_not_read_and_not_kept_for_long(client, shop, github, monkeypatch, odd):
    def with_odd(path, params):
        answer = github(path, params)
        body = [*answer.json()[:-1], odd]
        answer.json = lambda: body
        return answer
    kept = []
    monkeypatch.setattr(release_commits.cache, "set", lambda key, value, ttl: kept.append((value, ttl)))
    monkeypatch.setattr(github_public, "_raw_get", with_odd)
    hear(shop, sha(310))
    assert ask(client, sha(305)).status_code == 409
    assert kept == [({}, release_commits.UNREAD_KEPT_S)]
