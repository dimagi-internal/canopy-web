"""One agent asking another through an agent task, across the workspaces of one organisation.

Otto lives in `connect`, below `dimagi`, where Eva lives; Otto is no member of `dimagi`. Eva's access list answers
a known, proven sender in read mode, which is what Otto's email would get, and is what its task gets.
"""
from __future__ import annotations

import contextlib
import json
import uuid

import pytest
from asgiref.sync import async_to_sync
from fastmcp.exceptions import ToolError
from mcp.server.auth.middleware.auth_context import AuthenticatedUser, auth_context_var

from apps.agent_tasks import services
from apps.agent_tasks.models import AgentTask
from apps.agents import agent_ask, roles, turn_context
from apps.agents.models import Agent, AgentGrant
from apps.contacts.models import Contact
from apps.harness import caller_context, caller_tokens, sensitivity
from apps.harness import initiator as who
from apps.harness import services as harness
from apps.harness.models import Turn
from apps.mcp.auth import CanopyPATVerifier
from apps.mcp.server import mcp
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.access_helpers import allow
from tests.token_helpers import bearer_client, pat_client

from .helpers import GOOD, INPUT, SCHEMA, _post
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

READ_TOOL, SUBMIT_TOOL = "mcp__*canopy-web__get_agent_task", "mcp__*canopy-web__submit_agent_task_result"
THREAD_ENTRY = "/eva:answer-caller --thread {thread_id}"


def _agent(slug, ws, owner, email):
    login = a_member(ws, email=email, role=M.EDITOR)
    return Agent.objects.create(slug=slug, name=slug.title(), workspace=ws, owner=owner, user=login, email=email)


@built_once
def w(db):
    dimagi = a_workspace("dimagi-org")
    connect = a_workspace("connect-team", parent=dimagi)
    family = a_workspace("family")
    owner = a_member(dimagi, email="jj@dimagi.com", role=M.OWNER)
    eva = _agent("eva", dimagi, owner, "eva@dimagi-ai.com")
    eva.interface = {"capabilities": {"ask": {"description": "", "entry": THREAD_ENTRY, "tools": ["Read"], "bash": [],
                                              "read_paths": ["{cwd}/**"], "write_paths": [], "sites": [],
                                              "ceiling": []}}}
    eva.save(update_fields=["interface"])
    AgentGrant.objects.filter(agent=eva).delete()
    allow(eva, role=roles.READ_ONLY, contact=True, verified=True)
    person = a_member(connect, email="sam@dimagi.com", role=M.EDITOR)
    otto = _agent("otto", connect, person, "otto@dimagi-ai.com")
    bailey = _agent("bailey", family, a_member(family, email="b@example.org"), "bailey@example.org")
    return {"dimagi": dimagi, "connect": connect, "owner": owner, "eva": eva, "otto": otto, "bailey": bailey,
            "person": person}


def _ask(user, **extra):
    return _post(pat_client(user), "/api/agent-tasks/", {
        "agent": "eva", "name": "question", "input": INPUT, "output_schema": SCHEMA, **extra})


@built_once
def task(w):
    r = _ask(w["otto"].user)
    assert r.status_code == 201, r.content
    return AgentTask.objects.select_related("turn").get(pk=r.json()["id"])


@contextlib.contextmanager
def _as_token(raw):
    access = async_to_sync(CanopyPATVerifier().verify_token)(raw)
    assert access is not None, "the token did not verify"
    tok = auth_context_var.set(AuthenticatedUser(access))
    try:
        yield
    finally:
        auth_context_var.reset(tok)


def _tool(turn, name, *, scoped=False, **args):
    with _as_token(caller_tokens.mint(turn, scoped=scoped)):
        return async_to_sync(mcp.call_tool)(name, args).structured_content


def _tools(turn):
    with _as_token(caller_tokens.mint(turn)):
        return {t.name for t in async_to_sync(mcp.list_tools)()}


# ---- who may create ---------------------------------------------------------------

def test_an_agent_asks_an_agent_of_its_organisation_and_gets_what_its_mail_would(w, task):
    turn = task.turn
    assert turn.status == Turn.QUEUED and turn.capability == "ask"
    claimed = turn_context.at_claim(turn)
    assert claimed.access == turn_context.CONFINED and claimed.standing.relationship == turn_context.CONTACT
    assert claimed.standing.source.startswith("list:contact:")
    # The same answer as THE rule gives its verified mail.
    mail = turn_context.for_asker(w["eva"], Contact(workspace=w["dimagi"], email="otto@dimagi-ai.com"), verified=True)
    assert (mail.access, mail.stamped, mail.standing) == (claimed.access, claimed.stamped, claimed.standing)


def test_only_a_line_that_says_write_makes_it_the_whole_agent(w):
    allow(w["eva"], role=roles.EDITOR, contact=True, domain="dimagi-ai.com", verified=True)
    turn = Turn.objects.get(pk=_ask(w["otto"].user).json()["turn_id"])
    assert turn.capability == "" and turn_context.at_claim(turn).access == turn_context.FULL


def _nothing_was_written():
    return not AgentTask.objects.exists() and not Turn.objects.exists()


def test_an_agent_of_another_organisation_gets_the_404_of_a_missing_agent(w):
    r = _ask(w["bailey"].user)
    missing = _ask(w["bailey"].user, agent="nobody")
    assert r.status_code == missing.status_code == 404 and _nothing_was_written()
    assert r.json()["detail"].replace("eva", "X") == missing.json()["detail"].replace("nobody", "X")


def test_refused_by_the_rule_is_the_same_404(w):
    AgentGrant.objects.filter(agent=w["eva"]).delete()
    assert _ask(w["otto"].user).status_code == 404 and _nothing_was_written()


def test_a_blocked_sender_is_refused_as_its_mail_is(w):
    from django.utils import timezone

    Contact.objects.create(workspace=w["dimagi"], email="otto@dimagi-ai.com", blocked_at=timezone.now())
    assert _ask(w["otto"].user).status_code == 404 and _nothing_was_written()


def test_a_person_outside_the_workspace_is_refused_as_before(w):
    assert _ask(w["person"]).status_code == 404 and _nothing_was_written()


def test_an_agent_in_a_lowered_role_does_not_ask_from_outside(w):
    from apps.workspaces import role_cap

    login = w["otto"].user
    assert agent_ask.known_sender(login, w["eva"])
    assert not agent_ask.known_sender(role_cap.apply(login, "viewer"), w["eva"])


def test_the_sender_grade_is_only_for_an_agent_task(w):
    """An ordinary turn of the same login, whatever its origin_ref says, matches no contact line."""
    for ref in ({}, {"agent_task": str(uuid.uuid4())}):
        turn, _ = harness.enqueue_turn(agent=w["eva"], origin=Turn.ORIGIN_API, idempotency_key=uuid.uuid4().hex,
                                       prompt="x", origin_ref=ref,
                                       initiator=who.for_user(w["otto"].user, via="api", assurance=who.PAT))
        assert turn.status == Turn.CANCELLED
    r = _post(pat_client(w["otto"].user), "/api/harness/turns/",
              {"agent_slug": "eva", "origin": "api", "idempotency_key": "k"})
    assert r.status_code == 404


def test_somebody_elses_task_lends_no_grade(w, task):
    turn = Turn(agent=w["eva"], origin=Turn.ORIGIN_API, origin_ref={"agent_task": str(task.pk)},
                initiator_kind=who.USER, initiator_user=w["bailey"].user, initiator_assurance=who.PAT)
    assert turn_context.for_turn(turn, w["eva"]).refused


def test_the_claim_asks_again(w, task):
    AgentGrant.objects.filter(agent=w["eva"]).delete()
    assert turn_context.at_claim(Turn.objects.get(pk=task.turn_id)).refused


# ---- what the turn is sent -----------------------------------------------------------

def test_the_turn_starts_from_the_tasks_prompt_and_holds_its_two_tools(w, task):
    env = caller_context.build(task.turn)
    cap = env["capability"]
    assert env["profile"] == "confined" and cap["name"] == "ask" and cap["entry"] is None
    assert {READ_TOOL, SUBMIT_TOOL, "Read"} <= set(cap["tools"]) and cap["bash"] == []
    plain = turn_context.for_asker(w["eva"], Contact(workspace=w["dimagi"], email="x@example.org"), verified=True)
    assert plain.profile.entry == THREAD_ENTRY and SUBMIT_TOOL not in plain.profile.tools


def test_the_envelope_names_the_asking_agent_and_its_workspace(w, task):
    asker = caller_context.build(task.turn)["who"]
    assert asker["agent_login"] == "otto" and asker["agent_workspace"] == "connect-team"
    assert asker["self"] is False and asker["on_behalf_of"] is None


def test_the_envelope_names_the_person_the_agent_works_for(w, task):
    person = w["person"]
    Turn.objects.filter(pk=task.turn_id).update(origin_ref={
        **task.turn.origin_ref, "on_behalf_of": {"user_id": person.pk, "agent": "otto", "turn": "t"}})
    asker = caller_context.build(Turn.objects.get(pk=task.turn_id))["who"]
    assert asker["on_behalf_of"]["user"]["email"] == person.email


# ---- the confined turn answers its own task ------------------------------------------

def test_the_confined_turn_reads_and_answers_its_task(w, task):
    assert {"get_agent_task", "submit_agent_task_result"} <= _tools(task.turn)
    got = _tool(task.turn, "get_agent_task", task_id=str(task.pk))
    assert got["input"] == INPUT and got["status"] == "running"
    assert _tool(task.turn, "submit_agent_task_result", task_id=str(task.pk), result=GOOD)["status"] == "done"
    with pytest.raises(ToolError, match="ended"):
        _tool(task.turn, "submit_agent_task_result", task_id=str(task.pk), result=GOOD)


def test_the_asking_agent_gets_the_doubt_of_the_agent_it_asked(w, task):
    _tool(task.turn, "submit_agent_task_result", task_id=str(task.pk), result=GOOD, notes="Last week may be wrong.")
    body = pat_client(w["otto"].user).get(f"/api/agent-tasks/{task.pk}").json()
    assert (body["status"], body["result"], body["notes"]) == ("done", GOOD, "Last week may be wrong.")


def test_a_turn_with_the_whole_agent_answers_its_task_too(w):
    allow(w["eva"], role=roles.EDITOR, contact=True, domain="dimagi-ai.com", verified=True)
    task = AgentTask.objects.get(pk=_ask(w["otto"].user).json()["id"])
    assert caller_tokens.is_caller_scoped(task.turn)
    assert _tool(task.turn, "get_agent_task", scoped=True, task_id=str(task.pk))["input"] == INPUT
    out = _tool(task.turn, "submit_agent_task_result", scoped=True, task_id=str(task.pk), result=GOOD)
    assert out["status"] == "done"


def test_the_confined_turn_reaches_no_other_task(w, task):
    """Not another task of the same asker, which the token's own user could read, nor a write beside these two."""
    other = AgentTask.objects.get(pk=_ask(w["otto"].user).json()["id"])
    for name, extra in (("get_agent_task", {}), ("submit_agent_task_result", {"result": GOOD})):
        with pytest.raises(ToolError, match="not found"):
            _tool(task.turn, name, task_id=str(other.pk), **extra)
    for name in ("cancel_agent_task", "create_agent_task"):
        with pytest.raises(ToolError, match="not part of"):
            _tool(task.turn, name, task_id=str(task.pk))
    other.refresh_from_db()
    assert other.status == AgentTask.QUEUED


def test_a_confined_turn_with_no_task_has_neither_tool(w, task):
    plain = Turn.objects.create(agent=w["eva"], origin=Turn.ORIGIN_API, idempotency_key="plain", capability="ask",
                                initiator_kind=who.USER, initiator_user=w["otto"].user, initiator_assurance=who.PAT)
    assert not {"get_agent_task", "submit_agent_task_result"} & _tools(plain)


def test_the_caller_token_still_does_not_reach_rest(w, task):
    c = bearer_client(caller_tokens.mint(task.turn))
    assert c.get(f"/api/agent-tasks/{task.pk}").status_code == 401


def test_a_sensitive_turn_holds_neither_tool(w, task, monkeypatch):
    monkeypatch.setattr(sensitivity, "is_sensitive", lambda *_a, **_k: True)
    profile = turn_context.of_turn(task.turn, w["eva"]).profile
    assert SUBMIT_TOOL not in (profile.tools or []) and READ_TOOL not in (profile.tools or [])
    grant = caller_tokens.resolve(caller_tokens.mint(task.turn))
    assert grant is None or not grant.allows_tool("submit_agent_task_result")
    from django.test import RequestFactory

    from apps.agent_tasks import api

    request = RequestFactory().get("/")
    request.user = w["otto"].user
    request.auth_credential = {"type": "caller_token", "turn_id": str(task.turn_id)}
    assert api._role(request, task) is None


def test_an_unpublished_profile_opens_nothing(w, task):
    Turn.objects.filter(pk=task.turn_id).update(capability="gone")
    turn = Turn.objects.get(pk=task.turn_id)
    assert turn_context.of_turn(turn, w["eva"]).profile.tools == []
    assert caller_tokens.resolve(caller_tokens.mint(turn)).tool_globs == []


# ---- the asking agent's own task -----------------------------------------------------

def test_the_asking_agent_reads_and_cancels_its_own_task_only(w, task):
    c = pat_client(w["otto"].user)
    body = c.get(f"/api/agent-tasks/{task.pk}").json()
    assert body["status"] == "queued" and body["input"] is None
    assert _post(c, f"/api/agent-tasks/{task.pk}/result", {"result": GOOD}).status_code == 403
    for stranger in (w["bailey"].user, w["person"]):
        assert pat_client(stranger).get(f"/api/agent-tasks/{task.pk}").status_code == 404
        assert _post(pat_client(stranger), f"/api/agent-tasks/{task.pk}/cancel", {}).status_code == 404
    assert _post(c, f"/api/agent-tasks/{task.pk}/cancel", {}).json()["status"] == "cancelled"
    assert Turn.objects.get(pk=task.turn_id).status == Turn.CANCELLED


def test_a_person_who_left_the_workspace_no_longer_reads_their_task(w, task):
    AgentTask.objects.filter(pk=task.pk).update(created_by=w["person"])
    assert pat_client(w["person"]).get(f"/api/agent-tasks/{task.pk}").status_code == 404


# ---- the follow-up is no wider than the ask ------------------------------------------

def test_a_follow_up_is_asked_by_the_same_asker_and_stays_confined(w, task, django_capture_on_commit_callbacks):
    ref = {**task.turn.origin_ref, "on_behalf_of": {"user_id": w["person"].pk, "agent": "otto", "turn": "t"}}
    Turn.objects.filter(pk=task.turn_id).update(origin_ref=ref)
    with django_capture_on_commit_callbacks(execute=True):
        harness.finish_turn(Turn.objects.get(pk=task.turn_id), status=Turn.DONE, allow_queued=True)
    first = task.turn_id
    task.refresh_from_db()
    assert task.nudges == 1 and task.turn_id != first
    assert task.turn.capability == "ask" and task.turn.initiator_user == w["otto"].user
    assert task.turn.origin_ref["on_behalf_of"]["user_id"] == w["person"].pk
    assert _tool(task.turn, "get_agent_task", task_id=str(task.pk))["input"] == INPUT


def test_a_follow_up_after_the_line_is_gone_is_not_run(w, django_capture_on_commit_callbacks):
    line = allow(w["eva"], role=roles.EDITOR, contact=True, domain="dimagi-ai.com", verified=True)
    task = AgentTask.objects.get(pk=_ask(w["otto"].user).json()["id"])
    assert task.turn.capability == ""
    line.delete()
    AgentGrant.objects.filter(agent=w["eva"]).delete()
    with django_capture_on_commit_callbacks(execute=True):
        harness.finish_turn(task.turn, status=Turn.DONE, allow_queued=True)
    task.refresh_from_db()
    assert task.status == AgentTask.FAILED and "not run" in task.error


def test_the_prompt_names_no_thread(w, task):
    assert "{thread_id}" not in services.prompt(task) and json.dumps(GOOD) not in task.turn.prompt
