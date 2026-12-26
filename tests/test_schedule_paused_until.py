"""A schedule paused until a date: nothing fires before it, and it resumes by itself.

Resuming, by the date passing or by a person clearing it, never fires a slot that fell in the pause.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from canopy_cron import due_slot
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness import schedule_clock, schedule_turns
from apps.harness import schedule_services as ss
from apps.harness.models import AgentSchedule, Turn
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

DAY = dt.timedelta(days=1)
MINUTE = dt.timedelta(minutes=1)
DENVER = ZoneInfo("America/Denver")


@built_once
def owner(default_workspace):
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    wsvc.ensure_member(default_workspace, user, WorkspaceMembership.OWNER)
    return user


@built_once
def agent(default_workspace):
    return Agent.objects.create(slug="ace", name="ACE", workspace=default_workspace)


@pytest.fixture
def client(owner):
    c = Client()
    c.force_login(owner)
    return c


def _nine_utc(days: int) -> dt.datetime:
    return (timezone.now() + days * DAY).replace(hour=9, minute=0, second=0, microsecond=0)


def _daily(owner, **over) -> AgentSchedule:
    """Every day at 9:00 UTC, set up ten days ago and last fired eight days ago."""
    s = ss.create_schedule(owner, "ace", {"name": "Daily", "prompt": "/ace:daily", "cron": "0 9 * * *",
                                          "timezone": "UTC", **over})
    AgentSchedule.objects.filter(pk=s.pk).update(created_at=timezone.now() - 10 * DAY, last_slot=_nine_utc(-8))
    s.refresh_from_db()
    return s


def _patch(client, s, **body):
    return client.patch(f"/api/agents/ace/triggers/{s.pk}", body, content_type="application/json")


def test_nothing_fires_before_the_date_and_then_it_resumes_on_its_own_timing(owner, agent, client):
    s = _daily(owner)
    until = _nine_utc(5)
    assert _patch(client, s, paused_until=until.isoformat()).status_code == 200

    for now in (timezone.now(), _nine_utc(4) + MINUTE, until - MINUTE):
        assert schedule_clock.tick(now=now) == {"fired": [], "failed": []}

    # The slot on the date itself is the first one owed, once, and none of the missed ones.
    fired = schedule_clock.tick(now=until + MINUTE)["fired"]
    assert [f["slot"] for f in fired] == [until.isoformat()]
    assert Turn.objects.filter(origin_ref__schedule_id=s.pk).count() == 1


def test_a_slot_missed_in_the_pause_is_not_fired_when_it_ends(owner, agent, client):
    s = _daily(owner)
    until = _nine_utc(5) + dt.timedelta(hours=3)
    _patch(client, s, paused_until=until.isoformat())

    assert schedule_clock.tick(now=until + MINUTE)["fired"] == []
    assert [f["slot"] for f in schedule_clock.tick(now=_nine_utc(6) + MINUTE)["fired"]] == [_nine_utc(6).isoformat()]


def test_a_runner_reads_the_pause_from_fire_after(owner, agent, client):
    s = _daily(owner)
    until = _nine_utc(5)
    row = _patch(client, s, paused_until=until.isoformat()).json()
    after = dt.datetime.fromisoformat(row["fire_after"])

    assert due_slot(row["cron"], row["timezone"], after=after, now=until) is None
    assert due_slot(row["cron"], row["timezone"], after=after, now=until + MINUTE) == until


def test_a_slot_from_before_the_date_is_refused_whoever_reports_it(owner, agent):
    s = _daily(owner, paused_until=_nine_utc(5))
    with pytest.raises(schedule_turns.SchedulePaused):
        schedule_turns.fire_schedule(s, _nine_utc(4))
    assert not Turn.objects.filter(origin_ref__schedule_id=s.pk).exists()
    assert schedule_turns.fire_schedule(s, _nine_utc(5))[1] is True


@pytest.mark.parametrize("url", ["schedules", "triggers"])
def test_clearing_the_date_resumes_it_now_and_fires_nothing_missed(owner, agent, client, url):
    s = _daily(owner)
    _patch(client, s, paused_until=_nine_utc(5).isoformat())
    resp = client.patch(f"/api/agents/ace/{url}/{s.pk}", {"paused_until": None}, content_type="application/json")

    assert resp.status_code == 200 and resp.json()["paused_until"] is None
    assert schedule_clock.tick(now=timezone.now())["fired"] == []
    following = next(iter(ss.next_slots("0 9 * * *", "UTC", now=timezone.now(), count=1)))
    assert [f["slot"] for f in schedule_clock.tick(now=following + MINUTE)["fired"]] == [following.isoformat()]


def test_clearing_a_date_that_has_passed_fires_nothing_missed(owner, agent, client):
    s = _daily(owner)
    AgentSchedule.objects.filter(pk=s.pk).update(paused_until=timezone.now() - MINUTE)
    _patch(client, s, paused_until=None)
    s.refresh_from_db()
    assert s.paused_until is None
    assert due_slot(s.cron, s.timezone, after=schedule_turns.fire_after_of(s), now=timezone.now()) is None


def test_it_reads_as_paused_until_the_date_and_its_next_runs_start_there(owner, agent, client):
    s = _daily(owner)
    until = _nine_utc(5)
    row = _patch(client, s, paused_until=until.isoformat()).json()
    assert dt.datetime.fromisoformat(row["paused_until"]) == until
    assert row["enabled"] is True
    assert [dt.datetime.fromisoformat(r) for r in row["next_runs"]] == [until, until + DAY, until + 2 * DAY]

    AgentSchedule.objects.filter(pk=s.pk).update(paused_until=timezone.now() - MINUTE)
    s.refresh_from_db()
    assert ss.serialize_schedule(s)["paused_until"] is None


def test_a_change_that_does_not_name_it_leaves_it(owner, agent, client):
    s = _daily(owner)
    until = _nine_utc(5)
    _patch(client, s, paused_until=until.isoformat())
    assert dt.datetime.fromisoformat(_patch(client, s, name="Renamed").json()["paused_until"]) == until


def test_the_calendar_shows_no_run_before_the_date(owner, agent, client):
    s = _daily(owner)
    until = _nine_utc(3)
    _patch(client, s, paused_until=until.isoformat())
    [row] = ss.week_schedules({s.agent.workspace_id}, timezone.now())
    assert row["fires"][0] == until


def test_a_bare_date_is_midnight_where_the_schedule_lives(owner, agent, client):
    s = _daily(owner, timezone="America/Denver")
    day = (timezone.now() + 5 * DAY).date()
    row = _patch(client, s, paused_until=day.isoformat()).json()
    assert dt.datetime.fromisoformat(row["paused_until"]) == dt.datetime(day.year, day.month, day.day, tzinfo=DENVER)


def test_a_date_in_the_past_is_refused(owner, agent, client):
    s = _daily(owner)
    resp = _patch(client, s, paused_until=(timezone.now() - DAY).isoformat())
    assert resp.status_code == 422 and "must end in the future" in resp.content.decode()


def test_only_a_repeating_schedule_has_one(owner, agent, client):
    once = ss.create_schedule(owner, "ace", {"name": "Once", "prompt": "/x", "run_once_at": _nine_utc(2)})
    assert _patch(client, once, paused_until=_nine_utc(5).isoformat()).status_code == 422
    mail = ss.create_schedule(owner, "ace", {"name": "Mail", "kind": "inbound_mail",
                                             "sender_address": "alarms@example.com"})
    assert _patch(client, mail, paused_until=_nine_utc(5).isoformat()).status_code == 422

    # A paused schedule made a one-off runs at the time it names.
    s = _daily(owner, paused_until=_nine_utc(5))
    row = _patch(client, s, run_once_at=_nine_utc(2).isoformat()).json()
    assert row["paused_until"] is None
    assert [f["slot"] for f in schedule_clock.tick(now=_nine_utc(2) + MINUTE)["fired"]
            if f["schedule_id"] == s.pk] == [_nine_utc(2).isoformat()]


def test_run_now_still_runs_it(owner, agent, client):
    s = _daily(owner, paused_until=_nine_utc(5))
    assert client.post(f"/api/agents/ace/triggers/{s.pk}/run-now", {}, content_type="application/json").status_code == 202
    assert Turn.objects.filter(origin_ref__schedule_id=s.pk, origin_ref__manual=True).count() == 1
