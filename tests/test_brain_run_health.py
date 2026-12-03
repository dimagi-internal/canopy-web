"""Run health: how a learning run went at reading what it was served (`health`), told on its target's scorecard and
the runs list, reported by the run itself (`brain_report`) when something stopped it, and raised to its accountable
person while the target's latest run is unhealthy (`alerts_run_health`)."""
from __future__ import annotations

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert
from apps.brain import alerts_run_health, health, reading, runs, sources, targets
from apps.brain.models import BrainRun, LearningConsent
from apps.canopy_sessions.models import Message, Session
from tests.fixtures.brain_world import aim, brain_world, member, user

pytestmark = pytest.mark.django_db


def _chat(ws, who, title):
    s = Session.objects.create(workspace=ws, created_by=who, origin=Session.ORIGIN_WEB, title=title)
    Message.objects.create(session=s, role=Message.USER, turn_index=0, plaintext=f"{title} said this",
                           author={"user_id": who.pk})
    sources.for_session(s)
    return s


@pytest.fixture()
def w():
    out = brain_world()
    out.pop("session").delete()
    ws, owner = out["ws"], out["owner"]
    out["op"] = Agent.objects.create(slug="ada", name="Ada", owner=owner, workspace=ws, user=user("ada_login"))
    member(out["op"].user, ws)
    sys = out["sys"]
    sys.purposes, sys.output_kinds, sys.entry, sys.registered_by, sys.subject_type = (
        ["improve"], ["finding"], "/canopy:brain-learn", owner, "system")
    sys.save()
    sys.operators.set([out["op"]])
    for u in (out["alice"], out["bob"]):
        LearningConsent.objects.create(user=u, classes=["system"])
    out["target"] = aim(sys, ws, by=owner)
    _chat(ws, out["alice"], "one")
    _chat(ws, out["bob"], "two")
    return out


def _start(w):
    run, why = targets.start(w["target"])
    assert run is not None, why
    return run


def _raised():
    alerts.apply_reconcile(alerts_run_health.KIND, alerts_run_health.reconcile(timezone.now()), timezone.now())
    return list(Alert.objects.filter(kind=alerts_run_health.KIND, status=Alert.OPEN))


def test_a_run_whose_pages_never_arrived_is_blind_and_its_accountable_person_is_told(w):
    run = _start(w)
    assert len(reading.read_next(run, limit=5)["sources"]) == 2      # served; the answer is lost on the way
    runs.finish(run, ok=True)
    row = health.of_targets([w["target"].pk])[w["target"].pk]["runs"][0]
    assert (row["health"], row["served"], row["unreceived"]) == (health.BLIND, 2, 2)
    [alert] = _raised()
    assert alert.handler_user_id == w["owner"].pk and "read none of the 2 sessions" in alert.title


def test_a_clean_run_is_ok_and_ends_the_alert(w):
    bad = _start(w)
    reading.read_next(bad, limit=5)
    runs.finish(bad, ok=True)
    assert _raised()
    good = _start(w)                                                   # the two are due again: they were not learned
    page = reading.read_next(good, limit=5)
    assert len(page["sources"]) == 2
    reading.read_next(good, after=page["next_after"], limit=5)
    runs.finish(good, ok=True)
    assert health.of_targets([w["target"].pk])[w["target"].pk]["runs"][0]["health"] == health.OK
    assert _raised() == []


def test_a_run_reports_what_stopped_it_scrubbed_and_it_shows_as_troubled(w):
    run = _start(w)
    page = reading.read_next(run, limit=5)
    reading.read_next(run, after=page["next_after"], limit=5)
    health.report(run, kind="tool", detail="the transcript rail blocked a file ghp_" + "a" * 36, sources=[1])
    runs.finish(run, ok=True)
    row = health.of_targets([w["target"].pk])[w["target"].pk]["runs"][0]
    assert row["health"] == health.TROUBLED and row["problems"][0]["kind"] == "tool"
    assert "ghp_" not in row["problems"][0]["detail"]
    [alert] = _raised()
    assert "reported a problem" in alert.title and "transcript rail blocked" in alert.body


def test_a_report_is_refused_after_the_run_or_of_an_unknown_kind(w):
    run = _start(w)
    with pytest.raises(health.ReportRefusedError):
        health.report(run, kind="mood", detail="x")
    runs.finish(run, ok=True)
    with pytest.raises(health.ReportRefusedError):
        health.report(BrainRun.objects.get(pk=run.pk), kind="read", detail="late")


def test_the_scorecard_lists_a_target_s_runs_with_their_health(w):
    run = _start(w)
    reading.read_next(run, limit=5)
    runs.finish(run, ok=True)
    c = Client()
    c.force_login(w["owner"])
    got = c.get(f"/api/w/{w['ws'].pk}/brain/scorecard").json()
    [t] = [x for x in got["targets"] if x["target"] == w["target"].pk]
    assert t["runs"][0]["health"] == "blind" and t["health"]["blind"] == 1
