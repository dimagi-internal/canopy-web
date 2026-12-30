"""A task that waits for a person's own computer, and starts there when they press Start (`task_computers`)."""
from __future__ import annotations

import datetime as dt

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent, AgentTask
from apps.harness import task_computers, turn_asker
from apps.harness.models import Runner, RunnerLeave, TaskComputer, Turn
from apps.harness.testing import enrolled
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


def _box(owner, ws, name="lid-mbp", kind=Runner.EMDASH):
    return enrolled(Runner.objects.create(name=name, kind=kind, host=f"{owner.username}@{name}", owner=owner,
                                          status=Runner.ONLINE, workspace=ws, last_heartbeat_at=timezone.now(),
                                          capabilities={"projects": ["eva"]}))


@built_once
def world():
    owner, mate = _user("owner"), _user("mate")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=owner)
    for u, role in ((owner, WorkspaceMembership.OWNER), (mate, WorkspaceMembership.EDITOR)):
        WorkspaceMembership.objects.create(user=u, workspace=ws, role=role)
    agent = Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=owner)
    task = AgentTask.objects.create(agent=agent, title="Update two roles", next_action="Run the two commands",
                                    status=AgentTask.TODO, workspace=ws)
    return owner, mate, ws, agent, task, _box(owner, ws)


def _as(user):
    c = Client()
    c.force_login(user)
    return c


def _put(c, task, box):
    return c.put(f"/api/tasks/{task.key}/computer", {"runner_id": str(box.pk)}, content_type="application/json")


def _answer(c, box, row, said):
    return c.post(f"/api/harness/runners/{box.pk}/tasks/{row.pk}/answer", {"answer": said},
                  content_type="application/json")


def _asked(c, box):
    return c.get(f"/api/harness/runners/{box.pk}/sync").json()["sections"]["computer_tasks"]


def _act(c, task, action, comment=""):
    return c.post(f"/api/tasks/{task.key}/actions", {"action": action, "comment": comment},
                  content_type="application/json")


def test_it_waits_is_asked_and_starts_there_once(world):
    owner, _mate, _ws, agent, task, box = world
    c, before = _as(owner), Runner.objects.get(pk=box.pk).sync_version
    r = _put(c, task, box)
    assert r.status_code == 200, r.content
    assert (r.json()["computer"]["name"], r.json()["computer"]["state"]) == ("lid-mbp", "waiting")
    assert Runner.objects.get(pk=box.pk).sync_version > before
    assert not Turn.objects.exists()
    [ask] = _asked(c, box)
    assert (ask["key"], ask["title"], ask["agent"]) == (task.key, "Update two roles", agent.display_name)

    row = TaskComputer.objects.get()
    assert _answer(c, box, row, "start").json() == {"started": True, "problem": ""}
    assert _answer(c, box, row, "start").json()["started"] is True   # a second press starts nothing more
    turn = Turn.objects.get()
    assert (turn.pinned_runner_id, turn.agent_id, turn.raised_from_task_id) == (box.pk, agent.pk, task.pk)
    # The authority of a schedule its owner set up: canopy's turn, accountable to them, never their own word.
    assert (turn.initiator_kind, turn.initiator_user_id) == ("system", owner.pk)
    assert turn_asker.accountable_person(turn) == owner
    assert "Run the two commands" in turn.prompt
    task.refresh_from_db()
    assert task.status == AgentTask.IN_PROGRESS
    detail = c.get(f"/api/tasks/{task.key}/").json()
    assert detail["computer"]["state"] == "started"
    assert ("computer", "", "lid-mbp") in [(e["field"], e["old"], e["new"]) for e in detail["events"]]
    assert _asked(c, box) == []


@pytest.mark.parametrize("said", ["later", "no_answer", "opened"])
def test_no_start_asks_again_later(world, said):
    owner, *_rest, task, box = world
    c = _as(owner)
    _put(c, task, box)
    row = TaskComputer.objects.get()
    assert _answer(c, box, row, said).json()["started"] is False
    assert _asked(c, box) == [] and not Turn.objects.exists()
    TaskComputer.objects.update(ask_at=timezone.now() - dt.timedelta(seconds=1))
    assert len(_asked(c, box)) == 1


def test_only_its_owner_puts_work_on_a_computer(world):
    owner, mate, ws, _agent, task, box = world
    assert _put(_as(mate), task, box).status_code == 404
    assert _put(_as(owner), task, _box(mate, ws, "mates")).status_code == 404
    assert _put(_as(owner), task, _box(owner, ws, "cloud", Runner.CLOUD)).status_code == 422
    assert not TaskComputer.objects.exists()


def test_an_agents_login_puts_it_there_only_for_the_person_it_works_for(world, monkeypatch):
    owner, _mate, _ws, agent, task, box = world
    login = _user("eva-login")
    WorkspaceMembership.objects.create(user=login, workspace=task.workspace, role=WorkspaceMembership.EDITOR)
    Agent.objects.filter(pk=agent.pk).update(user=login)
    assert _put(_as(login), task, box).status_code == 404
    turn = Turn.objects.create(agent=agent, idempotency_key="t", origin="api")
    monkeypatch.setattr(turn_asker, "asked_by", lambda user: turn_asker.OnBehalf(owner, turn, agent))
    assert _put(_as(login), task, box).status_code == 200
    row = TaskComputer.objects.get()
    assert (row.person_id, row.set_by_agent_id) == (owner.pk, agent.pk)


def test_words_written_on_the_card_afterwards_do_not_reach_the_computer(world):
    owner, mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)
    _as(mate).patch(f"/api/tasks/{task.key}/", {"title": "Something else", "next_action": "Delete it all"},
                    content_type="application/json")
    assert _asked(c, box)[0]["title"] == "Update two roles"
    _answer(c, box, TaskComputer.objects.get(), "start")
    prompt = Turn.objects.get().prompt
    assert "Delete it all" not in prompt and "Something else" not in prompt
    assert Turn.objects.get().status == Turn.QUEUED
    # Put there again, it has the new words: not while it is being worked on.
    assert _put(c, task, box).status_code == 409
    Turn.objects.update(status=Turn.DONE)
    AgentTask.objects.filter(pk=task.pk).update(status=AgentTask.TODO)
    assert _put(c, task, box).status_code == 200
    assert _asked(c, box)[0]["title"] == "Something else"


def test_start_is_refused_with_the_reason_when_it_may_not_start_any_more(world):
    owner, _mate, ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)
    row = TaskComputer.objects.get()
    AgentTask.objects.filter(pk=task.pk).update(ask_kind="question", ask_body="Which account?")
    body = _answer(c, box, row, "start").json()
    assert body["started"] is False and "question open" in body["problem"]
    assert "question open" in c.get(f"/api/tasks/{task.key}/").json()["computer"]["problem"]
    assert not Turn.objects.exists()
    AgentTask.objects.filter(pk=task.pk).update(
        ask_kind="", agent=Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=owner))
    assert "somebody else" in _answer(c, box, row, "start").json()["problem"]
    assert "somebody else" in c.get(f"/api/tasks/{task.key}/").json()["computer"]["problem"]
    assert _asked(c, box) == [] and not Turn.objects.exists()


@pytest.mark.parametrize("change", [{"agent": None}, {"status": "done"}, {"recurrence": {"every": "day"}},
                                    {"on_approve": [{"prompt": "x"}]}, {"ask_kind": "question", "ask_body": "?"}])
def test_a_task_that_cannot_wait_is_refused_when_it_is_put_there(world, change):
    owner, *_rest, task, box = world
    AgentTask.objects.filter(pk=task.pk).update(**change)
    assert _put(_as(owner), task, box).status_code == 422
    assert not TaskComputer.objects.exists()


def test_the_board_starts_it_only_for_its_person_and_only_there(world):
    owner, mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)
    assert _act(_as(mate), task, "approve").status_code == 409
    assert _act(_as(mate), task, "reply", "a note").status_code == 200
    assert not Turn.objects.exists()
    assert _act(c, task, "approve").status_code == 200
    assert Turn.objects.get().pinned_runner_id == box.pk
    assert TaskComputer.objects.get().started_at is not None and _asked(c, box) == []
    # Started: a teammate still cannot send it to another machine; its person's nudge goes to the same one.
    Turn.objects.update(status=Turn.DONE)
    assert _act(_as(mate), task, "nudge").status_code == 409
    assert _act(c, task, "nudge", "again").status_code == 200
    assert list(Turn.objects.values_list("pinned_runner_id", flat=True)) == [box.pk, box.pk]


def test_taken_off_it_is_ordinary_work_again(world):
    owner, mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)
    row = TaskComputer.objects.get()
    assert _as(mate).delete(f"/api/tasks/{task.key}/computer").json()["computer"] is None
    assert _asked(c, box) == []
    said = _answer(c, box, row, "start").json()
    assert said["started"] is False and "taken off" in said["problem"]
    assert not Turn.objects.exists()
    assert _act(_as(mate), task, "approve").status_code == 200
    assert Turn.objects.get().pinned_runner_id is None


def test_nobody_else_answers_for_a_computer(world):
    owner, mate, ws, _agent, task, box = world
    _put(_as(owner), task, box)
    row = TaskComputer.objects.get()
    assert _answer(_as(mate), box, row, "start").status_code == 404
    assert _answer(_as(owner), _box(owner, ws, "other"), row, "start").status_code == 404
    assert not Turn.objects.exists()


def test_a_computer_that_changed_hands_asks_its_new_owner_nothing(world):
    owner, mate, _ws, _agent, task, box = world
    _put(_as(owner), task, box)
    assert len(task_computers.owed(box)) == 1
    Runner.objects.filter(pk=box.pk).update(owner=mate)
    box.refresh_from_db()
    assert task_computers.owed(box) == []


def test_a_finished_task_is_not_asked_about(world):
    owner, *_rest, task, box = world
    c = _as(owner)
    _put(c, task, box)
    assert _act(c, task, "done").status_code == 200
    assert _asked(c, box) == []


def test_a_list_of_tasks_reads_their_computers_in_one_query(world):
    owner, _mate, ws, agent, task, box = world
    c = _as(owner)
    _put(c, task, box)

    def count():
        with CaptureQueriesContext(connection) as q:
            rows = c.get("/api/tasks/?workspace=connect").json()
        return len(q), rows

    few, rows = count()
    assert [t["computer"]["name"] for t in rows if t["key"] == task.key] == ["lid-mbp"]
    for i in range(4):
        AgentTask.objects.create(agent=agent, title=f"more {i}", workspace=ws)
    assert count()[0] <= few


def test_it_is_on_its_persons_home_until_it_starts(world):
    owner, mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)

    def home(client):
        body = client.get("/api/me/attention/").json()
        return [r for k in ("now", "quiet") for r in body[k] if r["kind"] == "computer_task"]

    [row] = home(c)
    assert (row["title"], row["url"]) == ("Update two roles", f"/w/connect/tasks/{task.key}")
    assert home(_as(mate)) == []
    _answer(c, box, TaskComputer.objects.get(), "start")
    assert home(c) == []


@pytest.mark.parametrize("start", ["approve", "nudge"])
def test_started_from_the_board_it_has_the_kept_words_too(world, start):
    owner, mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)
    _as(mate).patch(f"/api/tasks/{task.key}/", {"title": "Something else", "next_action": "Delete it all"},
                    content_type="application/json")
    if start == "nudge":
        AgentTask.objects.filter(pk=task.pk).update(status=AgentTask.IN_PROGRESS)
    assert _act(c, task, start).status_code == 200
    turn = Turn.objects.get()
    assert "Run the two commands" in turn.prompt
    assert "Delete it all" not in turn.prompt and "Something else" not in turn.prompt
    # Pressed again before it began: the same turn.
    assert _act(c, task, "nudge").status_code == 200
    assert Turn.objects.count() == 1


def test_a_task_being_worked_on_is_not_put_on_a_computer(world):
    owner, *_rest, task, box = world
    c = _as(owner)
    assert _act(c, task, "approve").status_code == 200
    r = _put(c, task, box)
    assert r.status_code == 409 and "working on" in r.json()["detail"]
    Turn.objects.update(status=Turn.DONE)
    assert _put(c, task, box).status_code == 200


def test_the_board_does_not_start_what_the_computer_would_refuse(world):
    owner, mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)
    AgentTask.objects.filter(pk=task.pk).update(on_approve=[{"prompt": "Run it anywhere"}])
    assert _act(_as(mate), task, "approve").status_code == 409
    assert _act(c, task, "approve").status_code == 409
    assert not Turn.objects.exists() and TaskComputer.objects.get().started_at is None


def test_a_note_while_it_waits_starts_nothing(world):
    owner, _mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)
    assert _act(c, task, "reply", "a note").status_code == 200
    assert not Turn.objects.exists() and len(_asked(c, box)) == 1


def test_an_answer_by_somebody_else_makes_the_computer_ask_again(world):
    owner, mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)
    row = TaskComputer.objects.get()
    _answer(c, box, row, "start")
    AgentTask.objects.filter(pk=task.pk).update(ask_kind="question", ask_body="Which account?")
    assert _act(_as(mate), task, "reply", "the first").status_code == 200
    assert Turn.objects.count() == 1 and _asked(c, box) == []   # its turn there has not ended
    assert "being worked on" in _answer(c, box, row, "start").json()["problem"]
    Turn.objects.update(status=Turn.DONE)
    TaskComputer.objects.update(ask_at=timezone.now())
    assert len(_asked(c, box)) == 1
    assert _answer(c, box, row, "start").json()["started"] is True
    assert "started here before" in Turn.objects.order_by("-created_at").first().prompt
    assert Turn.objects.count() == 2


def test_its_persons_answer_goes_on_there_at_once(world):
    owner, _mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)
    _answer(c, box, TaskComputer.objects.get(), "start")
    Turn.objects.update(status=Turn.DONE)
    AgentTask.objects.filter(pk=task.pk).update(ask_kind="question", ask_body="Which account?")
    assert _act(c, task, "reply", "the second").status_code == 200
    turn = Turn.objects.order_by("-created_at").first()
    assert Turn.objects.count() == 2 and turn.pinned_runner_id == box.pk and "the second" in turn.prompt
    assert "answered the question on the card" in turn.prompt and "Which account?" in turn.prompt


def test_its_persons_approval_says_what_they_approved(world):
    owner, _mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)
    _answer(c, box, TaskComputer.objects.get(), "start")
    Turn.objects.update(status=Turn.DONE)
    AgentTask.objects.filter(pk=task.pk).update(ask_kind="review", ask_body="May I delete the old role?")
    assert _act(c, task, "approve").status_code == 200
    prompt = Turn.objects.order_by("-created_at").first().prompt
    assert "approved what the card asked" in prompt and "May I delete the old role?" in prompt


def test_a_computer_that_does_not_serve_the_agents_workspace_is_refused(world):
    owner, _mate, _ws, _agent, task, box = world
    box.enrollments.all().delete()
    r = _put(_as(owner), task, box)
    assert r.status_code == 422 and "enroll" in r.json()["detail"]


def test_a_turn_dispatched_for_the_card_by_name_counts_as_work_on_it(world):
    owner, _mate, _ws, agent, task, box = world
    c = _as(owner)
    turn = Turn.objects.create(agent=agent, origin=Turn.ORIGIN_API, idempotency_key="by-name", status=Turn.RUNNING,
                               task_ext_ids=[task.key])
    assert _put(c, task, box).status_code == 409
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    assert _put(c, task, box).status_code == 200
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)   # begun after: Start waits for it
    assert _asked(c, box) == []
    assert _answer(c, box, TaskComputer.objects.get(), "start").json()["started"] is False


def test_a_task_that_cannot_start_says_so_on_the_card_and_on_home(world):
    owner, _mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)

    def problem():
        return c.get(f"/api/tasks/{task.key}/").json()["computer"]["problem"]

    assert problem() == ""
    c.patch(f"/api/tasks/{task.key}/", {"next_action": "Run three"}, content_type="application/json")
    assert "words from before" in problem()
    Runner.objects.filter(pk=box.pk).update(status=Runner.RETIRED)
    assert "no longer in canopy" in problem()
    body = c.get("/api/me/attention/").json()
    assert ["no longer in canopy" in r["body"] for k in ("now", "quiet") for r in body[k]
            if r["kind"] == "computer_task"] == [True]


def test_a_task_too_long_to_keep_is_refused_not_cut(world):
    owner, _mate, _ws, _agent, task, box = world
    AgentTask.objects.filter(pk=task.pk).update(notes="x" * (task_computers.BRIEF_MAX + 1))
    assert "too long" in _put(_as(owner), task, box).json()["detail"]


def test_a_finished_task_leaves_the_computer_for_good(world):
    owner, *_rest, task, box = world
    c = _as(owner)
    _put(c, task, box)
    assert _act(c, task, "done").status_code == 200
    assert TaskComputer.objects.get().ended_at is not None


def test_a_turn_a_rule_refused_has_not_started_it(world, monkeypatch):
    from apps.harness import services
    owner, *_rest, task, box = world
    c = _as(owner)
    _put(c, task, box)
    real = services.enqueue_turn

    def refused(**kw):
        turn, created = real(**kw)
        turn.status, turn.result_note = Turn.CANCELLED, "a rule refused it"
        turn.save()
        return turn, created

    monkeypatch.setattr(services, "enqueue_turn", refused)
    said = _answer(c, box, TaskComputer.objects.get(), "start").json()
    assert said["started"] is False and "a rule refused it" in said["problem"]
    task.refresh_from_db()
    assert task.status == AgentTask.TODO
    assert _act(c, task, "approve").status_code == 409


def test_nothing_is_asked_that_start_would_refuse(world):
    owner, _mate, _ws, _agent, task, box = world
    c = _as(owner)
    _put(c, task, box)
    for change in ({"snoozed_until": timezone.now() + dt.timedelta(days=1)}, {"ask_kind": "question", "ask_body": "?"}):
        AgentTask.objects.filter(pk=task.pk).update(**change)
        assert _asked(c, box) == []
        AgentTask.objects.filter(pk=task.pk).update(snoozed_until=None, ask_kind="", ask_body="")
    assert len(_asked(c, box)) == 1
    Runner.objects.filter(pk=box.pk).update(paused=True)
    assert _asked(c, box) == []


def test_a_computer_that_serves_other_agents_or_is_leaving_takes_none(world):
    owner, _mate, ws, _agent, task, box = world
    c = _as(owner)
    RunnerLeave.objects.create(runner=box)
    assert "leaving" in _put(c, task, box).json()["detail"]
    RunnerLeave.objects.all().delete()
    box.only_agents.set([Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=owner)])
    assert _put(c, task, box).status_code == 422
