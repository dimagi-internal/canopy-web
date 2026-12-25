"""Which way a measure is heading, the agents behind it, and what to do next (`trends.py`, `opportunities.py`)."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.brain import findings
from apps.brain.models import BrainOutput
from apps.dynamic_views import catalog
from apps.events import activity
from apps.pulse import counts, measures, service, trends
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.brain_world import brain_world, member, user
from tests.fixtures.built_once import built_once

User = get_user_model()


def _trend(values, *, partial_last=True, unit="count", better="up"):
    return trends.of(values, [partial_last and i == len(values) - 1 for i in range(len(values))], unit=unit,
                     better=better)


# ---- the word for a trend -----------------------------------------------------------------------------------------

def test_a_trend_averages_the_newest_whole_weeks_against_as_many_before_and_never_the_growing_one():
    assert _trend([10, 10, 10, 14, 14, 14, 1]) == {"verdict": "rising", "tone": "good", "recent": 14, "before": 10,
                                                   "span": 3}


@pytest.mark.parametrize(("values", "kw", "verdict", "tone"), [
    ([18, 18, 18, 15, 15, 12], {}, "falling", "bad"),
    ([29, 29, 28, 51], {"better": "down"}, "rising", "bad"),
    ([10, 10, 20, 20], {"better": ""}, "rising", ""),                    # activity is neither good nor bad
    ([200, 202, 201, 203, 199, 204], {}, "steady", ""),
    ([10, 10, 10, 10, 10, 11], {}, "steady", ""),
    ([3.0, 3.0, 4.5, 4.5], {"unit": "percent", "better": "down"}, "rising", "bad"),
    ([0.20, 0.20, 0.25, 0.25], {"unit": "number", "better": "down"}, "rising", "bad"),   # an error of 0.05 is a lot
    ([0, 0, 0, 0], {}, "steady", ""),
])
def test_it_says_which_way_and_whether_that_is_good(values, kw, verdict, tone):
    got = _trend(values, partial_last=False, **kw)
    assert (got["verdict"], got["tone"]) == (verdict, tone)


def test_too_few_whole_weeks_have_no_trend():
    assert _trend([5, 7]) is None
    assert _trend([None, None, 3]) is None


def test_a_lens_opens_with_a_headline_that_has_a_trend_to_tell():
    def m(key, *, headline=False, trend=None, better="up"):
        return {"key": key, "headline": headline, "trend": trend, "better": better}
    told = {"verdict": "steady"}
    lens = measures.LEARNING
    assert trends.lead(lens, [m("audit", headline=True), m("runs", trend=told, better=""), m("read", trend=told),
                              m("stale", headline=True, trend=told)]) == "stale"
    assert trends.lead(lens, [m("audit", headline=True), m("runs", trend=told, better=""), m("read", trend=told)]) == "read"
    assert trends.lead(lens, [m("runs"), m("audit", headline=True)]) == "audit"


# ---- the agents behind it -----------------------------------------------------------------------------------------

NOW = dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.UTC)


@built_once
def org(db):
    boss, lead_ = (User.objects.create(username=e, email=e) for e in ("boss@x.org", "lead@x.org"))
    root = Workspace.objects.create(slug="acme", display_name="Acme", created_by=boss)
    lab = Workspace.objects.create(slug="acme-lab", display_name="Lab", created_by=boss, parent=root)
    WorkspaceMembership.objects.create(workspace=root, user=boss, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=root, user=lead_, role=WorkspaceMembership.ADMIN)
    return {"boss": boss, "root": root, "lab": lab,
            "hal": Agent.objects.create(slug="hal", name="Hal", workspace=lab, owner=boss),
            "eva": Agent.objects.create(slug="eva", name="Eva", workspace=root, owner=boss)}


def _failed(agent, n, *, at):
    for _ in range(n):
        activity.emit(activity.TURN_FINISHED, workspace=agent.workspace_id, agent=agent, at=at,
                      meta={"status": "failed"})


def _measure(body, key):
    return next(m for lens in body["lenses"] for m in lens["measures"] if m["key"] == key)


def test_whoever_runs_it_all_is_told_which_agents_a_measure_came_from(org):
    week = dt.timedelta(weeks=1)
    _failed(org["hal"], 6, at=NOW - week)
    _failed(org["hal"], 2, at=NOW - 2 * week)
    _failed(org["eva"], 1, at=NOW - week)
    _failed(org["eva"], 9, at=NOW)                                       # the growing week is not counted
    body = service.workspace(org["boss"], org["root"], weeks=3, now=NOW)
    failed = _measure(body, "runs_failed")
    assert failed["trend"]["verdict"] == "rising" and failed["trend"]["tone"] == "bad"
    assert failed["agents"] == [
        {"agent": "hal", "name": "Hal", "href": "/w/acme-lab/agents/hal", "recent": 6.0, "before": 2.0},
        {"agent": "eva", "name": "Eva", "href": "/w/acme/agents/eva", "recent": 1.0, "before": 0.0}]
    assert _measure(body, "failed_pct")["agents"] == failed["agents"]
    assert _measure(body, "tasks_done")["agents"] == []                  # no agent's own number adds up to it


def test_a_member_is_told_no_agent(org):
    viewer = User.objects.create(username="v", email="v@x.org")
    WorkspaceMembership.objects.create(workspace=org["root"], user=viewer, role=WorkspaceMembership.VIEWER)
    _failed(org["eva"], 6, at=NOW - dt.timedelta(weeks=1))
    body = service.workspace(viewer, org["root"], weeks=3, now=NOW)
    assert all(m["agents"] == [] for lens in body["lenses"] for m in lens["measures"])


def test_someone_who_runs_only_part_of_what_is_counted_is_named_no_agent_on_adoption(org):
    mixed = User.objects.create(username="m", email="m@x.org")
    WorkspaceMembership.objects.create(workspace=org["root"], user=mixed, role=WorkspaceMembership.ADMIN)
    other = Workspace.objects.create(slug="acme-shop", display_name="Shop", created_by=org["boss"], parent=org["root"])
    _failed(org["eva"], 6, at=NOW - dt.timedelta(weeks=1))
    real = service._readable
    try:                                                                 # they read the shop without running it
        service._readable = lambda u, r, p: [s for s in real(u, r, p) if p != "logs.read" or s != other.slug]
        body = service.workspace(mixed, org["root"], weeks=3, now=NOW)
    finally:
        service._readable = real
    assert body["scope"] == {"workspaces": 3, "admin_workspaces": 2}
    assert _measure(body, "failed_pct")["agents"] == []                  # the adoption lens counts the shop too
    assert [a["agent"] for a in _measure(body, "runs_failed")["agents"]] == ["eva"]


def test_brains_history_is_read_only_where_the_learning_lens_is_shown(org, monkeypatch):
    calls = []
    monkeypatch.setattr(counts, "_count_brain", lambda *a: calls.append(a[1]))
    service.workspace(org["boss"], org["root"], weeks=2, now=NOW)
    assert len(calls) == 1                                               # one scope, counted once
    calls.clear()
    viewer = User.objects.create(username="v", email="v@x.org")
    WorkspaceMembership.objects.create(workspace=org["root"], user=viewer, role=WorkspaceMembership.VIEWER)
    service.workspace(viewer, org["root"], weeks=2, now=NOW)
    assert calls == []


# ---- what to do next ----------------------------------------------------------------------------------------------

@built_once
def world(db):
    return brain_world()


def _finding(w, title, *, repo="shop", agent="", days=0, status=findings.OPEN, **kw):
    out = BrainOutput.objects.create(
        capability=w["sys"], kind=findings.FINDING, workspace=w["ws"], subject_type="system", subject="acme",
        title=title, status=status, body={"what_happened": "It broke.", "suggested_fix": "Mend it.",
                                          "fix_belongs": {"repo": repo, "agent": agent}}, **kw)
    BrainOutput.objects.filter(pk=out.pk).update(created_at=timezone.now() - dt.timedelta(days=days))
    return out


def _next(u, query=""):
    c = Client()
    c.force_login(u)
    r = c.get(f"/api/w/acme/workspaces/acme/pulse/opportunities{query}")
    assert r.status_code == 200, r.content
    return r.json()


def test_opportunities_are_the_open_findings_you_may_decide_with_what_the_numbers_show(world):
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=world["ws"], owner=world["owner"])
    _failed(hal, 3, at=timezone.now() - dt.timedelta(weeks=1))
    _finding(world, "Plain")
    _finding(world, "About Hal", agent="hal", repo="lab")
    _finding(world, "Old", days=25)
    _finding(world, "Closed", status=findings.DONE)
    got = _next(world["owner"])
    assert got["open"] == 3 and got["places"] == [{"repo": "shop", "open": 2}, {"repo": "lab", "open": 1}]
    said = {o["finding"]["title"]: (o["measure"], o["because"]) for o in got["opportunities"]}
    assert said == {
        "Plain": ("", ""),
        "About Hal": ("runs_failed", "About Hal, which had 3 of the 3 failed runs in the last 3 whole weeks."),
        "Old": ("open_stale", "Waiting 25 days for someone to decide.")}
    assert got["opportunities"][-1]["finding"]["title"] == "Plain"       # what the numbers show comes first
    assert all(o["finding"]["may_set_status"] for o in got["opportunities"])


def test_they_narrow_to_one_place_and_the_counts_stay_whole(world):
    for i in range(7):
        _finding(world, f"Shop {i}")
    _finding(world, "Nowhere", repo="")
    assert len(_next(world["owner"])["opportunities"]) == 5
    assert len(_next(world["owner"], "?limit=20")["opportunities"]) == 8
    nowhere = _next(world["owner"], "?repo=")
    assert [o["finding"]["title"] for o in nowhere["opportunities"]] == ["Nowhere"]
    assert nowhere["open"] == 8 and len(nowhere["places"]) == 2


def test_a_malformed_finding_does_not_break_the_list(world):
    out = _finding(world, "Odd")
    BrainOutput.objects.filter(pk=out.pk).update(body={"facts": ["x", {"object": 3}], "fix_belongs": "shop"})
    assert _next(world["owner"])["places"] == [{"repo": "", "open": 1}]


def test_someone_who_may_not_decide_them_is_offered_none(world):
    _finding(world, "Plain")
    viewer = user("viewer")
    member(viewer, world["ws"], WorkspaceMembership.VIEWER)
    assert _next(viewer) == {"workspace": "acme", "open": 0, "places": [], "opportunities": []}


def test_a_request_that_is_not_the_person_reads_none(world, monkeypatch):
    _finding(world, "Plain")
    monkeypatch.setattr(service.person, "is_person", lambda request: False)
    assert _next(world["owner"])["opportunities"] == []


def test_a_dynamic_view_may_read_the_pulse_and_never_a_findings_words():
    assert {"pulse", "pulse_products"} <= set(catalog.BY_NAME)
    assert not [m for m in catalog.CATALOG if "opportunities" in m.path or "/brain" in m.path]
