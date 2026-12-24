"""An agent waits on a person only by asking them something, and a wait nobody answers goes
back to the agent (`tasks._agent_must_ask`, `services/stale_waits.py`)."""
from __future__ import annotations

import datetime as dt
import types

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents import services
from apps.agents.models import Agent, AgentProject, AgentTask, AgentTaskAction
from apps.agents.services import stale_waits
from apps.harness.models import Turn
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db
DAY = dt.timedelta(days=1)


@pytest.fixture()
def w():
    ann = User.objects.create_user("ann", "ann@dimagi.com", "pw")
    login = User.objects.create_user("eva", "eva@dimagi-ai.com", "pw")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=ann)
    WorkspaceMembership.objects.create(user=ann, workspace=ws, role="owner")
    WorkspaceMembership.objects.create(user=login, workspace=ws, role="editor")
    return types.SimpleNamespace(
        ann=ann, login=login, ws=ws,
        eva=Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=ann, user=login))


def _parked(w, key="k1", days=4, **over):
    [t] = services.create_tasks(w.eva, [{
        "title": f"Send the report {key}", "status": "in_progress", "idempotency_key": key,
        "waiting_on_email": "ann@dimagi.com", "ask_kind": "question", "ask_body": "Which quarter?", **over}])
    AgentTask.objects.filter(pk=t.pk).update(reported_at=timezone.now() - days * DAY)
    return t


def _client(user):
    c = Client()
    c.force_login(user)
    return c


def test_an_agent_cannot_park_a_task_on_someone_without_asking_them_something(w):
    c, url = _client(w.login), "/api/agents/eva/tasks/"
    bare = {"title": "X", "waiting_on_email": "ann@dimagi.com"}
    r = c.post(url, [bare], content_type="application/json")
    assert r.status_code == 422 and "ask_body" in r.content.decode()
    r = c.post(url, [{**bare, "ask_body": "Which quarter?"}], content_type="application/json")
    assert r.status_code == 201, r.content
    assert (r.json()[0]["ask_kind"], r.json()[0]["waiting_on_email"]) == ("question", "ann@dimagi.com")

    [t] = services.create_tasks(w.eva, [{"title": "Y", "status": "in_progress"}])
    one = f"/api/tasks/{t.key}/"
    assert c.patch(one, {"waiting_on_email": "ann@dimagi.com"}, content_type="application/json").status_code == 422
    t.refresh_from_db()
    assert t.waiting_on_user is None
    r = c.patch(one, {"waiting_on_email": "ann@dimagi.com", "ask_body": "May I send it?", "ask_kind": "review"},
                content_type="application/json")
    assert r.status_code == 200, r.content
    t.refresh_from_db()
    assert t.ask_is_open and t.ask_kind == "review" and t.waiting_on_user == w.ann
    # A person planning the card may still say who it waits on.
    services.patch_task(t, {"ask_kind": ""}, by_user=w.ann)
    services.patch_task(t, {"waiting_on_email": "ann@dimagi.com"}, by_user=w.ann)


def test_new_words_open_an_answered_ask_again(w):
    t = _parked(w)
    AgentTask.objects.filter(pk=t.pk).update(ask_closed_at=timezone.now(), waiting_on_user=None)
    t.refresh_from_db()
    t = services.patch_task(t, {"waiting_on_email": "ann@dimagi.com", "ask_body": "And which year?"}, by_agent=w.eva)
    assert t.ask_is_open and t.ask_body == "And which year?"


def test_an_unanswered_card_goes_back_to_its_agent_in_one_turn(w):
    a, b, fresh = _parked(w, "a"), _parked(w, "b"), _parked(w, "c", days=1)
    [turn] = stale_waits.return_unanswered()
    assert turn.agent == w.eva and a.key in turn.prompt and b.key in turn.prompt and fresh.key not in turn.prompt
    assert "Which quarter?" in turn.prompt and "not a yes" in turn.prompt
    a.refresh_from_db()
    fresh.refresh_from_db()
    assert (a.waiting_on_user, a.ask_is_open, a.status, a.waits_lapsed) == (None, False, "in_progress", 1)
    assert fresh.waiting_on_user == w.ann
    row = AgentTaskAction.objects.get(task=a)
    assert (row.action, row.status) == ("lapsed", "pending") and "Which quarter?" in row.comment
    _parked(w, "d")
    assert stale_waits.return_unanswered() == []  # one turn a day
    assert Turn.objects.count() == 1


def test_the_second_time_it_says_not_to_ask_again_and_a_person_acting_resets_it(w):
    t = _parked(w)
    AgentTask.objects.filter(pk=t.pk).update(waits_lapsed=1)
    [turn] = stale_waits.return_unanswered()
    assert "do not ask a third time" in turn.prompt
    t.refresh_from_db()
    # Late, but still an answer: the card takes it.
    services.act(t, action="reply", comment="Q3", by=w.ann.email, by_user=w.ann, actor_workspace_ids={w.ws.pk},
                 may_start_turns=True, by_agent_itself=False)
    t.refresh_from_db()
    assert t.waits_lapsed == 0


def test_a_late_yes_on_a_suggestion_still_works(w):
    t = _parked(w, status="suggested", ask_kind="review", ask_body="Should I?")
    stale_waits.return_unanswered()
    services.act(t, action="approve", comment="", by=w.ann.email, by_user=w.ann, actor_workspace_ids={w.ws.pk},
                 may_start_turns=True, by_agent_itself=False)
    t.refresh_from_db()
    assert t.status == "in_progress"


def test_what_only_the_person_can_end_stays_with_them(w, settings):
    _parked(w, "spec", on_approve=[{"agent": "eva", "prompt": "go"}])
    _parked(w, "canopy", origin_ref={"kind": "admission_rejected"})
    snoozed = _parked(w, "later")
    AgentTask.objects.filter(pk=snoozed.pk).update(snoozed_until=timezone.now() + DAY)
    private = _parked(w, "private")
    AgentTask.objects.filter(pk=private.pk).update(project=AgentProject.objects.create(
        workspace=w.ws, agent=w.eva, ext_id="P1", handle="mine", name="Mine", owner_user=w.ann,
        visibility=AgentProject.PERSONAL))
    assert stale_waits.return_unanswered() == []
    _parked(w, "plain")
    settings.CANOPY_RETURN_STALE_WAITS = False
    assert stale_waits.return_unanswered() == []


def test_nobody_can_post_a_lapse(w):
    t = _parked(w)
    r = _client(w.ann).post(f"/api/tasks/{t.key}/actions", {"action": "lapsed"}, content_type="application/json")
    assert r.status_code == 422, (r.status_code, r.content)
    t.refresh_from_db()
    assert t.waiting_on_user == w.ann and not AgentTaskAction.objects.exists()
