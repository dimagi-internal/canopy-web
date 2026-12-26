"""Does learning work for the people it is for (`apps/brain/opinions.py`): what happened after a finding was done, how
right its learner has been at that confidence, who decided it, and why a target has never run."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.brain import fixes, opinions, scorecard, sources
from apps.brain.models import BrainOutput, BrainRun, OutputLineage
from apps.canopy_sessions.models import Session
from tests.fixtures.brain_findings import finding_world
from tests.fixtures.brain_world import brain_world

pytestmark = pytest.mark.django_db

w = pytest.fixture(brain_world)


def finding(w, **kw) -> BrainOutput:
    return BrainOutput.objects.create(capability=w["sys"], workspace=w["ws"], kind="finding", subject_type="system",
                                      subject="acme", title="t", **kw)


def test_done_is_not_the_same_as_stopped(w):
    now = timezone.now()
    fresh = finding(w, status="done", status_at=now - dt.timedelta(days=2))
    old = finding(w, status="done", status_at=now - dt.timedelta(days=30))
    back = finding(w, status="done", status_at=now - dt.timedelta(days=30))
    finding(w, recurs_of=back)
    gone = finding(w, status="done", status_at=now - dt.timedelta(days=30))
    finding(w, recurs_of=gone, state=BrainOutput.WITHDRAWN)                  # withdrawn: it says nothing any more
    still = finding(w)
    assert opinions.after([fresh, old, back, gone, still], now) == {
        fresh.pk: "watching", old.pk: "quiet", back.pk: "came_back", gone.pk: "quiet"}


def test_how_right_it_has_been_when_this_sure(w):
    def scored(*held):
        finding(w, judgment={"scored": [{"confidence": 0.95, "held": h} for h in held]})

    sure, unsure = finding(w, judgment={"confidence": 0.95}), finding(w, judgment={"confidence": 0.55})
    top = finding(w, judgment={"confidence": 1.0})
    scored(True, False, True, True)
    assert opinions.records(w["owner"], [sure, unsure], as_person=True) == {}                 # four say nothing
    scored(False)
    got = opinions.records(w["owner"], [sure, unsure, top], as_person=True)
    assert got == {sure.pk: {"held": 3, "checked": 5}, top.pk: {"held": 3, "checked": 5}}


def test_the_scorecard_says_who_decided_and_why_one_never_ran():
    w = finding_world()
    target, robot = w["target"], w["op"].user
    card = scorecard.scorecard(w["owner"], "acme", ["acme"], as_person=True)
    assert card["targets"][0]["quiet"]                                       # on, and has never run: it says why
    run = BrainRun.objects.create(capability=w["sys"], subject_type="system", subject="acme", scope="acme",
                                  target=target, state=BrainRun.DONE)
    finding(w, run=run, status="done", status_by=robot)
    finding(w, run=run, status="dismissed", status_by=w["owner"])
    finding(w, run=run)
    [t] = scorecard.scorecard(w["owner"], "acme", ["acme"], as_person=True)["targets"]
    assert (t["by_people"], t["quiet"]) == (1, "")


def _cites(w, out, *, began):
    """`out` cites a session of its own that began at `began`."""
    s = Session.objects.create(workspace=w["ws"], created_by=w["owner"], title="s", origin=Session.ORIGIN_WEB)
    Session.objects.filter(pk=s.pk).update(created_at=began)
    src = sources.for_session(s)
    OutputLineage.objects.create(output_kind="brain.output", output_id=str(out.pk), source=src, cited=True)


def test_only_what_happened_with_the_fix_in_place_says_it_did_not_hold(w):
    now = timezone.now()
    at = now - dt.timedelta(days=30)
    before, since = finding(w, status="done", status_at=at), finding(w, status="done", status_at=at)
    _cites(w, finding(w, recurs_of=before), began=at - dt.timedelta(days=2))      # read later, but it began before the fix
    _cites(w, finding(w, recurs_of=since), began=at + dt.timedelta(days=3))

    def checked(held, days):
        return finding(w, status="done", status_at=at,
                       judgment={"scored": [{"held": held, "at": (at + dt.timedelta(days=days)).isoformat()}]})

    held, missed, early = checked(True, 9), checked(False, 9), checked(False, -3)
    assert opinions.after([before, since, held, missed, early], now) == {
        before.pk: "quiet", since.pk: "came_back", held.pk: "quiet", missed.pk: "came_back", early.pk: "quiet"}


def test_the_next_fix_is_told_what_was_tried():
    w = finding_world()

    def pr(n):
        return {"kind": "pr", "url": f"https://github.com/acme/relay/pull/{n}"}

    first = finding(w, status="done", fix_refs=[pr(1)])
    second = finding(w, status="done", fix_refs=[pr(2)], recurs_of=first)
    third, new = finding(w, recurs_of=second), finding(w)
    assert opinions.tried([first, third, new]) == {third.pk: [pr(2), pr(1)]}
    said = fixes.brief(third, w["owner"], w["op"], fixes.FIX)
    assert "pull/2" in said and "make a different one" in said
    assert "Fixed before by" not in fixes.brief(new, w["owner"], w["op"], fixes.FIX)
