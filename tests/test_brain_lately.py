"""How learning went over the last hours (`apps/brain/lately.py`)."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.brain import facts, sources
from apps.brain.models import BrainOutput, BrainRun, BrainRunRead
from apps.canopy_sessions.models import Session
from apps.events.models import SessionUsage
from tests.fixtures.accounts import logged_in
from tests.fixtures.brain_world import brain_world

pytestmark = pytest.mark.django_db

w = pytest.fixture(brain_world)
PR = {"kind": "pr", "url": "https://github.com/acme/relay/pull/9"}
TEST = {"kind": "test", "url": "https://github.com/acme/relay/blob/HEAD/tests/test_x.py"}


def _ago(**kw):
    return timezone.now() - dt.timedelta(**kw)


def _session(w):
    return Session.objects.create(workspace=w["ws"], created_by=w["owner"], origin=Session.ORIGIN_WEB)


def run(w, *, started, took=30, read_for=10, state="done", tokens=0) -> BrainRun:
    r = BrainRun.objects.create(capability=w["sys"], subject_type="system", subject="acme", purpose="learn", scope="acme",
                                session=_session(w), state=state,
                                finished_at=None if state == "open" else started + dt.timedelta(minutes=took))
    BrainRun.objects.filter(pk=r.pk).update(created_at=started)
    read = BrainRunRead.objects.create(run=r, source=sources.for_session(_session(w)))
    BrainRunRead.objects.filter(pk=read.pk).update(read_at=started + dt.timedelta(minutes=read_for))
    if tokens:
        SessionUsage.objects.create(claude_session=f"c{r.pk}", day=started.date(), workspace=w["ws"], session=r.session,
                                    input_tokens=tokens, output_tokens=1)
    return r


def finding(w, status, *, at, raised=None, **kw) -> BrainOutput:
    out = BrainOutput.objects.create(**{
        "capability": w["sys"], "workspace": w["ws"], "kind": "finding", "subject_type": "system", "subject": "acme",
        "title": "t", "status": status, "status_at": at, "last_seen_at": at, "judgment": {"stakes": "low"}, **kw})
    BrainOutput.objects.filter(pk=out.pk).update(created_at=raised or _ago(days=9))
    return out


def lately(w, **params):
    got = logged_in(w["owner"]).get("/api/w/acme/brain/lately", params)
    assert got.status_code == 200, got.content
    return got.json()


def test_reading_says_what_ran_what_it_took_and_whose_cost_is_unknown(w):
    slow = run(w, started=_ago(hours=5), took=125, read_for=25, tokens=700)
    run(w, started=_ago(hours=2))                                       # no machine reported its tokens
    run(w, started=_ago(days=3), tokens=9000)                           # before the window
    got = lately(w)["reading"]
    assert (got["runs"], got["read"], got["running"], got["unwell"]) == (2, 2, 0, 0)
    assert (got["minutes"], got["minutes_after_reading"]) == (155, 120)
    assert (got["tokens"], got["runs_without_tokens"]) == (701, 1)
    assert (got["slowest"][0]["run"], got["slowest"][0]["minutes_after_reading"]) == (slow.pk, 100)
    assert lately(w, hours=100)["reading"]["runs"] == 3


def test_fixing_tells_proven_fixes_from_bare_ones_and_counts_only_the_window(w):
    finding(w, "done", at=_ago(hours=1), raised=_ago(hours=3), fix_refs=[PR, TEST])
    finding(w, "done", at=_ago(hours=1), judgment={"stakes": "high"})
    finding(w, "done", at=_ago(days=4), fix_refs=[PR])
    left = finding(w, "accepted", at=_ago(hours=1))
    got = lately(w)["fixing"]
    assert (got["done"], got["done_with_test"], got["done_without_link"], got["done_raised_since"],
            got["done_high_stakes"]) == (2, 1, 1, 1, 1)
    assert (got["unfinished"], [x["id"] for x in got["unfinished_named"]]) == (1, [left.pk])


def test_an_unfinished_fix_says_why_it_was_left(w):
    seen = {"at": _ago(hours=2).isoformat(), "held": False, "why": "it happened again on Tuesday"}
    finding(w, "accepted", at=_ago(hours=1), judgment={"stakes": "low", "scored": [seen]},
            status_why="built; waits for Monday's count")
    finding(w, "accepted", at=_ago(hours=1))
    got = lately(w)["fixing"]["unfinished_named"]
    assert [x["why"] for x in got] == ["", "built; waits for Monday's count"]


def test_a_fix_that_did_not_hold_says_what_the_check_saw_even_once_fixed_again(w):
    seen = {"at": _ago(hours=2).isoformat(), "held": False, "why": "it happened again on Tuesday"}
    back = finding(w, "done", at=_ago(hours=1), judgment={"stakes": "low", "scored": [seen]}, status_why="fixed again")
    facts.reopened(back, by=None, at=_ago(hours=2))
    undone = finding(w, "open", at=_ago(hours=2))                       # an Undo is not a fix that failed
    facts.done(undone, by=w["owner"], at=_ago(hours=2, minutes=1))
    facts.reopened(undone, by=w["owner"], at=_ago(hours=2))
    old = finding(w, "open", at=_ago(days=5))
    facts.reopened(old, by=None, at=_ago(days=5))
    got = lately(w)["fixing"]
    assert (got["reopened"], [(x["id"], x["why"]) for x in got["reopened_named"]]) == (
        1, [(back.pk, "it happened again on Tuesday")])


def test_a_member_who_reads_no_findings_or_runs_there_sees_none(w):
    run(w, started=_ago(hours=2), tokens=5)
    finding(w, "done", at=_ago(hours=1), fix_refs=[PR])
    got = logged_in(w["bob"]).get("/api/w/acme/brain/lately").json()
    assert (got["reading"]["runs"], got["reading"]["tokens"], got["fixing"]["done"]) == (0, 0, 0)
