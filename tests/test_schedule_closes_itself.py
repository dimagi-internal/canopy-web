"""A schedule says whether each run's session closes itself, and its run is told what closes it."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.canopy_sessions import housekeeping, ownership
from apps.canopy_sessions.models import Message, Session
from apps.harness import schedule_hooks, schedule_turns, session_sync
from apps.harness.models import AgentSchedule, Turn
from tests.fixtures.accounts import logged_in

from .fixtures.session_ownership import A, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
SLOT = dt.datetime(2026, 7, 10, 13, tzinfo=dt.UTC)


def _schedule(w, **over):  # noqa: F811
    return AgentSchedule.objects.create(
        **{"agent": w["hal"], "name": "Daily update", "prompt": "/hal:daily", "cron": "0 9 * * *", **over})


def _ran(w, turn, *, said, words="Posted the update."):  # noqa: F811
    """The session the runner makes for `turn`, worked in MANUAL mode, ended with its agent saying `said`."""
    session = session_sync._thread_session(w["hal"], "", w["ws"], f"hal:{turn.pk}", runner=w["box"], turn=turn)
    session_sync.link_turn_session(turn, session)
    Message.objects.create(session=session, role=A, plaintext=words, turn_index=1)
    Turn.objects.filter(pk=turn.pk).update(
        status=Turn.DONE, turn_mode="manual", handback=said, claimed_at=timezone.now(), finished_at=timezone.now())
    session.refresh_from_db()
    return session


def _settle(session):
    [row] = housekeeping.settle(dry_run=False, session_ids=[session.pk])
    session.refresh_from_db()
    return row


@pytest.mark.parametrize("press", ["clock", "run now"])
def test_a_finished_manual_run_closes_itself(w, press):  # noqa: F811
    schedule = _schedule(w, close_when_finished=True)
    turn = (schedule_turns.fire_schedule(schedule, SLOT)[0] if press == "clock"
            else schedule_turns.run_schedule_now(schedule))
    session = _ran(w, turn, said="finished")
    assert session.close_when_finished is True
    assert _settle(session).action == ownership.SETTLED and session.status == Session.ARCHIVED


@pytest.mark.parametrize("said", ["asks", ""])
def test_a_run_that_asks_or_never_says_it_finished_stays_open(w, said):  # noqa: F811
    turn, _ = schedule_turns.fire_schedule(_schedule(w, close_when_finished=True), SLOT)
    session = _ran(w, turn, said=said)
    assert _settle(session).action != ownership.SETTLED and session.status != Session.ARCHIVED


@pytest.mark.parametrize("setting", [None, False])
def test_unset_or_off_a_finished_manual_run_is_not_closed_by_the_settle(w, setting):  # noqa: F811
    turn, _ = schedule_turns.fire_schedule(_schedule(w, close_when_finished=setting), SLOT)
    session = _ran(w, turn, said="finished")
    assert session.close_when_finished is setting
    housekeeping.settle(dry_run=False, session_ids=[session.pk])
    session.refresh_from_db()
    assert session.status != Session.ARCHIVED


def test_only_a_run_that_closes_itself_is_told_to_say_finished(w):  # noqa: F811
    told = schedule_turns._prompt(_schedule(w, close_when_finished=True))
    assert told.split("\n")[0] == "/hal:daily" and "set_handback" in told
    for setting in (None, False):
        assert "set_handback" not in schedule_turns._prompt(
            _schedule(w, name=f"Other {setting}", close_when_finished=setting))


def _api(w):  # noqa: F811
    url = f"/api/agents/{w['hal'].slug}/triggers/"
    return logged_in(w["hal"].owner or w["jj"]), url


def test_the_api_sets_changes_and_clears_it(w):  # noqa: F811
    c, url = _api(w)
    made = c.post(url, {"name": "Daily", "prompt": "Go", "cron": "0 9 * * *", "close_when_finished": True},
                  content_type="application/json")
    assert made.status_code == 201 and made.json()["close_when_finished"] is True, made.content
    one = f"{url}{made.json()['id']}"
    for value in (False, None):
        got = c.patch(one, {"close_when_finished": value}, content_type="application/json")
        assert got.status_code == 200 and got.json()["close_when_finished"] is value, got.content
    c.patch(one, {"close_when_finished": True}, content_type="application/json")
    renamed = c.patch(one, {"name": "Every day"}, content_type="application/json").json()
    assert renamed["close_when_finished"] is True, "a change that does not name it leaves it"


@pytest.mark.parametrize("what", [
    {"kind": "inbound_mail", "sender_address": "alarm@example.org"},
    {"cron": "0 9 * * *", "job": "sync", "job_repo": "acme/widgets"}])
def test_it_is_refused_where_no_session_of_its_own_would_close(w, what):  # noqa: F811
    c, url = _api(w)
    r = c.post(url, {"name": "X", "close_when_finished": True, **what}, content_type="application/json")
    assert r.status_code == 422, r.content


def test_a_schedule_an_app_owns_refuses_it(w, monkeypatch):  # noqa: F811
    c, url = _api(w)
    schedule = _schedule(w, created_by=w["hal"].owner)
    monkeypatch.setattr(schedule_hooks, "owns", lambda _s: True)
    r = c.patch(f"{url}{schedule.pk}", {"close_when_finished": True}, content_type="application/json")
    assert r.status_code == 422, r.content
