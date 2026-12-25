"""Random audits: Brain judged on samples nobody chose. The draw is uniform, reproducible and limited to what the
labeller may already see; a label is blind (the API never shows the learner's confidence or what it found in a session);
and Pulse's estimates weight each label by the frame it was drawn from."""
from __future__ import annotations

import datetime as dt

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.brain import audits, findings, targets
from apps.brain.models import BrainAudit, BrainOutput, BrainRun, OutputLineage
from apps.canopy_sessions.models import SessionParticipant
from apps.events import activity
from apps.events.models import Activity
from apps.pulse import measures, weeks
from apps.pulse.counts import count
from tests.fixtures.brain_world import brain_world, member, user
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def w():
    out = brain_world()
    login = user("ada-login")
    member(login, out["ws"])
    out["ada"] = Agent.objects.create(slug="ada", name="Ada", workspace=out["ws"], owner=out["owner"], user=login)
    out["sys"].operators.set([out["ada"]])
    out["sys"].registered_by = out["owner"]
    out["sys"].enabled = True
    out["sys"].save()
    out["target"] = targets.add(out["sys"], workspace=out["ws"], by=out["owner"], operator="ada")
    # The labeller judges only sessions they may read: make the owner one of the session's people.
    SessionParticipant.objects.create(session=out["session"], user=out["owner"])
    out["run"] = BrainRun.objects.create(capability=out["sys"], subject_type="system", subject="acme", purpose="learn",
                                         scope="acme", target=out["target"], state=BrainRun.DONE,
                                         finished_at=timezone.now())
    return out


def _finding(w, i, confidence=0.8, body=None):
    return BrainOutput.objects.create(capability=w["sys"], kind=findings.FINDING, workspace=w["ws"], run=w["run"],
                                      subject_type="system", subject="acme", title=f"finding {i}",
                                      body=body or {"type": "friction", "what_happened": f"it broke {i}"},
                                      judgment={"confidence": confidence, "stakes": "low", "route": "act"})


def test_the_draw_is_uniform_reproducible_once_a_week_and_weighted_by_its_frame(w):
    for i in range(12):
        _finding(w, i)
    assert audits.draw() == audits.FINDINGS_PER_WEEK
    drawn = sorted(BrainAudit.objects.values_list("output_id", flat=True))
    assert audits.draw() == 0                                               # once a week per target
    a = BrainAudit.objects.first()
    assert (a.frame, a.drawn, a.kind, a.labeller_id) == (12, 5, "finding", w["owner"].pk)
    BrainAudit.objects.all().delete()
    assert audits.draw() == audits.FINDINGS_PER_WEEK
    assert sorted(BrainAudit.objects.values_list("output_id", flat=True)) == drawn   # the same seed, the same draw


def test_a_session_the_labeller_may_not_read_is_never_drawn(w):
    SessionParticipant.objects.filter(session=w["session"], user=w["owner"]).delete()
    w["run"].reads.create(source=w["source"])
    audits.draw()
    assert not BrainAudit.objects.filter(kind="session").exists()


def test_a_session_audit_hides_what_the_learner_found_and_a_label_is_once_and_closed(w):
    w["run"].reads.create(source=w["source"])
    f = _finding(w, 1)
    OutputLineage.objects.create(output_kind="brain.output", output_id=str(f.pk), source=w["source"], cited=True,
                                 participant_scope=[])
    audits.draw()
    s = BrainAudit.objects.get(kind="session")
    assert s.learner_types == ["friction"]
    with pytest.raises(audits.AuditError):
        audits.label(s, by=w["alice"], verdict="none")                     # only its labeller
    with pytest.raises(audits.AuditError):
        audits.label(s, by=w["owner"], verdict="right")                    # a finding's verdict
    with pytest.raises(audits.AuditError):
        audits.label(s, by=w["owner"], verdict="issues", issue_types=["vibes"])   # a closed vocabulary
    audits.label(s, by=w["owner"], verdict="issues", issue_types=["friction", "wrong_fact"])
    with pytest.raises(audits.AuditError):
        audits.label(s, by=w["owner"], verdict="none")                     # once
    fact = Activity.objects.get(kind=activity.BRAIN_AUDIT_LABELLED)
    assert fact.meta["issue_types"] == ["friction", "wrong_fact"] and fact.meta["learner_types"] == ["friction"]
    assert findings.OPEN == BrainOutput.objects.get(pk=f.pk).status          # an audit never decides a finding


def test_the_labeller_is_never_shown_the_confidence_or_what_the_learner_found(w):
    w["run"].reads.create(source=w["source"])
    _finding(w, 1, confidence=0.93)
    audits.draw()
    c = Client()
    c.force_login(w["owner"])
    body = c.get("/api/w/acme/brain/audits").json()
    text = str(body)
    assert {p["kind"] for p in body["pending"]} == {"finding", "session"}
    assert "0.93" not in text and "confidence" not in text and "learner_types" not in text
    finding = next(p for p in body["pending"] if p["kind"] == "finding")
    r = c.post(f"/api/w/acme/brain/audits/{finding['id']}/label", {"verdict": "wrong"}, content_type="application/json")
    assert r.status_code == 200, r.content
    other = Client()
    other.force_login(w["alice"])
    assert other.get("/api/w/acme/brain/audits").json()["pending"] == []


def test_pulse_estimates_precision_recall_incidence_and_calibration_from_weighted_labels(w):
    now = dt.datetime(2026, 12, 17, 12, tzinfo=dt.UTC)
    at = now - dt.timedelta(days=1)

    def label(meta):
        activity.emit(activity.BRAIN_AUDIT_LABELLED, workspace="acme", at=at, ref=f"x{Activity.objects.count()}",
                      meta=meta)

    label({"kind": "finding", "verdict": "right", "weight": 3.0, "confidence": 0.9})
    label({"kind": "finding", "verdict": "wrong", "weight": 1.0, "confidence": 0.8})
    label({"kind": "finding", "verdict": "unsure", "weight": 5.0, "confidence": 0.5})       # counts nowhere
    label({"kind": "session", "verdict": "issues", "weight": 2.0,
           "issue_types": ["friction", "wrong_fact"], "learner_types": ["friction", "design"]})
    label({"kind": "session", "verdict": "none", "weight": 2.0, "issue_types": [], "learner_types": []})
    c = count(["acme"], weeks.recent(1, now=now))[weeks.recent(1, now=now)[0].key]
    m = measures.BY_KEY
    assert m["audit_precision_pct"].value(c, None) == 75.0            # 3 right of 4 weighted
    assert m["audit_recall_pct"].value(c, None) == 50.0               # caught friction, missed wrong_fact
    assert m["audit_incidence"].value(c, None) == 1.0                 # 4 weighted problems over 4 weighted sessions
    assert m["audit_brier"].value(c, None) == round((3 * 0.01 + 1 * 0.64) / 4, 3)


def test_a_later_week_draws_only_what_was_never_audited_and_weights_by_that(w):
    for i in range(12):
        _finding(w, i)
    assert audits.draw() == audits.FINDINGS_PER_WEEK
    later = timezone.now() + dt.timedelta(days=7)
    assert audits.draw(now=later) == audits.FINDINGS_PER_WEEK
    second = BrainAudit.objects.filter(week=audits.monday(later), kind="finding")
    assert {(a.frame, a.drawn) for a in second} == {(12 - audits.FINDINGS_PER_WEEK, audits.FINDINGS_PER_WEEK)}
    assert BrainAudit.objects.filter(kind="finding").values("output_id").distinct().count() == 2 * audits.FINDINGS_PER_WEEK
    assert set(second.values_list("target_id", flat=True)) == {w["target"].pk}
