"""The scheduled coaching pass starts no agent turn on a day with nobody enrolled (`schedule_hooks.nothing_to_do`,
`canopy_sessions.coaching.nobody_enrolled`), and does on the first day somebody is."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import CoachingOptIn, CoachingRole
from apps.events.models import Event
from apps.harness import schedule_clock, schedule_hooks, schedule_turns
from apps.harness.models import AgentSchedule, Turn
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_workspace
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
SLOT = dt.datetime(2026, 7, 10, 13, tzinfo=dt.UTC)      # a Friday, 09:00 in New York
DAY = dt.timedelta(days=1)


@built_once
def w():
    ws = a_workspace()
    login = User.objects.create_user("coach-login", "coach@example.org", "pw")
    wsvc.ensure_member(ws, login, WorkspaceMembership.EDITOR)
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=ws, user=login)
    CoachingRole.objects.create(workspace=ws, agent=agent)
    person = User.objects.create_user("ana", "ana@example.org", "pw")
    wsvc.ensure_member(ws, person, WorkspaceMembership.EDITOR)
    return {"ws": ws, "agent": agent, "person": person}


def _pass(w, prompt="/canopy:coach", **over):
    s = AgentSchedule.objects.create(agent=w["agent"], **{"name": "Coaching", "prompt": prompt, "cron": "0 9 * * *",
                                                          "timezone": "America/New_York", **over})
    AgentSchedule.objects.filter(pk=s.pk).update(created_at=SLOT - dt.timedelta(hours=1))
    s.refresh_from_db()
    return s


def test_nobody_enrolled_uses_the_slot_and_says_so_without_a_turn_until_somebody_is(w):
    s = _pass(w)
    for day in range(2):
        schedule_clock.tick(now=SLOT + day * DAY + dt.timedelta(minutes=1))
    assert not Turn.objects.exists()
    s.refresh_from_db()
    assert s.last_slot == SLOT + DAY
    said = Event.objects.get(kind="schedule.nothing_to_do")
    assert "nobody has turned coaching on" in said.summary and said.count == 2

    CoachingOptIn.objects.create(user=w["person"])
    schedule_clock.tick(now=SLOT + 2 * DAY + dt.timedelta(minutes=1))
    assert Turn.objects.count() == 1


def test_somebody_who_turned_it_off_or_is_elsewhere_is_nobody(w):
    CoachingOptIn.objects.create(user=w["person"], revoked_at=timezone.now())
    CoachingOptIn.objects.create(user=User.objects.create_user("far", "far@example.org", "pw"))
    assert schedule_turns.fire_schedule(_pass(w), SLOT) == (None, False)


@pytest.mark.parametrize("prompt", ["/canopy:coach --person ana@example.org", "/canopy:coach\nThen tidy the board.",
                                    "/echo:coach", "/canopy:coach-digest"])
def test_any_other_schedule_starts_its_turn(w, prompt):
    turn, created = schedule_turns.fire_schedule(_pass(w, prompt), SLOT)
    assert created and turn is not None


def test_run_now_and_a_one_off_still_start(w):
    s = _pass(w)
    assert schedule_turns.run_schedule_now(s) is not None
    once = _pass(w, name="Once", cron="0 9 10 7 *", run_once_at=SLOT)
    assert schedule_turns.fire_schedule(once, SLOT)[1]


@pytest.mark.parametrize("prompt", ["/canopy:coach", "/canopy:coach-sweep", "/canopy:coach-sweep --dry-run"])
@pytest.mark.parametrize("lost", ["role", "login"])
def test_an_agent_that_is_no_coach_has_nobody_to_coach(w, prompt, lost):
    CoachingOptIn.objects.create(user=w["person"])
    s = _pass(w, prompt)
    if lost == "role":
        CoachingRole.objects.update(revoked_at=timezone.now())
    else:
        Agent.objects.filter(pk=w["agent"].pk).update(user=None)
    s = AgentSchedule.objects.get(pk=s.pk)
    assert schedule_turns.fire_schedule(s, SLOT) == (None, False)
    assert "no workspace's coach" in Event.objects.get(kind="schedule.nothing_to_do").summary


def test_a_check_that_breaks_never_stops_a_schedule(w, monkeypatch):
    def broken(_schedule):
        raise RuntimeError("no")
    monkeypatch.setitem(schedule_hooks._idle_checks, "coaching_pass", broken)
    assert schedule_turns.fire_schedule(_pass(w), SLOT)[1]


def test_a_runner_reporting_a_used_slot_again_counts_once(w):
    s = _pass(w)
    for _ in range(2):
        assert schedule_turns.fire_schedule(s, SLOT) == (None, False)
    assert Event.objects.get(kind="schedule.nothing_to_do").count == 1


# ---- the pass starts for the people its own turn would list, no others ------------------

def _by(w, kind):
    who = User.objects.create_user(kind, f"{kind}@example.org", "pw")
    wsvc.ensure_member(w["ws"], who, WorkspaceMembership.OWNER if kind == "owner" else WorkspaceMembership.EDITOR)
    if kind == "agent":
        Agent.objects.create(slug="ada", name="Ada", workspace=w["ws"], user=who)
    return who


@pytest.mark.parametrize("kind, starts", [("owner", True), ("editor", False), ("agent", False)])
def test_a_pass_starts_only_when_its_turn_would_list_somebody(w, kind, starts):
    CoachingOptIn.objects.create(user=w["person"])
    s = _pass(w, created_by=_by(w, kind))
    assert schedule_turns.fire_schedule(s, SLOT)[1] is starts
    if not starts:
        assert "whoever set its schedule up" in Event.objects.get(kind="schedule.nothing_to_do").summary
        assert schedule_turns.run_schedule_now(s) is not None


def test_a_pass_set_up_by_somebody_enrolled_starts_for_them(w):
    CoachingOptIn.objects.create(user=w["person"])
    assert schedule_turns.fire_schedule(_pass(w, created_by=w["person"]), SLOT)[1]


def test_somebody_whose_account_is_closed_is_nobody(w):
    CoachingOptIn.objects.create(user=w["person"])
    User.objects.filter(pk=w["person"].pk).update(is_active=False)
    assert schedule_turns.fire_schedule(_pass(w), SLOT) == (None, False)
