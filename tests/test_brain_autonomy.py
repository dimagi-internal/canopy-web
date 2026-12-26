"""What learning may fix with nobody asked (`apps/brain/autonomy.py`): which fixes are judged, the level they earn, and which
open findings a level offers."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.brain import autonomy, facts, findings, sources
from apps.brain.models import BrainOutput, OutputLineage
from apps.canopy_sessions.models import Session
from tests.fixtures.accounts import logged_in
from tests.fixtures.brain_world import brain_world

pytestmark = pytest.mark.django_db

w = pytest.fixture(brain_world)
PR = [{"kind": "pr", "url": "https://github.com/acme/relay/pull/9"}]
STARTING = autonomy.LEVELS[0]


def _days(n):
    return timezone.now() - dt.timedelta(days=n)


def finding(w, *, sessions=2, stakes="low", route="act", confidence=0.8, seen=0, **kw) -> BrainOutput:
    out = BrainOutput.objects.create(**{
        "capability": w["sys"], "workspace": w["ws"], "kind": "finding", "subject_type": "system", "subject": "acme",
        "title": "t", "last_seen_at": _days(seen),
        "judgment": {"confidence": confidence, "stakes": stakes, "route": route}, **kw})
    for _ in range(sessions):
        s = Session.objects.create(workspace=w["ws"], created_by=w["owner"], origin=Session.ORIGIN_WEB)
        OutputLineage.objects.create(output_kind="brain.output", output_id=str(out.pk), source=sources.for_session(s),
                                     cited=True)
    return out


def fixed(w, days, **kw) -> BrainOutput:
    out = finding(w, **{"status": "done", "status_at": _days(days), "fix_refs": PR, **kw})
    facts.done(out, by=w["owner"], at=out.status_at)
    return out


def test_a_fix_is_judged_after_two_weeks_and_held_only_if_the_problem_stayed_away(w):
    fixed(w, 20)                                                                    # held
    back = fixed(w, 20)
    finding(w, recurs_of=back)                                                      # came back in sessions since
    again = fixed(w, 20)
    BrainOutput.objects.filter(pk=again.pk).update(status="open")
    facts.reopened(again, by=None, at=_days(3))                                     # a check found it still there
    undone = fixed(w, 20)
    facts.reopened(undone, by=w["owner"], at=undone.status_at + dt.timedelta(minutes=1))       # an Undo: no fix at all
    fixed(w, 5)                                                                     # too soon to say
    fixed(w, 20, sessions=1)                                                        # a one-off proves nothing
    fixed(w, 20, fix_refs=[])                                                       # says nothing of what fixed it
    fixed(w, 200)                                                                   # too long ago
    assert autonomy.fixes_judged(["acme"]) == (1, 3)
    assert autonomy.fixes_judged(["other"]) == (0, 0)
    assert autonomy.fixes_judged(["acme"], days=autonomy.EARLY_DAYS) == (2, 4)      # the five-day-old one, looked at early


@pytest.mark.parametrize(("held", "judged", "name"), [
    (0, 0, "Starting"), (19, 19, "Starting"), (9, 13, "Starting"), (0, 19, "Starting"),
    (18, 20, "Proven"), (12, 20, "Starting"), (39, 40, "Trusted"), (32, 40, "Proven"),
    (3, 20, "Stopped"), (30, 100, "Stopped"), (50, 100, "Starting"),
])
def test_the_level_rises_and_falls_with_the_fixes_that_hold(held, judged, name):
    assert autonomy.level(held, judged).name == name


def test_every_run_of_a_day_shares_one_number(w):
    def take_up(initiative, status="accepted"):
        out = finding(w)
        findings.set_status(out, status, by=w["owner"], initiative=initiative)
        return out

    mine = take_up(facts.UNPROMPTED)
    findings.set_status(mine, "open", by=w["owner"], initiative=facts.UNPROMPTED)
    findings.set_status(mine, "accepted", by=w["owner"], initiative=facts.UNPROMPTED)       # one finding, taken up twice
    take_up(facts.UNPROMPTED)
    take_up(facts.ASKED)                                                                    # somebody asked for it
    take_up(facts.PERSON)
    take_up(facts.UNPROMPTED, "dismissed")                                                  # nothing was started
    assert autonomy.started_today(["acme"]) == 2
    assert autonomy.started_today(["other"]) == 0
    assert autonomy.started_today(["acme"], timezone.now() + dt.timedelta(days=1)) == 0     # a new day
    body = logged_in(w["owner"]).get("/api/w/acme/brain/autonomy").json()
    assert (body["per_day"], body["started_today"], body["left_today"]) == (5, 2, 3)


def test_only_the_safe_the_recent_and_the_repeated_are_offered(w):
    worse, good = finding(w, confidence=0.6), finding(w)
    finding(w, stakes="high", route="digest")
    finding(w, route="owner")
    finding(w, route="hold")
    finding(w, sessions=1)
    finding(w, seen=8)
    finding(w, confidence=0.4)
    finding(w, status="accepted")
    root = finding(w, status="done", status_at=_days(5), fix_refs=PR)
    back = finding(w, sessions=1, recurs_of=root, confidence=0.7)
    rows = list(BrainOutput.objects.select_related("capability"))
    assert autonomy.may_fix(rows, STARTING) == [good, back, worse]
    assert autonomy.may_fix(rows, autonomy.STOPPED) == []
    assert all(o.judgment["stakes"] == "low" and o.judgment["route"] in ("act", "digest")
               for o in autonomy.may_fix(rows, autonomy.LEVELS[-1]))


def test_the_read_says_the_level_and_lists_only_what_the_reader_may_decide(w):
    fixed(w, 20)
    out = finding(w)
    got = logged_in(w["owner"]).get("/api/w/acme/brain/autonomy")
    assert got.status_code == 200, got.content
    body = got.json()
    assert (body["held"], body["judged"], body["level"], body["per_day"]) == (1, 1, "Starting", 5)
    assert [lv["name"] for lv in body["levels"] if lv["now"]] == ["Starting"]
    assert [o["id"] for o in body["may_fix"]] == [out.pk]
    assert logged_in(w["alice"]).get("/api/w/acme/brain/autonomy").json()["may_fix"] == []      # not hers to decide
    findings.set_status(out, "accepted", by=w["owner"])
    assert logged_in(w["owner"]).get("/api/w/acme/brain/autonomy").json()["may_fix"] == []
