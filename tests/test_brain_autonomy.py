"""What learning may fix with nobody asked (`apps/brain/autonomy.py`): which fixes are judged, the level they earn, and which
open findings a level offers."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.brain import autonomy, facts, findings, pace, progress, sources
from apps.brain.models import BrainOutput, BrainPace, BrainRun, OutputLineage
from apps.events.models import SettingChange
from apps.canopy_sessions.models import Session
from tests.fixtures.accounts import logged_in
from tests.fixtures.brain_world import brain_world

pytestmark = pytest.mark.django_db

w = pytest.fixture(brain_world)
PR = [{"kind": "pr", "url": "https://github.com/acme/relay/pull/9"}]
CAREFUL, STEADY, BOLD, MAXIMUM = autonomy.LEVELS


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


def test_a_problem_that_happens_less_often_is_told_apart_and_still_did_not_hold(w):
    def missed(because, days=2):
        said = {"held": False, "because": because, "at": _days(days).isoformat()}
        fixed(w, 20, judgment={"confidence": 0.8, "scored": [said]})
    missed("less_often")
    missed("weak_fix")
    missed("less_often", days=25)                                                   # said of an earlier fix, not this one
    fixed(w, 20)
    [held] = [p for p in progress.progress(["acme"])["parts"] if p["key"] == "held"]
    assert (held["now"], held["less_often"]) == ({"count": 2, "of": 4}, 1)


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


def test_the_reasons_explain_every_judged_fix_and_never_change_the_count(w):
    def checked(held, because, at=3):
        scored = [{"held": held, "at": _days(at).isoformat(), **({"because": because} if because else {})}]
        return fixed(w, 20, judgment={"confidence": 0.8, "stakes": "low", "route": "act", "scored": scored})
    checked(False, "weak_fix")
    checked(False, "bad_claim")                                                     # its own excuse is still a failure
    checked(False, "")
    checked(True, "seen_working")
    checked(True, "not_met", at=25)                                                 # from before this fix: says nothing of it
    fixed(w, 20)
    got = {(r["held"], r["because"]): r["fixes"] for r in autonomy.reasons(["acme"])}
    assert got == {(False, "weak_fix"): 1, (False, "bad_claim"): 1, (False, "not_said"): 1,
                   (True, "seen_working"): 1, (True, "unchecked"): 2}
    assert autonomy.fixes_judged(["acme"]) == (3, 6) and sum(got.values()) == 6


@pytest.mark.parametrize(("held", "judged", "name"), [
    (0, 0, "Careful"), (19, 19, "Careful"), (9, 13, "Careful"), (0, 19, "Careful"),
    (18, 20, "Steady"), (12, 20, "Careful"), (39, 40, "Bold"), (32, 40, "Steady"), (400, 400, "Bold"),
    (3, 20, "Stopped"), (30, 100, "Stopped"), (50, 100, "Careful"),
])
def test_the_level_rises_and_falls_with_the_fixes_that_hold(held, judged, name):
    assert autonomy.level(held, judged).name == name


def test_what_was_taken_up_today_counts_each_finding_once(w):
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
    assert logged_in(w["owner"]).get("/api/w/acme/brain/autonomy").json()["started_today"] == 2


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
    assert autonomy.may_fix(rows, CAREFUL) == [good, back, worse]
    assert autonomy.may_fix(rows, autonomy.STOPPED) == []
    assert all(o.judgment["stakes"] == "low" and o.judgment["route"] in ("act", "digest")
               for o in autonomy.may_fix(rows, autonomy.LEVELS[-1]))


def test_what_an_open_learning_run_is_fixing_itself_is_offered_once_that_run_is_over(w):
    run = BrainRun.objects.create(capability=w["sys"], subject_type="system", subject="acme", purpose="improve", scope="acme")
    taken, told = finding(w, run=run), finding(w, run=run, route="digest", confidence=0.7)

    def offered():
        return autonomy.may_fix(list(BrainOutput.objects.select_related("capability")), CAREFUL)
    assert offered() == [told]                                                      # the run ships only what it routed act
    BrainRun.objects.filter(pk=run.pk).update(state=BrainRun.DONE)
    assert offered() == [taken, told]


def test_a_finding_a_newer_run_saw_again_is_that_runs_while_it_is_at_work(w):
    def run(**kw):
        return BrainRun.objects.create(capability=w["sys"], subject_type="system", subject="acme", purpose="improve",
                                       scope="acme", **kw)
    out, newer = finding(w, run=run(state=BrainRun.DONE)), run()
    findings.fold(out, newer, title="t", body={}, cited=[], judged={**out.judgment, "prediction": None})

    def offered():
        return autonomy.may_fix(list(BrainOutput.objects.select_related("capability")), CAREFUL)
    assert offered() == []
    later = timezone.now() + dt.timedelta(days=1)                                   # asked of a day when it has timed out
    assert autonomy.may_fix(list(BrainOutput.objects.select_related("capability")), CAREFUL, later) == [out]
    BrainRun.objects.filter(pk=newer.pk).update(created_at=_days(1))                # hung: past its time limit, never closed
    assert offered() == [out]
    BrainOutput.objects.filter(pk=out.pk).update(sightings=3)                       # not a list: read as none
    assert offered() == [out]


def test_high_stakes_are_offered_only_when_the_fix_just_makes_something_stricter(w):
    def high(route="digest", **said):
        return finding(w, judgment={"confidence": 0.8, "stakes": "high", "route": route, **said})
    stricter = high(stricter="the sign-in cookie is hidden from the log")
    high()
    high(stricter="  ")
    high(route="owner", stricter="it is refused")
    high(route="hold", stricter="it is refused")
    rows = list(BrainOutput.objects.select_related("capability"))
    assert all(autonomy.may_fix(rows, lv) == [stricter] for lv in autonomy.LEVELS)
    assert autonomy.may_fix(rows, autonomy.STOPPED) == []


def test_the_read_says_the_level_and_lists_only_what_the_reader_may_decide(w):
    fixed(w, 20)
    out = finding(w)
    got = logged_in(w["owner"]).get("/api/w/acme/brain/autonomy")
    assert got.status_code == 200, got.content
    body = got.json()
    assert (body["held"], body["judged"], body["level"], body["earned"]) == (1, 1, "Careful", "Careful")
    assert [lv["name"] for lv in body["levels"] if lv["now"]] == ["Careful"]
    assert [o["id"] for o in body["may_fix"]] == [out.pk]
    assert logged_in(w["alice"]).get("/api/w/acme/brain/autonomy").json()["may_fix"] == []      # not hers to decide
    findings.set_status(out, "accepted", by=w["owner"])
    assert logged_in(w["owner"]).get("/api/w/acme/brain/autonomy").json()["may_fix"] == []


def test_each_level_offers_all_the_one_before_it_did_and_more(w):
    for _ in range(12):
        finding(w)                                      # a level is never a number of fixes
    older = finding(w, seen=8, confidence=0.95)
    less_sure, once = finding(w, confidence=0.45), finding(w, sessions=1)
    doubtful, once_less_sure = finding(w, confidence=0.3), finding(w, sessions=1, confidence=0.6)
    finding(w, stakes="high", route="digest")           # and these are at none
    finding(w, route="owner")
    finding(w, route="hold")
    finding(w, confidence=0.2)
    finding(w, seen=25, confidence=1.0)
    rows = list(BrainOutput.objects.select_related("capability"))
    careful, steady, bold, maximum = ({o.pk for o in autonomy.may_fix(rows, lv)} for lv in autonomy.LEVELS)
    assert len(careful) == 12
    assert steady == careful | {older.pk}
    assert bold == steady | {less_sure.pk, once.pk}
    assert maximum == bold | {doubtful.pk, once_less_sure.pk}


def test_the_owners_choose_a_level_until_a_date_and_then_the_earned_one_is_back(w):
    once = finding(w, sessions=1, confidence=0.6)
    owner, url = logged_in(w["owner"]), "/api/w/acme/brain/autonomy"
    assert owner.get(url).json()["may_fix"] == [] and owner.get(url).json()["can_choose"]
    got = owner.put(f"{url}/level", {"level": "Maximum", "days": 7}, content_type="application/json")
    assert got.status_code == 200, got.content
    body = got.json()
    assert (body["level"], body["earned"], body["chosen"]) == ("Maximum", "Careful", "Maximum")
    assert [o["id"] for o in body["may_fix"]] == [once.pk]
    assert [lv["name"] for lv in body["levels"] if lv["now"]] == ["Maximum"]
    assert SettingChange.objects.filter(operation="set_autonomy").count() == 1
    BrainPace.objects.update(until=timezone.now())                                          # the week is over
    assert (owner.get(url).json()["level"], owner.get(url).json()["chosen"]) == ("Careful", "")
    owner.put(f"{url}/level", {"level": "Bold", "days": 7}, content_type="application/json")
    assert owner.put(f"{url}/level", {"level": ""}, content_type="application/json").json()["level"] == "Careful"      # or taken back
    assert owner.put(f"{url}/level", {"level": "Maximum", "days": 90}, content_type="application/json").status_code == 422
    alice = logged_in(w["alice"])
    assert not alice.get(url).json()["can_choose"]
    assert alice.put(f"{url}/level", {"level": "Maximum"}, content_type="application/json").status_code == 403


def test_more_fixes_failing_than_holding_stops_it_whatever_was_chosen(w):
    setting = pace.choose(w["ws"], "Maximum", days=7, by=w["owner"])
    assert autonomy.in_force(CAREFUL, setting) is MAXIMUM
    assert autonomy.in_force(autonomy.STOPPED, setting) is autonomy.STOPPED
    assert autonomy.in_force(STEADY, None) is STEADY
