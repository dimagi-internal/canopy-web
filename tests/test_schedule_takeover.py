"""A schedule's new run takes over one still going, and closes the earlier finished ones only when it is set to."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.canopy_sessions import control, schedule_takeover
from apps.canopy_sessions.models import Message, PullRequestWatch, Session
from apps.harness import other_runs, schedule_turns, services, session_sync
from apps.harness.models import AgentSchedule, Turn
from tests.fixtures.accounts import logged_in

from .fixtures.session_ownership import A, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
SLOT = dt.datetime(2026, 7, 10, 13, tzinfo=dt.UTC)
NEXT = SLOT + dt.timedelta(days=1)


def _schedule(w, **over):  # noqa: F811
    return AgentSchedule.objects.create(
        **{"agent": w["hal"], "name": "Daily update", "prompt": "/hal:daily", "cron": "0 9 * * *", **over})


def _run(w, schedule, slot=SLOT, *, status=Turn.DONE, said="", words="Posted the update."):  # noqa: F811
    """A run of `schedule` a cloud machine took, in the session it made, and how it stands."""
    turn, _ = schedule_turns.fire_schedule(schedule, slot)
    session = session_sync._thread_session(w["hal"], "", w["ws"], f"hal:{turn.pk}", runner=w["box"], turn=turn)
    session_sync.link_turn_session(turn, session)
    Message.objects.create(session=session, role=A, plaintext=words, turn_index=1)
    over = status in Turn.TERMINAL
    Turn.objects.filter(pk=turn.pk).update(
        status=status, turn_mode="manual", handback=said, claimed_by=w["box"], claimed_at=timezone.now(),
        finished_at=timezone.now() if over else None)
    turn.refresh_from_db()
    return turn


def _open(turn):
    return Session.objects.get(pk=turn.canopy_session_id).status != Session.ARCHIVED


@pytest.mark.parametrize("press", ["clock", "run now"])
def test_a_run_still_going_is_stopped_on_its_machine_and_closed(w, press):  # noqa: F811
    s = _schedule(w)
    old = _run(w, s, status=Turn.RUNNING)
    new = schedule_turns.fire_schedule(s, NEXT)[0] if press == "clock" else schedule_turns.run_schedule_now(s)
    old.refresh_from_db()
    assert old.status == Turn.MISSED and not _open(old) and new.status == Turn.QUEUED
    assert services.cancel_requested_turn_ids(w["box"], [str(old.pk)]) == [str(old.pk)], "the box still works at it"


def test_a_run_let_go_for_being_overdue_is_not_told_to_stop(w):  # noqa: F811
    """Only a takeover stops it: what is released after `grace_minutes` may still be at real work."""
    s = _schedule(w)
    old = _run(w, s, status=Turn.RUNNING)
    Turn.objects.filter(pk=old.pk).update(claimed_at=timezone.now() - dt.timedelta(days=1))
    assert schedule_turns.release_stale_occurrence_turns(s) == 1
    assert services.cancel_requested_turn_ids(w["box"], [str(old.pk)]) == [] and _open(old)


def test_the_new_run_is_told_what_it_takes_over_until_one_has_ended_well(w):  # noqa: F811
    s = _schedule(w)
    old = _run(w, s, status=Turn.RUNNING)
    new = _run(w, s, NEXT, status=Turn.RUNNING)
    [line] = other_runs.lines_for(Turn.objects.get(pk=new.pk))
    assert str(old.canopy_session_id) in line and "take over" in line and len(line) <= other_runs.SHOWN
    services.finish_turn(new, status=Turn.DONE)
    third = _run(w, s, NEXT + dt.timedelta(days=1), status=Turn.RUNNING)
    assert other_runs.lines_for(Turn.objects.get(pk=third.pk)) == []


def test_a_run_waiting_to_be_woken_is_still_going(w):  # noqa: F811
    s = _schedule(w)
    old = _run(w, s)
    PullRequestWatch.objects.create(session=old.canopy_session, turn=old, repo="acme/widgets", number=1,
                                    expires_at=timezone.now() + dt.timedelta(hours=1))
    new = _run(w, s, NEXT, status=Turn.RUNNING)
    assert not _open(old)
    assert str(old.canopy_session_id) in other_runs.lines_for(Turn.objects.get(pk=new.pk))[0]


def test_finish_first_takes_nothing_over(w):  # noqa: F811
    s = _schedule(w, finish_first=True, close_previous=True)
    old = _run(w, s, status=Turn.RUNNING)
    assert schedule_turns.fire_schedule(s, NEXT)[1] is False
    assert _open(old)


@pytest.mark.parametrize("close_previous", [False, True])
def test_earlier_finished_runs_are_closed_only_when_it_is_set(w, close_previous):  # noqa: F811
    s, other = _schedule(w, close_previous=close_previous), _schedule(w, name="Another", close_previous=True)
    theirs = _run(w, other)
    runs = [_run(w, s, SLOT - dt.timedelta(days=n)) for n in (3, 2)]
    AgentSchedule.objects.filter(pk=s.pk).update(close_previous=close_previous)
    new = _run(w, s, status=Turn.RUNNING)
    assert [_open(r) for r in runs] == [not close_previous] * 2
    assert _open(theirs), "another schedule's runs are its own"
    assert other_runs.lines_for(Turn.objects.get(pk=new.pk)) == [], "nothing was left unfinished"


@pytest.mark.parametrize("said, words, stays", [
    ("asks", "Here is the draft.", True), ("", "Here is the draft. Shall I send it?", True),
    ("finished", "Sent. Anything else?", False), ("", "Nothing new today.", False)])
def test_one_that_asks_a_person_something_stays_open(w, said, words, stays):  # noqa: F811
    s = _schedule(w, close_previous=True)
    old = _run(w, s, said=said, words=words)
    schedule_turns.fire_schedule(s, NEXT)
    assert _open(old) is stays


@pytest.mark.parametrize("status", [Turn.DONE, Turn.RUNNING])
def test_one_a_person_wrote_in_stays_open(w, status):  # noqa: F811
    s = _schedule(w, close_previous=True)
    old = _run(w, s, status=status)
    Message.objects.create(session=old.canopy_session, role=Message.USER, plaintext="Thanks, one more thing",
                           typed=True, turn_index=2)
    schedule_turns.fire_schedule(s, NEXT)
    assert _open(old)


def test_the_new_run_starts_though_an_old_one_could_not_be_closed(w, monkeypatch):  # noqa: F811
    s = _schedule(w, close_previous=True)
    _run(w, s)
    monkeypatch.setattr(control, "archive_session", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no")))
    assert schedule_turns.fire_schedule(s, NEXT)[1] is True
    assert schedule_takeover.earlier_runs(schedule_turns._occurrences(s))


def test_the_api_sets_it_and_refuses_it_for_a_job(w):  # noqa: F811
    c, url = logged_in(w["jj"]), f"/api/agents/{w['hal'].slug}/triggers/"
    body = {"name": "Daily", "cron": "0 9 * * *"}
    made = c.post(url, {**body, "prompt": "Go"}, content_type="application/json").json()
    assert made["close_previous"] is False
    got = c.patch(f"{url}{made['id']}", {"close_previous": True}, content_type="application/json")
    assert got.status_code == 200 and got.json()["close_previous"] is True
    r = c.post(url, {**body, "name": "Job", "job": "sync", "job_repo": "acme/widgets", "close_previous": True},
               content_type="application/json")
    assert r.status_code == 422, r.content
