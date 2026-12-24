"""Does learning work for the people it is for (`apps/brain/opinions.py`): what happened after a finding was done, how
right its learner has been at that confidence, who decided it, and why a target has never run."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.brain import opinions, scorecard
from apps.brain.models import BrainOutput, BrainRun
from tests.fixtures.brain_findings import finding_world
from tests.fixtures.brain_world import brain_world

pytestmark = pytest.mark.django_db


@pytest.fixture()
def w():
    return brain_world()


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
