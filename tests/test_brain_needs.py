"""What a finding needs next (`brain.needs`): the one rule behind the Learning page's groups, and the reads they use."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.agents.models import Agent, AgentProject
from apps.brain import needs
from apps.brain.models import BrainOutput
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.brain_world import brain_world

SURE = {"confidence": 0.8, "stakes": "low"}


@pytest.mark.parametrize(("fields", "faded", "want"), [
    ({"judgment": {**SURE, "route": "owner", "question": "Shall we?"}}, False, needs.ANSWER),
    ({"judgment": {"confidence": 0.3, "route": "owner", "question": "Shall we?"}}, False, needs.ANSWER),
    ({"judgment": {**SURE, "route": "act"}}, False, needs.START),
    ({"judgment": {**SURE, "route": "digest"}}, False, needs.START),
    ({"judgment": {"confidence": 0.5, "route": "digest"}}, False, needs.START),
    ({"judgment": {"confidence": 0.49, "route": "digest"}}, False, needs.WAIT),
    ({"judgment": {**SURE, "route": "hold"}}, False, needs.WAIT),
    ({"judgment": {**SURE, "route": "act"}}, True, needs.WAIT),
    ({"judgment": {}}, False, needs.WAIT),
    ({"judgment": {**SURE, "route": "act"}, "status": "accepted"}, False, needs.WORKING),
    ({"kind": "update_draft"}, False, needs.READ),
    ({"kind": "contributor_page"}, True, needs.READ),
    ({"kind": "update_draft", "status": "dismissed"}, False, needs.CLOSED),
    ({"judgment": {**SURE, "route": "owner"}, "status": "done"}, False, needs.CLOSED),
    ({"status": "duplicate"}, False, needs.CLOSED),
])
def test_each_finding_needs_one_thing(fields, faded, want):
    assert needs.of(BrainOutput(**{"kind": "finding", "status": "open", **fields}), faded=faded) == want


@pytest.fixture()
def w(db):
    out = brain_world()

    def make(**kw):
        return BrainOutput.objects.create(**{"capability": out["sys"], "kind": "finding", "workspace": out["ws"],
                                             "subject_type": "system", "subject": "acme", "title": "t", **kw})
    out["make"] = make
    return out


def _list(w, tail=""):
    return {o["id"]: o for o in _as(w["owner"]).get(f"/api/w/acme/brain/outputs/{tail}").json()}


def test_the_list_says_what_each_needs_how_it_ranks_and_what_it_is_about(w):
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=w["ws"], owner=w["owner"])
    ask = w["make"](judgment={**SURE, "route": "owner", "question": "Shall we?", "stakes": "high"},
                    subject_type="agent", subject=str(hal.pk))
    go = w["make"](judgment={**SURE, "route": "act"})
    old = w["make"](judgment={**SURE, "route": "act"}, last_seen_at=timezone.now() - dt.timedelta(days=400))
    got = _list(w)
    assert [got[o.pk]["needs"] for o in (ask, go, old)] == ["answer", "start", "wait"]
    assert got[ask.pk]["rank"] > got[go.pk]["rank"] > 0
    assert got[ask.pk]["about"] == "Hal" and got[go.pk]["about"] == ""


def test_what_an_output_is_about_is_read_once_per_kind(w, django_assert_num_queries):
    projects = [AgentProject.objects.create(workspace=w["ws"], handle=f"p{i}", name=f"P{i}") for i in range(3)]
    rows = [w["make"](subject_type="project", subject=str(p.pk)) for p in projects]
    with django_assert_num_queries(1):
        assert set(needs.about(rows).values()) == {"P0", "P1", "P2"}


def test_live_and_closed_split_the_list_and_one_is_read_by_its_id(w):
    is_open, fixing, done, no = (w["make"](status=s) for s in ("open", "accepted", "done", "dismissed"))
    assert set(_list(w, "?status=live")) == {is_open.pk, fixing.pk}
    assert set(_list(w, "?status=closed")) == {done.pk, no.pk}
    one = _as(w["owner"]).get(f"/api/w/acme/brain/outputs/{done.pk}")
    assert one.status_code == 200 and one.json()["id"] == done.pk and one.json()["needs"] == "closed"
    assert _as(w["alice"]).get(f"/api/w/acme/brain/outputs/{done.pk}").status_code == 404   # not hers to see
