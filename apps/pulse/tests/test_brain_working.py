"""Is Brain working? The measurement under it: exact bounds, the shadow auto-decider, the weekly review, Brain's facts
and the Learning lens. Brain is judged by these, so they are held to the arithmetic here."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.brain import autodecide, bounds, facts, findings, review
from apps.brain.models import BrainOutput, BrainRun, OutputLineage
from apps.events import activity
from apps.events.models import Activity
from apps.pulse import measures, weeks
from apps.pulse.counts import count
from tests.fixtures.brain_world import brain_world

pytestmark = pytest.mark.django_db
NOW = dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.UTC)


# ---- bounds ----------------------------------------------------------------------------------------------------

def test_bounds_are_exact_and_conservative():
    assert bounds.clopper_pearson_upper(0, 0) == 1.0 and bounds.wilson_lower(0, 0) == 0.0
    # no disagreement in 100 decisions still allows up to ~3% (the rule of three: 3/n)
    assert 0.028 < bounds.clopper_pearson_upper(0, 100) < 0.031
    # 5 disagreements in 100: the bound sits near 10.2%, so 100 decisions with 5 misses do NOT open a 10% gate
    assert 0.10 < bounds.clopper_pearson_upper(5, 100) < 0.11
    assert bounds.clopper_pearson_upper(2, 100) < 0.10
    # 9 of 10 right is not "90%": the lower bound is far below
    assert bounds.wilson_lower(9, 10) < 0.6
    assert bounds.wilson_lower(95, 100) > 0.88


# ---- the shadow auto-decider -----------------------------------------------------------------------------------

def _finding(w, *, confidence=0.8, stakes="low", route="act", seen=1, status="open", created=None, **kw):
    out = BrainOutput.objects.create(
        capability=w["sys"], kind=findings.FINDING, workspace=w["ws"], subject_type="system", subject="acme",
        title="t", body={"type": "friction"}, seen=seen, status=status,
        judgment={"confidence": confidence, "stakes": stakes, "route": route}, **kw)
    if created is not None:
        BrainOutput.objects.filter(pk=out.pk).update(created_at=created, last_seen_at=created)
        out.refresh_from_db()
    return out


def _cite(out, sources_people):
    for src, people in sources_people:
        OutputLineage.objects.create(output_kind="brain.output", output_id=str(out.pk), source=src, cited=True,
                                     participant_scope=people)


def _calibrate(w, *, accepted, dismissed, confidence=0.8):
    for i in range(accepted + dismissed):
        _finding(w, confidence=confidence, status=findings.ACCEPTED if i < accepted else findings.DISMISSED)


def test_a_finding_is_proposed_for_acceptance_only_when_its_confidence_band_has_earned_it():
    w = brain_world()
    out = _finding(w, seen=3)
    _cite(out, [(w["source"], [w["alice"].pk, w["bob"].pk])])
    reach = findings.breadth([out])[out.pk]
    assert reach == {"sessions": 1, "people": 2}
    assert autodecide.propose(out, reach) == ("", "")              # one session is not a pattern
    reach = {"sessions": 2, "people": 2}
    assert autodecide.propose(out, reach) == ("", "")              # the band has no record yet
    _calibrate(w, accepted=19, dismissed=1)
    assert autodecide.propose(out, reach) == ("", "")              # 19/20: lower bound ~0.76, below 0.85
    _calibrate(w, accepted=40, dismissed=0)
    assert autodecide.propose(out, reach, {}) == ("accept", "calibrated-low-stakes")
    high = _finding(w, seen=3, stakes="high")
    assert autodecide.propose(high, reach, {}) == ("", "")          # high stakes never decide themselves
    owner = _finding(w, seen=3, route="owner")
    assert autodecide.propose(owner, reach, {}) == ("", "")         # only a person can decide it


def test_a_faded_finding_seen_once_is_proposed_for_dismissal():
    w = brain_world()
    old = _finding(w, created=timezone.now() - dt.timedelta(days=60))
    assert autodecide.propose(old, {"sessions": 1, "people": 1}) == ("dismiss", "stale-single-sighting")
    fresh = _finding(w)
    assert autodecide.propose(fresh, {"sessions": 1, "people": 1}) == ("", "")


def test_the_sweep_records_proposals_changes_nothing_and_agreement_is_measured_from_decisions():
    w = brain_world()
    old = _finding(w, created=timezone.now() - dt.timedelta(days=60))
    assert autodecide.sweep() == 1 and autodecide.sweep() == 0          # idempotent
    old.refresh_from_db()
    assert old.status == findings.OPEN and old.shadow["would"] == "dismiss"
    assert Activity.objects.filter(kind=activity.BRAIN_FINDING_SHADOWED).count() == 1
    findings.set_status(old, findings.DISMISSED, by=w["owner"])
    decided = Activity.objects.get(kind=activity.BRAIN_FINDING_DECIDED)
    assert decided.meta["shadow"] == "dismiss" and decided.meta["agreed"] is True
    [row] = autodecide.agreement()
    assert row == {"would": "dismiss", "type": "friction", "decided": 1, "agreed": 1,
                   "disagreement_upper": row["disagreement_upper"], "gate_open": False}
    assert row["disagreement_upper"] > 0.9                                 # one decision proves nothing


# ---- Brain's facts ---------------------------------------------------------------------------------------------

def test_done_merge_and_prediction_are_recorded_once_each():
    w = brain_world()
    a, b = _finding(w), _finding(w)
    findings.set_status(a, findings.ACCEPTED, by=w["owner"])
    findings.set_status(a, findings.DONE, by=w["owner"])
    findings.merge(a, b, by=w["owner"])
    kinds = list(Activity.objects.order_by("at").values_list("kind", "meta"))
    assert [k for k, _ in kinds].count(activity.BRAIN_FINDING_DECIDED) == 2      # a's first decision, b merged
    assert [k for k, _ in kinds].count(activity.BRAIN_FINDING_DONE) == 1
    merged = next(m for k, m in kinds if k == activity.BRAIN_FINDING_DECIDED and m["to"] == "duplicate")
    assert merged["type"] == "friction"
    facts.prediction_checked(a, held=True, confidence=0.7)
    assert Activity.objects.get(kind=activity.BRAIN_PREDICTION_CHECKED).meta["held"] is True


def test_a_finished_run_says_how_much_it_read_and_whose_words_were_in_it():
    w = brain_world()
    run = BrainRun.objects.create(capability=w["sys"], subject_type="system", subject="acme", purpose="p",
                                  scope="acme", state=BrainRun.DONE, finished_at=timezone.now())
    run.reads.create(source=w["source"])
    fact = facts.run_finished(run, ok=True)
    assert fact.meta["read"] == 1 and set(fact.meta["people"]) == {str(w["alice"].pk), str(w["bob"].pk)}


# ---- the Learning lens -----------------------------------------------------------------------------------------

def _fact(kind, at, ref="", meta=None):
    return activity.emit(kind, workspace="acme", at=at, ref=ref, meta=meta or {})


def test_the_learning_lens_counts_the_open_backlog_stale_findings_fixes_that_held_and_coverage():
    brain_world()
    shown = weeks.recent(2, now=NOW)             # weeks of 7 Dec and 14 Dec
    # raised long ago and never decided: open and stale at both weeks' ends
    _fact(activity.BRAIN_FINDING_RAISED, NOW - dt.timedelta(days=60), "brain-output:1")
    # raised and decided in the first week: open at neither end
    _fact(activity.BRAIN_FINDING_RAISED, NOW - dt.timedelta(days=9), "brain-output:2")
    _fact(activity.BRAIN_FINDING_DECIDED, NOW - dt.timedelta(days=8), "brain-output:2:accepted",
          {"age_days": 1, "shadow": "accept", "agreed": True})
    # two fixes done 34 days before the last week began; one came back within 30 days
    last_start = shown[-1].start
    for pk in (3, 4):
        _fact(activity.BRAIN_FINDING_DONE, last_start - dt.timedelta(days=34), f"brain-output:{pk}:done:x",
              {"output": pk})
    _fact(activity.BRAIN_FINDING_RAISED, last_start - dt.timedelta(days=20), "brain-output:5",
          {"came_back": True, "recurs_of": 4})
    # what the runs read: mostly one person
    _fact(activity.BRAIN_RUN_FINISHED, NOW - dt.timedelta(days=1), "brain-run:1",
          {"ok": True, "read": 4, "people": {"1": 3, "2": 1}})
    c = count(["acme"], shown)
    first, last = c[shown[0].key], c[shown[-1].key]
    m = measures.BY_KEY
    # open at each week's end: #1 (never decided) and #5 (the one that came back, not decided yet); #2 was decided
    assert (first.open_findings, last.open_findings) == (2, 2)
    assert m["open_stale"].value(last, first) == 2                     # both raised 21+ days before the week ended
    assert m["fix_held_pct"].value(last, first) == 50.0
    assert m["shadow_agreed_pct"].value(first, None) == 100.0
    assert m["sessions_read"].value(last, first) == 4
    assert m["effective_people"].value(last, first) == round(1 / (0.75 ** 2 + 0.25 ** 2), 1)


def test_the_learning_lens_counts_fixes_no_one_asked_for_fixes_that_say_what_fixed_them_and_days_to_fix():
    brain_world()
    shown = weeks.recent(2, now=NOW)
    this = shown[-1].start + dt.timedelta(days=1)
    _fact(activity.BRAIN_FINDING_DONE, this, "brain-output:1:done:a",
          {"output": 1, "age_days": 2, "refs": 1, "initiative": "unprompted"})
    _fact(activity.BRAIN_FINDING_DONE, this, "brain-output:2:done:a", {"output": 2, "age_days": 6, "refs": 0,
                                                                        "initiative": "asked"})
    _fact(activity.BRAIN_FINDING_DONE, this, "brain-output:3:done:a", {"output": 3, "age_days": 10,
                                                                        "initiative": "person"})
    _fact(activity.BRAIN_FINDING_DONE, this, "brain-output:4:done:a", {"output": 4, "age_days": 1, "refs": 0,
                                                                        "initiative": "unprompted"})
    # what fixed #2 was found later: it counts for the week #2 was done in
    _fact(activity.BRAIN_FINDING_EVIDENCED, NOW, "brain-output:2:refs:a", {"output": 2, "refs": 1})
    c = count(["acme"], shown)
    first, last = c[shown[0].key], c[shown[-1].key]
    m = measures.BY_KEY
    assert m["fixed_unprompted"].value(last, first) == 2
    assert m["fixed_with_evidence_pct"].value(last, first) == 50.0           # #1 and #2 of four
    assert m["days_to_fix"].value(last, first) == 4.0                        # median of 1, 2, 6, 10
    assert m["fixed_with_evidence_pct"].value(first, None) is None and m["days_to_fix"].value(first, None) is None


def _strip_initiative():
    for f in Activity.objects.filter(kind__in=(activity.BRAIN_FINDING_DECIDED, activity.BRAIN_FINDING_DONE)):
        f.meta.pop("initiative", None)
        Activity.objects.filter(pk=f.pk).update(meta=f.meta)


def test_the_backfill_derives_initiative_from_the_logged_change_and_never_guesses():
    import uuid

    from django.core.management import call_command

    from apps.agents.models import Agent
    from apps.harness.models import Turn

    w = brain_world()
    by_person, by_schedule, unlogged = _finding(w), _finding(w), _finding(w)
    findings.set_status(by_person, findings.DONE, by=w["owner"])
    login = type(w["owner"]).objects.create_user(username="ada-login", email="ada@x.org")
    ada = Agent.objects.create(slug="ada", name="Ada", owner=w["owner"], workspace=w["ws"], user=login)
    turn = Turn.objects.create(agent=ada, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="p", idempotency_key=uuid.uuid4().hex,
                               initiator_kind="system", initiator_via="schedule", initiator_assurance="internal",
                               initiator_user=w["owner"])
    findings.set_status(by_schedule, findings.DONE, by=login, acting={"by_id": login.pk, "agent": "ada",
                                                                      "turn": str(turn.pk), "for_id": w["owner"].pk})
    facts.decided(unlogged, by=None, status=findings.DONE, at=timezone.now())   # a fact with no logged change
    _strip_initiative()
    call_command("backfill_activity", only="initiative")
    got = {(f.ref.split(":")[1], f.kind): f.meta["initiative"]
           for f in Activity.objects.filter(kind__in=(activity.BRAIN_FINDING_DECIDED, activity.BRAIN_FINDING_DONE))}
    assert got == {(str(by_person.pk), activity.BRAIN_FINDING_DECIDED): "person",
                   (str(by_person.pk), activity.BRAIN_FINDING_DONE): "person",
                   (str(by_schedule.pk), activity.BRAIN_FINDING_DECIDED): "unprompted",
                   (str(by_schedule.pk), activity.BRAIN_FINDING_DONE): "unprompted",
                   (str(unlogged.pk), activity.BRAIN_FINDING_DECIDED): "unknown"}
    call_command("backfill_activity", only="initiative")                     # idempotent: nothing left without one
    assert Activity.objects.exclude(meta__has_key="initiative").filter(
        kind=activity.BRAIN_FINDING_DONE).count() == 0


def test_the_initiative_migration_does_nothing_on_a_database_with_no_finding_facts(monkeypatch):
    import importlib

    from django.apps import apps as live

    seeding = importlib.import_module("apps.pulse.migrations.0003_seed_finding_initiative")
    called = []
    monkeypatch.setattr(seeding, "call_command", lambda *a, **kw: called.append(kw))
    seeding.seed(live, None)
    assert called == []
    brain_world()
    _fact(activity.BRAIN_FINDING_DONE, NOW, "brain-output:1:done:a", {"output": 1})
    seeding.seed(live, None)
    assert called == [{"only": "initiative", "days": 365}]


# ---- the weekly review -----------------------------------------------------------------------------------------

def test_the_review_ranks_by_what_matters_times_how_sure_and_leaves_out_what_is_too_unsure_to_act_on():
    w = brain_world()
    sure_low = _finding(w, confidence=0.95, stakes="low")
    unsure_low = _finding(w, confidence=0.5, stakes="low")
    sure_high = _finding(w, confidence=0.9, stakes="high", route="owner")
    held = _finding(w, confidence=0.95, stakes="high", route="hold")
    doubtful = _finding(w, confidence=0.3, stakes="high")
    reach = {"sessions": 1, "people": 1}
    now = timezone.now()
    scores = {o.pk: review.score(o, reach, None, now) for o in (sure_low, unsure_low, sure_high)}
    assert scores[sure_high.pk] > scores[sure_low.pk] > scores[unsure_low.pk]
    rows, total = review.queue(w["owner"], ["acme"], cap=2)
    assert total == 3 and [o.pk for o in rows] == [sure_high.pk, sure_low.pk]
    assert not {held.pk, doubtful.pk} & {o.pk for o in review.queue(w["owner"], ["acme"])[0]}
    assert review.queue(w["alice"], ["acme"])[1] == 0                   # a member who decides nothing is asked nothing


def test_what_happened_lately_comes_before_the_same_thing_long_ago():
    w = brain_world()
    out, now, reach = _finding(w, confidence=0.8, stakes="high"), timezone.now(), {"sessions": 1, "people": 1}
    at = {d: review.score(out, reach, now - dt.timedelta(days=d), now) for d in (0, 7, 30, 3000)}
    assert at[0] > at[7] > at[30] > at[3000]
    unrated = BrainOutput(capability=out.capability, judgment={}, created_at=now)
    assert review.score(unrated, reach, now - dt.timedelta(days=30), now) < review.score(unrated, reach, now, now)
    # When it happened decides, not when a run last read it; an aggregate pattern never shows when that was.
    assert review.score(out, reach, None, now) == pytest.approx(at[0], abs=0.01)
    out.capability.purpose_class = "aggregate"
    assert review.score(out, reach, now - dt.timedelta(days=30), now) == pytest.approx(at[0], abs=0.01)


@pytest.mark.parametrize(("severity", "stakes", "want"), [
    ("high", "high", "high"), ("high", "low", "high"), ("medium", "high", "high"), ("low", "high", "medium"),
    ("medium", "low", "medium"), ("", "", "medium"), ("low", "low", "low")])
def test_impact_is_severity_and_stakes_in_one_word(severity, stakes, want):
    assert review.impact(BrainOutput(body={"severity": severity}, judgment={"stakes": stakes})) == want
