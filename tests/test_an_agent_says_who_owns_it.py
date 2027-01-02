"""An agent never gets a default owner for a session it starts (apps/canopy_sessions/ownership.py).

Every route by which an agent starts work asks: under its own login, acting as a person, with a
parent or without. A person may leave it out. Work canopy starts is the running agent's own
(`own`), is closed when it is done even though it names a parent, and is nobody's to ask for.
"""
from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from apps.agent_tasks import services as agent_tasks
from apps.agent_tasks.models import AgentTask
from apps.canopy_sessions import housekeeping, ownership, ownership_stats
from apps.canopy_sessions.models import Message, RunnerBinding, Session, SessionOwnershipEvent
from apps.common import request_context
from apps.harness import act_as
from apps.harness import services as harness
from apps.harness.models import ActAsGrant, AgentSchedule, Runner, Turn
from apps.harness.session_ownership import own
from apps.tokens import kinds
from tests.fixtures.accounts import logged_in as _as
from tests.token_helpers import bearer_headers, pat_client

from .fixtures.session_ownership import w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w  # the shared fixture (tests/fixtures/session_ownership.py)

MANAGED = {"ownership": "managed"}


def _json(client, path, body, **headers):
    return client.post(path, json.dumps(body), content_type="application/json", **headers)


def _refused(r) -> bool:
    return r.status_code == 422 and r.json().get("error") == ownership.OWNERSHIP_REQUIRED


@pytest.fixture
def as_jj(w):
    """Ada holding jj's act-as-you permission, asked from her running turn."""
    raw = act_as.PREFIX + uuid.uuid4().hex
    now = timezone.now()
    ActAsGrant.objects.create(
        turn=w["turn"], agent=w["ada"], person=w["jj"], reason="tidy up", login_token_id=1,
        requested_scope="write", scope="write", status=ActAsGrant.APPROVED, decided_at=now, request_expires_at=now,
        expires_at=now + timedelta(minutes=30), token_hash=act_as.hash_token(raw))
    return bearer_headers(raw)


# --- every route asks an agent ------------------------------------------------

def test_an_agent_with_no_parent_must_say(w):
    client = pat_client(w["ada_login"])
    assert _refused(_json(client, "/api/canopy-sessions/", {"agent_slug": "hal"}))
    r = _json(client, "/api/canopy-sessions/", {"agent_slug": "hal", **MANAGED})
    assert r.status_code == 200, r.content
    assert (r.json()["ownership"], r.json()["owner_agent_slug"]) == ("managed", "ada")


@pytest.mark.parametrize("path,body", [
    ("/api/canopy-sessions/", {"agent_slug": "hal"}),
    ("/api/harness/turns/", {"agent_slug": "hal", "origin": "api", "idempotency_key": "k", "prompt": "go"}),
])
def test_acting_as_a_person_an_agent_must_say(w, as_jj, path, body):
    r = _json(Client(), path, body, **as_jj)
    assert _refused(r), r.content
    assert SessionOwnershipEvent.objects.filter(kind="refused", agent_slug="ada").exists()  # the agent's, not jj's


def test_acting_as_a_person_the_agent_is_the_owner_and_keeps_its_access(w, as_jj):
    r = _json(Client(), "/api/canopy-sessions/", {"agent_slug": "hal", **MANAGED}, **as_jj)
    assert r.status_code == 200, r.content
    child = Session.objects.get(pk=r.json()["id"])
    assert (child.owner_agent, child.parent_turn, child.created_by) == (w["ada"], w["turn"], w["jj"])
    # The permission ends in 30 minutes; the agent still drives what it manages, as itself.
    ActAsGrant.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
    assert pat_client(w["ada_login"]).get(f"/api/canopy-sessions/{child.pk}").status_code == 200


def test_a_turns_own_token_must_say(w):
    """A confined turn signs in as its person; the create is still the agent's."""
    said_by = {"credential": {"type": kinds.CALLER_TOKEN, "turn_id": str(w["turn"].pk)}}
    with request_context.bound(said_by):
        assert ownership.creating_agent(w["jj"]) == w["ada"]
        with pytest.raises(ownership.OwnershipRefused):
            ownership.for_create(w["jj"], parent=None, asked={}, workspace_slug=w["ws"].slug)


def test_a_person_may_leave_it_out(w):
    r = _json(_as(w["jj"]), "/api/canopy-sessions/", {"agent_slug": "hal"})
    assert r.status_code == 200 and r.json()["ownership"] == ""


# --- run now --------------------------------------------------------------------

@pytest.fixture
def sched(w):
    return AgentSchedule.objects.create(agent=w["hal"], name="weekly", prompt="/hal:turn", cron="0 9 * * 1",
                                        timezone="UTC", created_by=w["jj"])


def test_an_agents_run_now_must_say(w, sched):
    url = f"/api/agents/hal/schedules/{sched.pk}/run-now"
    assert _refused(_json(pat_client(w["ada_login"]), url, {}))
    assert not Turn.objects.filter(agent=w["hal"]).exists()
    assert _json(pat_client(w["ada_login"]), url, MANAGED).status_code == 202
    assert Turn.objects.get(agent=w["hal"]).ownership == "managed"


def test_a_persons_run_now_needs_no_body_and_is_the_agents_own_work(w, sched):
    r = _as(w["jj"]).generic("POST", f"/api/agents/hal/schedules/{sched.pk}/run-now")
    assert r.status_code == 202, r.content
    assert Turn.objects.get(agent=w["hal"]).ownership == "own"


# --- agent tasks ------------------------------------------------------------------

def _task(client, **extra):
    return _json(client, "/api/agent-tasks/", {"agent": "hal", "name": "q", "input": {}, "instructions": "count",
                                               "output_schema": {"type": "object"}, **extra})


def test_an_agents_task_must_say(w):
    assert _refused(_task(pat_client(w["ada_login"])))
    assert not AgentTask.objects.exists()


def test_a_persons_task_is_the_agents_own_work(w):
    r = _task(_as(w["jj"]))
    assert r.status_code == 201, r.content
    assert Turn.objects.get(agent=w["hal"]).ownership == "own"


def test_a_managed_tasks_result_is_its_final_report(w):
    r = _task(pat_client(w["ada_login"]), **MANAGED)
    assert r.status_code == 201, r.content
    task = AgentTask.objects.select_related("turn").get()
    child = Session.objects.create(workspace=w["ws"], agent=w["hal"], ownership="managed", owner_agent=w["ada"])
    Turn.objects.filter(pk=task.turn_id).update(canopy_session=child, status=Turn.RUNNING)
    task.turn.refresh_from_db()
    assert agent_tasks.submit(task, {}) == []
    child.refresh_from_db()
    assert child.reported_back_at is not None


# --- forks --------------------------------------------------------------------------

def test_an_agents_fork_must_say_and_a_persons_is_theirs(w):
    from apps.canopy_sessions import services as chat

    box = Runner.objects.create(name="cloud-2", kind=Runner.CLOUD, owner=w["jj"], workspace=w["ws"],
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    source = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["jj"], title="s",
                                    ownership="managed", owner_agent=w["ada"], parent_turn=w["turn"],
                                    metadata={chat.TRANSCRIPT_SOURCED: True})
    RunnerBinding.objects.create(session=source, runner=box, session_key="sid", thread_key=str(source.pk))
    Message.objects.create(session=source, turn_index=0, role=Message.USER, plaintext="go")
    url = f"/api/canopy-sessions/{source.pk}/fork"
    assert _refused(_json(pat_client(w["ada_login"]), url, {"turn_index": 0}))
    mine = _json(pat_client(w["ada_login"]), url, {"turn_index": 0, **MANAGED})
    assert mine.status_code == 200, mine.content
    assert (mine.json()["ownership"], mine.json()["owner_agent_slug"]) == ("managed", "ada")
    theirs = _json(_as(w["jj"]), url, {"turn_index": 0})
    assert theirs.status_code == 200, theirs.content
    assert (theirs.json()["ownership"], theirs.json()["handoff_to"]) == ("handoff", "jj@dimagi.com")


# --- canopy's own work ----------------------------------------------------------------

def test_own_is_never_a_callers_to_ask_for(w):
    for client in (pat_client(w["ada_login"]), _as(w["jj"])):
        assert _json(client, "/api/canopy-sessions/", {"agent_slug": "hal", "ownership": "own"}).status_code == 422


def _own_session(w, *, reply="All done, PR merged."):
    """An investigation canopy started from jj's chat, finished: it names a parent it owes nothing."""
    turn, _ = harness.enqueue_turn(agent=w["hal"], origin=Turn.ORIGIN_API, idempotency_key=uuid.uuid4().hex,
                                   prompt="investigate", parent={"turn": w["turn"]}, ownership=own(w["hal"]))
    s = Session.objects.create(workspace=w["ws"], agent=w["hal"], title="Investigate", origin="runner",
                               parent_session=w["parent"], parent_turn=w["turn"])
    assert ownership.adopt_from_turn(s, turn)
    Turn.objects.filter(pk=turn.pk).update(canopy_session=s, status=Turn.DONE, finished_at=timezone.now(),
                                           initiator_kind="system", turn_mode="auto")
    Message.objects.create(session=s, role=Message.USER, plaintext="investigate", turn_index=0)
    Message.objects.create(session=s, role=Message.ASSISTANT, plaintext=reply, turn_index=1)
    return s


def test_canopys_own_work_belongs_to_the_agent_doing_it_and_closes_when_done(w):
    s = _own_session(w)
    assert (s.ownership, s.owner_agent) == ("own", w["hal"])  # not Ada, whose chat it came from
    housekeeping.settle(dry_run=False, session_ids=[s.pk], actor=None)
    s.refresh_from_db()
    assert (s.status, s.reap_state) == (Session.ARCHIVED, "settled")


def test_handed_back_it_is_its_agents_own_work_again(w):
    s = _own_session(w, reply="Which of the two should I ship?")
    housekeeping.settle(dry_run=False, session_ids=[s.pk], actor=None)
    s.refresh_from_db()
    assert (s.ownership, s.handoff_to) == ("own", None)  # its question is for the board; the run is handed to nobody
    assert ownership.transition(s, user=w["jj"], to="handoff", reason="mine now") == SessionOwnershipEvent.TAKE_OVER
    assert ownership.transition(s, user=w["jj"], to="managed") == SessionOwnershipEvent.HAND_BACK
    assert s.ownership == "own"  # never `managed`: it has no parent waiting for a report


def test_the_counts_leave_canopys_own_work_out(w):
    since = timezone.now() - timedelta(days=1)
    before = ownership_stats.stats({w["ws"].slug}, since=since)
    _own_session(w)
    assert ownership_stats.stats({w["ws"].slug}, since=since) == before


# --- the session a runner recorded before its turn was linked ----------------------------

def test_a_session_recorded_first_takes_its_own_turns_owner_only(w):
    turn, _ = harness.enqueue_turn(agent=w["hal"], origin=Turn.ORIGIN_CANOPY_SCHEDULER,
                                   idempotency_key="slot", prompt="/hal:turn", ownership=own(w["hal"]))
    fresh = Session.objects.create(workspace=w["ws"], agent=w["hal"], origin="runner")
    assert ownership.made_for(fresh, turn)
    persons = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["jj"])
    assert not ownership.made_for(persons, turn)
    Turn.objects.create(agent=w["hal"], canopy_session=fresh, origin=Turn.ORIGIN_API, prompt="earlier",
                        idempotency_key="earlier", status=Turn.DONE)
    assert not ownership.made_for(fresh, turn)
