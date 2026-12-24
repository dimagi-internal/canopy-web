"""Does learning work for the people it is for (`apps/brain/opinions.py`): what a person says of an output, what happened
after it was done, how right its learner has been at that confidence, and why a target has never run."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.brain import opinions, scorecard
from apps.brain.models import BrainOutput, BrainRun, OutputOpinion
from apps.oauth_server.models import OAuthClient, OAuthGrant
from apps.tokens.models import PersonalToken
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.brain_findings import finding_world
from tests.fixtures.brain_world import brain_world, member

pytestmark = pytest.mark.django_db


@pytest.fixture()
def w():
    return brain_world()


def finding(w, **kw) -> BrainOutput:
    return BrainOutput.objects.create(capability=w["sys"], workspace=w["ws"], kind="finding", subject_type="system",
                                      subject="acme", title="t", **kw)


def say(user, out, useful, **headers):
    c = Client()
    if not headers:
        c.force_login(user)
    return c.put(f"/api/w/acme/brain/outputs/{out.pk}/useful", data=json.dumps({"useful": useful}),
                 content_type="application/json", **headers)


def test_a_person_says_and_takes_back_and_nothing_else_changes(w):
    out = finding(w)
    got = say(w["owner"], out, True).json()
    assert got["useful"] is True and got["may_say_useful"] is True and got["status"] == "open"
    assert say(w["owner"], out, False).json()["useful"] is False
    assert OutputOpinion.objects.get(output=out).useful is False
    assert say(w["owner"], out, None).json()["useful"] is None
    assert not OutputOpinion.objects.exists()


def test_only_someone_who_may_read_it_may_say(w):
    out = finding(w)
    assert say(w["alice"], out, True).status_code == 404                    # a member: a system finding is not hers
    assert not OutputOpinion.objects.exists()


def test_a_token_that_only_speaks_for_a_person_has_no_opinion(w):
    out = finding(w)
    app = OAuthClient.objects.create(client_id="c", client_name="Claude", redirect_uris=[])
    grant = OAuthGrant.objects.create(client=app, user=w["owner"])
    theirs, _ = PersonalToken.create_for_user(user=w["owner"], label="oauth", ttl=dt.timedelta(hours=1), oauth_grant=grant)
    own, _ = PersonalToken.create_for_user(user=w["owner"], label="cli")
    assert say(w["owner"], out, True, HTTP_AUTHORIZATION=f"Bearer {theirs}").status_code == 403
    assert not OutputOpinion.objects.exists()
    assert say(w["owner"], out, True, HTTP_AUTHORIZATION=f"Bearer {own}").status_code == 200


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


def test_the_scorecard_says_who_decided_who_found_it_useful_and_why_one_never_ran():
    w = finding_world()
    target, robot = w["target"], w["op"].user
    card = scorecard.scorecard(w["owner"], "acme", ["acme"], as_person=True)
    assert card["targets"][0]["quiet"]                                       # on, and has never run: it says why
    run = BrainRun.objects.create(capability=w["sys"], subject_type="system", subject="acme", scope="acme",
                                  target=target, state=BrainRun.DONE)
    a = finding(w, run=run, status="done", status_by=robot)
    b = finding(w, run=run, status="dismissed", status_by=w["owner"])
    finding(w, run=run)
    admin = User.objects.create_user("adm", "adm@dimagi.com", "pw")
    member(admin, w["ws"], WorkspaceMembership.ADMIN)
    opinions.say(w["owner"], a, True)
    opinions.say(admin, a, False)
    opinions.say(w["owner"], b, False)
    [t] = scorecard.scorecard(w["owner"], "acme", ["acme"], as_person=True)["targets"]
    assert (t["by_people"], t["useful"], t["not_useful"], t["quiet"]) == (1, 1, 2, "")
