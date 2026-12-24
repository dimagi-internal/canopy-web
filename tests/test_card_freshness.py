"""A card says where it stands, how that was checked, and when it was last reported on.

`done_when`, `verified_*` and `reported_at` on `AgentTask`; the PATCH rules that end a
wait nobody restated; the handback action; and `stale_reason`, which flags a card
whose own account is older than the work done for it or that has waited too long.
"""
import datetime as dt
import importlib

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents import services
from apps.agents.models import Agent, AgentTask, AgentTaskAction, TaskEvent
from apps.agents.services import freshness
from apps.harness import services as harness
from apps.harness.models import Turn
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


@pytest.fixture()
def world():
    u = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=u)
    WorkspaceMembership.objects.create(user=u, workspace=ws, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=u)
    return u, ws, agent


def _card(agent, **over):
    p = {"title": "Rotate the keys", "idempotency_key": over.pop("key", "k1"), "status": "in_progress"}
    p.update(over)
    return services.create_tasks(agent, [p])[0]


def _waiting(u, agent, **over):
    task = _card(agent, **over)
    return services.patch_task(task, {"waiting_on_email": u.email, "next_action": "Approve the key",
                                      "ask_body": "Is the new key right?"},
                               by_agent=agent)


def _act(task, u, ws, action, comment=""):
    return services.act(task, action=action, comment=comment, by=u.email, by_user=u,
                        actor_workspace_ids={ws.pk}, may_start_turns=True, by_agent_itself=False)


# --- what a PATCH records ----------------------------------------------------------

def test_done_when_and_verified_are_stored_and_stamped(world):
    _u, _ws, agent = world
    task = _card(agent, done_when="aws rds describe shows StorageEncrypted true")
    assert task.done_when.startswith("aws rds") and task.verified_state == ""
    task = services.patch_task(task, {"verified_state": "fail", "verified_note": "still false"}, by_agent=agent)
    assert task.verified_state == "fail" and task.verified_at is not None and task.reported_at is not None
    task = services.patch_task(task, {"verified_state": ""}, by_agent=agent)
    assert task.verified_at is None


def test_a_rank_move_is_not_a_report(world):
    _u, _ws, agent = world
    task = _card(agent)
    assert task.reported_at is None
    task = services.patch_task(task, {"priority": 2}, by_agent=agent)
    assert task.reported_at is None
    task = services.patch_task(task, {"notes": "tried once"}, by_agent=agent)
    assert task.reported_at is not None


def test_the_answer_names_whom_an_edit_stopped_waiting_on(world):
    u, _ws, agent = world
    from apps.agents.schemas import AgentTaskOut

    def out(task):
        return AgentTaskOut.model_validate(task).stopped_waiting_on

    task = _waiting(u, agent)
    assert out(services.patch_task(task, {"notes": "asked again"}, by_agent=agent)) is None
    task = services.patch_task(task, {"next_action": "Approve both keys"}, by_agent=agent)
    assert task.waiting_on_user is None and out(task) == u.email
    assert out(services.get_task(agent, task.ext_id)) is None    # said once, in that answer


def test_a_new_next_step_ends_a_wait_nobody_restated(world):
    u, _ws, agent = world
    task = _waiting(u, agent)
    assert task.waiting_on_user == u
    task = services.patch_task(task, {"next_action": "Ship the rotation"}, by_agent=agent)
    assert task.waiting_on_user is None


def test_a_restated_wait_survives_a_new_next_step(world):
    u, _ws, agent = world
    task = _waiting(u, agent)
    task = services.patch_task(task, {"next_action": "Approve the second key", "waiting_on_email": u.email},
                               by_agent=agent)
    assert task.waiting_on_user == u


def test_a_person_replanning_keeps_the_wait(world):
    u, _ws, agent = world
    task = services.patch_task(_waiting(u, agent), {"next_action": "Approve it Monday"}, by_user=u)
    assert task.waiting_on_user == u


def test_an_unchanged_next_step_keeps_the_wait(world):
    u, _ws, agent = world
    task = _waiting(u, agent)
    task = services.patch_task(task, {"next_action": "Approve the key", "notes": "pinged"}, by_agent=agent)
    assert task.waiting_on_user == u


def test_ending_a_card_closes_its_ask_and_wait(world):
    u, _ws, agent = world
    task = _waiting(u, agent, ask_kind="question")
    assert task.ask_is_open
    task = services.patch_task(task, {"status": "done"}, by_agent=agent)
    assert not task.ask_is_open and task.waiting_on_user is None
    # The agent closed its own card: nothing for its queue.
    assert not task.actions.exists()


def test_a_person_ending_an_agent_card_tells_the_agent(world):
    u, _ws, agent = world
    task = services.patch_task(_card(agent), {"status": "done"}, by_user=u)
    [row] = services.pending_actions(agent)
    assert row.task == task and row.action == AgentTaskAction.DONE and row.by_user == u
    # Only the move INTO an end: editing a done card again leaves no second row.
    services.patch_task(task, {"notes": "verified"}, by_user=u)
    assert task.actions.count() == 1


# --- handback ----------------------------------------------------------------------

def test_handback_ends_the_wait_and_starts_the_agent(world):
    u, ws, agent = world
    task = _waiting(u, agent)
    task, row, turns = _act(task, u, ws, "handback", "rotated both keys")
    assert task.waiting_on_user is None and task.status == AgentTask.IN_PROGRESS
    assert task.reported_at is not None and row.status == AgentTaskAction.APPLIED
    [turn] = turns
    assert turn.origin_ref["trigger"] == "task_handback" and turn.raised_from_task_id == task.pk
    assert "did their part" in turn.prompt and "rotated both keys" in turn.prompt


def test_handback_closes_an_open_question(world):
    u, ws, agent = world
    task, _row, _turns = _act(_waiting(u, agent, ask_kind="question"), u, ws, "handback")
    assert not task.ask_is_open


def test_handback_on_a_card_waiting_on_nobody_is_refused(world):
    u, ws, agent = world
    with pytest.raises(services.ClosedAskError):
        _act(_card(agent), u, ws, "handback")


# --- stale_reason ------------------------------------------------------------------

def _turn(agent, *, key, at, task=None, ref="", status=Turn.DONE):
    turn, _ = harness.enqueue_turn(agent=agent, origin=Turn.ORIGIN_API, idempotency_key=key, prompt="go",
                                   origin_ref={"task_ext_id": ref} if ref else None)
    Turn.objects.filter(pk=turn.pk).update(
        created_at=at, claimed_at=at, finished_at=at + dt.timedelta(minutes=30), status=status, raised_from_task=task)
    return turn


@pytest.mark.parametrize("by_ref", [True, False])
def test_a_card_reported_on_during_its_turn_is_not_stale(world, by_ref):
    """The normal case: the agent reports, then its turn finishes. Only the start counts."""
    _u, _ws, agent = world
    task = services.patch_task(_card(agent), {"notes": "shipped"}, by_agent=agent)
    AgentTask.objects.filter(pk=task.pk).update(created_at=task.reported_at - dt.timedelta(days=1))
    task.refresh_from_db()
    began = task.reported_at - dt.timedelta(minutes=10)
    _turn(agent, key="mid", at=began, **({"ref": task.ext_id} if by_ref else {"task": task}))
    [fresh] = freshness.annotate_linked_work([task])
    assert fresh.stale_reason == ""


def test_work_that_has_not_run_or_has_no_known_start_is_not_newer(world):
    _u, _ws, agent = world
    task = services.patch_task(_card(agent), {"notes": "started"}, by_agent=agent)
    later = task.reported_at + dt.timedelta(hours=1)
    for status in (Turn.QUEUED, Turn.RUNNING, Turn.CANCELLED, Turn.MISSED):
        _turn(agent, key=f"s-{status}", at=later, task=task, status=status)
    closeout = _turn(agent, key="closeout", at=later, ref=task.ext_id)
    Turn.objects.filter(pk=closeout.pk).update(claimed_at=None, started_at=None)
    [fresh] = freshness.annotate_linked_work([task])
    assert fresh.linked_work_at is None and fresh.stale_reason == ""


def test_the_backfill_takes_the_last_real_report_from_history(world):
    """A rank, label or priority change is not a report, nor is a nudge; a card with no
    report in its history stays empty, and a date already set is kept."""
    _u, _ws, agent = world
    base = timezone.now() - dt.timedelta(days=30)
    reported, untouched, already = (_card(agent, key=k) for k in ("a", "b", "c"))

    def event(task, days, **kw):
        row = TaskEvent.objects.create(task=task, **kw)
        TaskEvent.objects.filter(pk=row.pk).update(created_at=base + dt.timedelta(days=days))

    for task in (reported, already):
        event(task, 1, kind=TaskEvent.FIELD, field="status")
        event(task, 5, kind=TaskEvent.ACTION, field="reply")
        event(task, 8, kind=TaskEvent.ACTION, field="nudge")
        event(task, 9, kind=TaskEvent.FIELD, field="priority")
    event(untouched, 9, kind=TaskEvent.FIELD, field="labels")
    kept = timezone.now()
    AgentTask.objects.filter(pk=already.pk).update(reported_at=kept)
    before = AgentTask.objects.get(pk=reported.pk).updated_at
    importlib.import_module("apps.agents.migrations.0169_backfill_reported_at").backfill(apps, None)
    for task in (reported, untouched, already):
        task.refresh_from_db()
    assert reported.reported_at == base + dt.timedelta(days=5) and reported.updated_at == before
    assert untouched.reported_at is None and already.reported_at == kept


def test_work_after_the_last_report_makes_a_card_stale(world):
    _u, _ws, agent = world
    task = services.patch_task(_card(agent), {"notes": "started"}, by_agent=agent)
    later = task.reported_at + dt.timedelta(hours=1)
    [fresh] = freshness.annotate_linked_work([task])
    assert fresh.stale_reason == ""
    _turn(agent, key="t1", at=later, task=task)
    [fresh] = freshness.annotate_linked_work([AgentTask.objects.get(pk=task.pk)])
    assert fresh.linked_work_at == later and fresh.stale_reason == "newer_work"


def test_a_dispatch_naming_the_card_counts_as_its_work(world):
    """A CLI dispatch names its card in `origin_ref.task_ext_id`; the turn carries it
    in `task_ext_ids` and never as `raised_from_task`."""
    _u, _ws, agent = world
    task = services.patch_task(_card(agent), {"notes": "started"}, by_agent=agent)
    turn = _turn(agent, key="t2", at=task.reported_at + dt.timedelta(hours=1), ref=task.ext_id.lower())
    turn.refresh_from_db()
    assert turn.task_ext_ids == [task.ext_id.lower()] and turn.raised_from_task_id is None
    [fresh] = freshness.annotate_linked_work([task])
    assert fresh.stale_reason == "newer_work"


def test_another_agents_turn_naming_the_same_alias_is_not_this_cards_work(world):
    u, ws, agent = world
    other = Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=u)
    task = services.patch_task(_card(agent), {"notes": "started"}, by_agent=agent)
    _turn(other, key="t3", at=task.reported_at + dt.timedelta(hours=1), ref=task.ext_id)
    [fresh] = freshness.annotate_linked_work([task])
    assert fresh.stale_reason == ""


def test_a_long_wait_is_stale_and_a_finished_card_never_is(world):
    u, _ws, agent = world
    task = _waiting(u, agent)
    AgentTask.objects.filter(pk=task.pk).update(reported_at=timezone.now() - dt.timedelta(days=4))
    [aged] = freshness.annotate_linked_work([AgentTask.objects.get(pk=task.pk)])
    assert aged.stale_reason == "wait_aging"
    AgentTask.objects.filter(pk=task.pk).update(status=AgentTask.DONE)
    [done] = freshness.annotate_linked_work([AgentTask.objects.get(pk=task.pk)])
    assert done.stale_reason == ""
