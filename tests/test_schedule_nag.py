"""The nag: a grace-released (unattended) scheduled occurrence raises a real ask.

This is not a projection — release_stale_occurrence_turns raises a review ask whose
`approve` re-runs the schedule; a later finished occurrence declines it via
finish_turn. Firing alone does NOT nag: only holding the agent past grace does.
"""
from __future__ import annotations

import datetime as dt

import pytest

from apps.agents.models import Agent
from apps.agents import services as agent_services
from apps.harness import services as hsvc
from apps.harness import schedule_turns
from apps.agents.models import AgentTask, AgentTaskAction
from apps.harness.models import AgentSchedule, Turn
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

SLOT = dt.datetime(2026, 7, 17, 13, tzinfo=dt.UTC)


def _claimed_long_ago(turn: Turn, *, minutes: int) -> Turn:
    """Drive a fired (QUEUED) turn into EXECUTING with a claimed_at far enough in
    the past that release_stale_occurrence_turns treats it as unattended. Release is
    scoped to EXECUTING and anchored on claimed_at (see services.release_stale...)."""
    claimed = dt.datetime(2026, 7, 17, 13, tzinfo=dt.UTC) - dt.timedelta(minutes=minutes)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_at=claimed)
    turn.refresh_from_db()
    return turn


def _open_nags(agent) -> list:
    """Open nags — tasks whose ask is still unanswered (`ask_closed_at` is null)."""
    return list(
        agent.tasks.filter(ask_closed_at__isnull=True, origin_ref__kind="schedule_nag")
        .exclude(ask_kind="")
        .order_by("created_at")
    )


@built_once
def agent(default_workspace):
    return Agent.objects.create(slug="eva", name="Eva", workspace=default_workspace)


@built_once
def schedule(agent):
    return AgentSchedule.objects.create(
        agent=agent, name="Goal review", prompt="/eva:goal-review",
        cron="0 9 1 * *", timezone="America/New_York", grace_minutes=120,
    )


def test_never_fired_schedule_does_not_nag(agent, schedule):
    assert _open_nags(agent) == []


def test_firing_alone_does_not_nag(agent, schedule):
    """A freshly fired (queued) slot owes nothing yet — the nag is about HOLDING
    the agent past grace, not about a slot merely existing."""
    schedule_turns.fire_schedule(schedule, SLOT)
    assert _open_nags(agent) == []


def test_grace_released_occurrence_raises_a_review_nag(agent, schedule):
    turn, _ = schedule_turns.fire_schedule(schedule, SLOT)
    _claimed_long_ago(turn, minutes=200)  # past the 120m grace

    released = schedule_turns.release_stale_occurrence_turns(schedule, now=SLOT)

    assert released == 1
    nags = _open_nags(agent)
    assert len(nags) == 1
    assert nags[0].ask_kind == AgentTask.ASK_REVIEW
    assert nags[0].title == "Scheduled turn unattended: Goal review"
    # approve re-runs the schedule's prompt (self-dispatch) — the generic
    # replacement for the old "Run now" button.
    assert nags[0].on_approve[0]["prompt"] == "/eva:goal-review"


def test_a_finished_later_occurrence_clears_the_nag(agent, schedule):
    turn, _ = schedule_turns.fire_schedule(schedule, SLOT)
    _claimed_long_ago(turn, minutes=200)
    schedule_turns.release_stale_occurrence_turns(schedule, now=SLOT)
    nag = _open_nags(agent)[0]

    # A later occurrence completes -> the owed attention is discharged.
    later, _ = schedule_turns.fire_schedule(schedule, SLOT + dt.timedelta(days=31))
    Turn.objects.filter(pk=later.pk).update(status=Turn.RUNNING)
    later.refresh_from_db()
    hsvc.finish_turn(later, status=Turn.DONE)

    assert _open_nags(agent) == []
    nag.refresh_from_db()
    assert nag.status == AgentTask.DECLINED and nag.ask_closed_at is not None
    closing = nag.actions.get()
    assert (closing.action, closing.by, closing.status) == (
        AgentTaskAction.DECLINE, "system:schedule", AgentTaskAction.APPLIED,
    )


def test_approving_the_nag_re_runs_the_schedule(agent, schedule):
    turn, _ = schedule_turns.fire_schedule(schedule, SLOT)
    _claimed_long_ago(turn, minutes=200)
    schedule_turns.release_stale_occurrence_turns(schedule, now=SLOT)
    nag = _open_nags(agent)[0]

    task, row, turns = agent_services.act(
        nag, action="approve", by="jj@dimagi.com", actor_workspace_ids=set(),
    )

    assert not task.ask_is_open and row.action == AgentTaskAction.APPROVE
    assert len(turns) == 1
    # Stamped: a nag's brief is machine-authored like any other card prompt.
    assert turns[0].prompt.startswith("/eva:goal-review")
    assert _open_nags(agent) == []  # approved -> out of the inbox


def test_resolving_skips_a_nag_a_person_already_closed(agent, schedule):
    """A person approved the nag before the later occurrence finished: resolving
    must leave their decision alone and count nothing."""
    from apps.harness.schedule_turns import resolve_schedule_nags

    turn, _ = schedule_turns.fire_schedule(schedule, SLOT)
    _claimed_long_ago(turn, minutes=200)
    schedule_turns.release_stale_occurrence_turns(schedule, now=SLOT)
    nag = _open_nags(agent)[0]
    agent_services.act(nag, action="approve", by="jj@dimagi.com", actor_workspace_ids=set())

    assert resolve_schedule_nags(schedule.id) == 0
    nag.refresh_from_db()
    assert nag.status == AgentTask.IN_PROGRESS
    assert list(nag.actions.values_list("action", flat=True)) == [AgentTaskAction.APPROVE]


def test_resolving_survives_a_nag_closed_mid_sweep(agent, schedule, monkeypatch):
    """The race: the open-nag read is unlocked, so a person can close the nag
    between that read and act()'s lock. act() raises ClosedAskError; the sweep runs
    inside finish_turn for an unrelated turn and must swallow it, not fail."""
    from apps.harness.schedule_turns import resolve_schedule_nags

    turn, _ = schedule_turns.fire_schedule(schedule, SLOT)
    _claimed_long_ago(turn, minutes=200)
    schedule_turns.release_stale_occurrence_turns(schedule, now=SLOT)
    nag = _open_nags(agent)[0]

    real_act = agent_services.act

    def person_got_there_first(task, **kw):
        real_act(AgentTask.objects.get(pk=task.pk), action="decline", by="jj@dimagi.com",
                 actor_workspace_ids=set())
        return real_act(task, **kw)

    monkeypatch.setattr(agent_services, "act", person_got_there_first)

    assert resolve_schedule_nags(schedule.id) == 0
    assert list(nag.actions.values_list("by", flat=True)) == ["jj@dimagi.com"]


def test_a_schedule_that_opts_out_of_the_inbox_channel_does_not_nag(agent, schedule):
    schedule.notify = ["carrier_pigeon"]  # no "inbox" channel
    schedule.save()
    turn, _ = schedule_turns.fire_schedule(schedule, SLOT)
    _claimed_long_ago(turn, minutes=200)

    schedule_turns.release_stale_occurrence_turns(schedule, now=SLOT)

    assert _open_nags(agent) == []
