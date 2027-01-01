"""A finding says whether any person has looked at it (`apps/brain/opened.py`): agents' reads never count, nobody is
named, and one about a person says nothing."""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from django.utils import timezone

from apps.brain import findings, fixer, opened
from apps.brain.models import BrainOutput, OutputOpened
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.brain_findings import finding_world, start_run
from tests.fixtures.built_once import built_once
from tests.test_brain_question_keeps_up import _emit, _j

pytestmark = pytest.mark.django_db


@built_once
def w():
    out = finding_world()
    out["sys"].output_kinds = ["finding", "task"]
    out["sys"].save()
    return out


@pytest.fixture()
def out(w):
    run, [src] = start_run(w)
    return _emit(run, src, judged=_j())


def _url(o, rest=""):
    return f"/api/w/acme/brain/outputs/{o.pk}{rest}"


def test_nobody_has_looked_until_a_person_opens_it(w, out):
    owner = _as(w["owner"])
    row = owner.get(_url(out)).json()
    assert row["opened"]["by_a_person"] is False and row["person_said_at"] is None
    for _ in range(2):                                         # opening it again is the same person
        assert owner.post(_url(out, "/opened")).status_code == 204
    row = owner.get(_url(out)).json()
    assert set(row["opened"]) == {"by_a_person", "since"} and row["opened"]["by_a_person"] is True      # not who or when
    assert OutputOpened.objects.count() == 1
    [listed] = [r for r in owner.get("/api/w/acme/brain/outputs/").json() if r["id"] == out.pk]
    assert listed["opened"] == row["opened"]


def test_a_call_that_is_not_the_person_themselves_counts_for_nothing(w, out, monkeypatch):
    monkeypatch.setattr("apps.brain.api_admin.manager_leg_open", lambda request: False)
    monkeypatch.setattr("apps.brain.api_admin.outputs.visible_to", lambda *a, **k: BrainOutput.objects.all())
    assert _as(w["owner"]).post(_url(out, "/opened")).status_code == 204
    assert not OutputOpened.objects.exists()


def test_one_you_cannot_read_is_not_there(w, out):
    assert _as(w["bob"]).post(_url(out, "/opened")).status_code == 404
    assert not OutputOpened.objects.exists()


def test_only_a_persons_own_decision_is_said_to_be_one(w, out):
    findings.set_status(out, "accepted", by=w["owner"], acting={"agent": "echo"})
    assert _as(w["owner"]).get(_url(out)).json()["person_said_at"] is None
    findings.set_status(out, "open", by=w["owner"])
    assert _as(w["owner"]).get(_url(out)).json()["person_said_at"] is not None


def test_it_says_from_when_it_counted_and_nothing_about_a_person(out):
    BrainOutput.objects.filter(pk=out.pk).update(created_at=opened.KEPT_FROM - dt.timedelta(days=9))
    out.refresh_from_db()
    assert opened.shown([out])[out.pk]["since"] == opened.KEPT_FROM
    theirs = SimpleNamespace(pk=7, subject_user_id=3, created_at=timezone.now(), capability=out.capability)
    assert opened.shown([theirs]) == {7: None}


def test_an_agent_sent_to_fix_one_is_not_told_who_looked_or_decided():
    row = fixer.shown({"status_by": "x", "body": {}, "judgment": {}, "source_sessions": [], "person_said_at": timezone.now(), "opened": {"by_a_person": True}})
    assert row["person_said_at"] is None and row["opened"] is None
