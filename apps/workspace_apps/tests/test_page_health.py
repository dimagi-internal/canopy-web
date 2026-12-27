"""Page totals: only a known type, a line and a count are kept; maintainers alone read them; a release that starts
failing is said once, to whoever maintains the app or else its admins."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

import pytest
from django.core import mail
from django.utils import timezone

from apps.attention import alerts
from apps.attention.models import Alert
from apps.embedding.delegation import reaches_app
from apps.workspace_apps import alerts_failing, page_health
from apps.workspace_apps.models import AppInstallation, AppPageTotal, AppRoleGrant, AppVersion
from tests.fixtures.workspace_apps import BASE, J, _client

pytestmark = pytest.mark.django_db

CODE = "function View() {\n  return <div/>;\n}"
APP = {
    "key": "stock", "name": "Stock", "version": "1",
    "collections": {"item": {"read": "member", "public": {"fields": ["name"]}, "fields": {"name": {"type": "text"}}}},
    "actions": {"add": {"role": "member", "op": "create", "collection": "item", "input": ["name"]}},
    "pages": [{"slug": "home", "title": "Home", "audience": "member", "code": CODE},
              {"slug": "out", "title": "Outside", "audience": "public", "code": CODE}],
}


@pytest.fixture()
def stock(world):
    r = _client(world["admin"]).post("/api/workspace-apps/dimagi/", {"manifest": APP}, content_type=J)
    assert r.status_code == 201, r.content
    return AppInstallation.objects.get(workspace_id="dimagi", key="stock")


def _say(client, url=f"{BASE}/stock/opened", **body):
    r = client.post(url, json.dumps({"page": "home", **body}), content_type=J)
    assert r.status_code == 200, r.content
    return r.json()["recorded"]


def _rows(inst):
    return sorted(AppPageTotal.objects.filter(installation=inst).values_list("page", "version", "error", "line", "count"))


def test_it_keeps_a_type_a_line_and_a_count_and_nothing_else(stock, world):
    c = _client(world["viewer"])
    for _ in range(2):
        assert _say(c, version=1, opened=True)
        assert _say(c, version=1, error="TypeError", line=2)
    assert _say(c, version=1, error="Ada Lovelace", line=99, message="secret", stack="secret")
    assert _rows(stock) == [("home", 1, "", 0, 2), ("home", 1, "Error", 0, 1), ("home", 1, "TypeError", 2, 2)]
    fields = {f.name for f in AppPageTotal._meta.get_fields()}
    assert fields == {"id", "installation", "version", "page", "day", "error", "line", "count"}


def test_what_it_will_not_count(stock, world):
    c = _client(world["viewer"])
    assert not _say(c, page="nope", opened=True)
    assert not _say(c, version=7, opened=True)
    assert c.post(f"{BASE}/stock/opened", json.dumps({"page": "home", "error": "x" * 41}), content_type=J).status_code == 422
    r = _client(world["outsider"]).post(f"{BASE}/stock/opened", json.dumps({"page": "home", "opened": True}), content_type=J)
    assert r.status_code in (403, 404)
    assert _rows(stock) == []


def test_many_different_errors_count_together(stock, world, monkeypatch):
    monkeypatch.setattr(page_health, "MAX_KINDS", 2)
    c = _client(world["viewer"])
    for kind in ("TypeError", "RangeError", "SyntaxError", "URIError", "TypeError"):
        _say(c, error=kind, line=1)
    assert _rows(stock) == [("home", 1, "Error", 0, 2), ("home", 1, "RangeError", 1, 1), ("home", 1, "TypeError", 1, 2)]


def test_one_person_can_only_say_so_much(stock, world, monkeypatch):
    monkeypatch.setattr(page_health, "PER_HOUR", 2)
    c = _client(world["viewer"])
    assert [_say(c, opened=True) for _ in range(3)] == [True, True, False]


def test_an_encrypted_app_keeps_no_line(stock, world):
    stock.manifest["collections"]["item"]["encrypted"] = True
    stock.save()
    _say(_client(world["viewer"]), error="TypeError", line=2)
    assert _rows(stock) == [("home", 1, "TypeError", 0, 1)]


def test_a_visitor_counts_on_a_public_page_only(stock, world):
    url = "/api/public-apps/dimagi/stock/opened"
    assert _client().post(url, json.dumps({"page": "out", "opened": True}), content_type=J).status_code == 404
    AppInstallation.objects.filter(pk=stock.pk).update(public=True)
    assert _say(_client(), url, page="out", opened=True, version=55)
    assert not _say(_client(), url, page="home", opened=True)
    assert _rows(stock) == [("out", 1, "", 0, 1)]


def test_only_maintainers_and_admins_read_the_totals(stock, world):
    _say(_client(world["viewer"]), opened=True)
    _say(_client(world["viewer"]), error="TypeError", line=2)
    url = f"{BASE}/stock/page-health"
    assert _client(world["viewer"]).get(url).status_code == 403
    body = _client(world["admin"]).get(url).json()
    assert [(p["page"], p["opened"], p["errors"]) for p in body["pages"]] == [("home", 1, 1), ("out", 0, 0)]
    assert [(e["error"], e["line"], e["version"], e["times"]) for e in body["errors"]] == [("TypeError", 2, 1, 1)]
    assert world["viewer"].email not in json.dumps(body)
    AppRoleGrant.objects.create(installation=stock, user=world["viewer"], role="maintainer")
    assert _client(world["viewer"]).get(url).status_code == 200


def _count(inst, version, *, opened, failed, page="home"):
    day = timezone.now().date()
    AppPageTotal.objects.create(installation=inst, version=version, page=page, day=day, count=opened)
    if failed:
        AppPageTotal.objects.create(installation=inst, version=version, page=page, day=day, error="TypeError", line=2,
                                    count=failed)


def _release(inst):
    old = inst.live
    new = AppVersion.objects.create(installation=inst, number=old.number + 1, template_version=old.template_version,
                                    status=AppVersion.PUBLISHED, published_at=timezone.now())
    AppVersion.objects.filter(pk=old.pk).update(status=AppVersion.SUPERSEDED)
    inst.live = new
    inst.save()
    return new


@pytest.mark.parametrize("before, after, says", [
    ((10, 0), (10, 4), ["home"]),   # it began with this version
    ((10, 4), (10, 4), []),         # it was already so
    ((10, 1), (10, 4), ["home"]),   # much worse than it was
    ((10, 0), (10, 2), []),         # too few to say
    ((10, 0), (100, 4), []),        # rare
    (None, (10, 4), []),            # nothing was counted before, so nobody can say
])
def test_when_a_release_is_failing(stock, before, after, says):
    if before:
        _count(stock, 1, opened=before[0], failed=before[1])
    _release(stock)
    _count(stock, 2, opened=after[0], failed=after[1])
    assert page_health.failing(stock) == says


def _tick():
    now = timezone.now()
    alerts.apply_reconcile(alerts_failing.KIND, alerts_failing.reconcile(now), now)


@pytest.fixture()
def bad_release(stock):
    _count(stock, 1, opened=10, failed=0)
    _release(stock)
    _count(stock, 2, opened=10, failed=5)
    return stock


def test_the_maintainer_is_told_once(bad_release, world, django_capture_on_commit_callbacks):
    AppRoleGrant.objects.create(installation=bad_release, user=world["editor"], role="maintainer")
    for _ in range(3):
        with django_capture_on_commit_callbacks(execute=True):
            _tick()
        AppPageTotal.objects.filter(error="").update(count=1000)  # a quiet spell does not end and restart it
    alert = Alert.objects.get(kind=alerts_failing.KIND)
    assert (alert.status, alert.handler_user) == (Alert.OPEN, world["editor"])
    assert [m.to for m in mail.outbox] == [[world["editor"].email]]
    assert "“Home”" in alert.body
    assert [a.id for a in alerts_failing.actions(alert, world["editor"])] == ["open", "dismiss"]
    assert alerts_failing.actions(alert, world["viewer"]) == []

    _release(bad_release)
    _tick()
    alert.refresh_from_db()
    assert alert.status == Alert.RESOLVED


def test_with_no_maintainer_the_admins_are_told_once(bad_release, world, django_capture_on_commit_callbacks):
    for _ in range(2):
        with django_capture_on_commit_callbacks(execute=True):
            _tick()
    told = sorted(m.to[0] for m in mail.outbox)
    assert world["admin"].email in told and world["viewer"].email not in told and len(told) == len(set(told))


def test_old_totals_go(stock):
    _count(stock, 1, opened=1, failed=1)
    AppPageTotal.objects.filter(error="").update(day=timezone.now().date() - page_health.KEEP - dt.timedelta(days=1))
    assert page_health.forget() == 1
    assert AppPageTotal.objects.count() == 1


def test_a_page_on_a_host_site_is_counted_too_and_reads_no_totals():
    assert reaches_app("POST", "/api/workspace-apps/dimagi/stock/opened", "dimagi/stock")
    assert reaches_app("POST", "/api/workspace-apps/dimagi/stock/actions/add/create-many", "dimagi/stock")
    assert not reaches_app("GET", "/api/workspace-apps/dimagi/stock/page-health", "dimagi/stock")


def test_the_browser_and_the_server_know_the_same_types():
    ts = (Path(__file__).resolve().parents[3] / "frontend/src/workspaceApps/pageReport.ts").read_text()
    listed = re.search(r"export const TYPES = \[(.*?)\]", ts, re.S).group(1)
    assert set(re.findall(r"'(\w+)'", listed)) == page_health.TYPES
