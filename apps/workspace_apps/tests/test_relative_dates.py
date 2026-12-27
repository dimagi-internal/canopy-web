"""Made-up dates that count from the day the test copy was made (`relative_dates.py`), in a draft and in practice."""
from __future__ import annotations

import copy
import datetime as dt

import pytest
from django.utils import timezone

from apps.workspace_apps import manifest as mf
from apps.workspace_apps import relative_dates
from apps.workspace_apps.models import AppInstallation, AppPractice, AppVersion
from tests.fixtures.workspace_apps import BASE, J, _client

pytestmark = pytest.mark.django_db
V = f"{BASE}/visits"

APP = {
    "key": "visits", "name": "Visits", "version": "1",
    "roles": {"keeper": {"capability": "members.manage"}},
    "settings": {"project": {"type": "text", "label": "Project", "default": "x"}},
    "collections": {
        "visit": {"fields": {"on": {"type": "date"}, "slots": {"type": "json"}, "note": {"type": "text"}}},
        "secret": {"encrypted": True, "read": "keeper", "fields": {"on": {"type": "date"}}},
    },
    "actions": {
        "add": {"collection": "visit", "op": "create", "role": "member", "input": ["on"]},
        "hide": {"collection": "secret", "op": "create", "role": "keeper", "input": ["on"]},
    },
    "pages": [{"slug": "home", "title": "Home", "code": "function View(){return <Card>one</Card>}"}],
    "connections": [{"provider": "salesforce", "as": "viewer", "reads": [{"method": "GET", "path": "query"}], "writes": []}],
    "ai": {"purpose": "Sums up visits."},
    "tasks": {"project_setting": "project", "read": "member", "actions": {"done": {"role": "member", "do": "done"}}},
    "fixtures": {
        "visit": [{"on": "$today+14", "slots": [{"at": "$today+1T09:00:00Z"}], "note": "from $today+1 on"},
                  {"on": "2026-01-31"}],
        "secret": [{"on": "$today-3"}],
    },
    "samples": {
        "tasks": [{"title": "Call", "due": "$today"}],
        "ai": [{"answer": {"json": {"next": "$today+2"}}}],
        "connections": [{"provider": "salesforce", "method": "GET", "path": "query",
                         "answer": {"body": {"start": "$today+1T09:30:00+01:00"}}}],
    },
    "scenarios": [{"name": "a visit is added", "steps": [
        {"act": "add", "input": {"on": "$today+20"}},
        {"expect": {"collection": "visit", "where": {"on": {"gte": "$today"}}, "count": 2}}]}],
}


def _day(n=0, since=None):
    return ((since or timezone.localdate()) + dt.timedelta(days=n)).isoformat()


def _seen(client, **where):
    """What a page of the test copy is told, wherever it asks."""
    app = client.get(V, where).json()
    visit = next(r for r in client.get(f"{V}/query", {"collection": "visit", **where}).json() if r.get("note"))
    q = "&".join(f"{k}={v}" for k, v in where.items())
    said = client.post(f"{V}/ai/complete?{q}", {"model": "fast", "messages": [{"role": "user", "content": "hi"}],
                                       "json_schema": {"type": "object"}}, content_type=J)
    assert said.status_code == 200, said.content
    return {"record": visit["on"], "in_json": visit["slots"][0]["at"], "words": visit["note"],
            "sealed": app["page_records"]["secret"][0]["on"], "task": app["samples"]["tasks"][0]["due"],
            "event": app["samples"]["connections"][0]["answer"]["body"]["start"], "ai": said.json()["json"]["next"]}


def _want(since):
    return {"record": _day(14, since), "in_json": _day(1, since) + "T09:00:00Z", "words": "from $today+1 on",
            "sealed": _day(-3, since), "task": _day(0, since), "event": _day(1, since) + "T09:30:00+01:00",
            "ai": _day(2, since)}


@pytest.fixture()
def visits(world):
    r = _client(world["admin"]).post(f"{BASE}/", {"manifest": copy.deepcopy(APP)}, content_type=J)
    assert r.status_code == 201, r.content
    return AppInstallation.objects.get(workspace_id="dimagi", key="visits")


@pytest.mark.parametrize("kind", ["draft", "practice"])
def test_every_made_up_date_counts_from_the_day_the_copy_was_made(world, visits, kind):
    admin = _client(world["admin"])
    if kind == "draft":
        r = admin.post(f"{V}/draft", {"manifest": {**APP, "version": "2"}}, content_type=J)
        assert r.status_code == 201 and r.json()["review"]["checks"]["ok"], r.content
    else:
        r = admin.post(f"{V}/practice", {}, content_type=J)
    copy_id, today = r.json()["id"], timezone.localdate()
    assert _seen(admin, **{kind: copy_id}) == _want(today)
    # Opened again after midnight, its answers still agree with its records.
    row = {"draft": AppVersion, "practice": AppPractice}[kind].objects.filter(pk=copy_id)
    row.update(created_at=timezone.now() - dt.timedelta(hours=11))
    made = timezone.localdate(row.get().created_at)
    assert _seen(admin, **{kind: copy_id})["task"] == made.isoformat()
    # The manifest keeps the words, and the live app is told nothing.
    assert AppInstallation.objects.get(pk=visits.pk).manifest["fixtures"]["visit"][0]["on"] == "$today+14"
    assert admin.get(V).json()["samples"] is None


@pytest.mark.parametrize("change, where", [
    (lambda m: m["fixtures"]["visit"][1].update(on="$today + 1"), "fixtures.visit[1].on"),
    (lambda m: m["fixtures"]["visit"][1].update(on="$today+1T09:00:00Z"), "takes no time"),
    (lambda m: m["fixtures"]["visit"][1].update(slots=[{"at": "$todayT25:00"}]), "fixtures.visit[1].slots[0].at"),
    (lambda m: m["samples"]["tasks"][0].update(due="$today+10000"), "samples.tasks[0].due"),
    (lambda m: m["samples"]["tasks"][0].update(due="$today+1T09:00"), "samples.tasks[0].due"),
    (lambda m: m["samples"]["connections"][0]["answer"].update(body=["$tomorrow", "$today1"]), "answer.body[1]"),
    (lambda m: m["scenarios"][0]["steps"][0]["input"].update(on="$today+x"), "scenarios[0].steps[0].input.on"),
])
def test_a_misspelt_one_is_refused_by_name(change, where):
    m = copy.deepcopy(APP)
    change(m)
    with pytest.raises(ValueError) as exc:
        mf.validate(m)
    assert where in str(exc.value)


def test_the_furthest_ones_are_real_dates():
    assert relative_dates.resolve(["$today-9999", "$today+9999"], dt.date(2026, 1, 1)) == ["1998-08-17", "2053-05-18"]
