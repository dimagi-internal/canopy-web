"""Child-session ownership (apps/canopy_sessions/ownership.py): every rule.

An agent's child declares `managed` or `handoff` or is refused; the caps refuse
`spawn_cap`; the parent agent edits its managed children only; take over, hand off and
hand back are logged; the list filters, attention, the reaper's fail-safe and the
lineage stats read the same columns.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import Client, override_settings
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import access, ownership
from apps.canopy_sessions.models import Message, Session, SessionOwnershipEvent, SessionParticipant
from apps.harness import session_sync
from apps.harness.models import Runner, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.token_helpers import pat_client

from .access_helpers import editors_run

pytestmark = pytest.mark.django_db
User = get_user_model()


@pytest.fixture
def w():
    jj = User.objects.create_user("jj", "jj@dimagi.com")
    mate = User.objects.create_user("mate", "mate@dimagi.com")
    ada_login = User.objects.create_user("ada", "ada@dimagi-ai.com")
    hal_login = User.objects.create_user("hal", "hal@dimagi-ai.com")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    for u, role in ((jj, WorkspaceMembership.OWNER), (mate, WorkspaceMembership.EDITOR),
                    (ada_login, WorkspaceMembership.EDITOR), (hal_login, WorkspaceMembership.EDITOR)):
        WorkspaceMembership.objects.create(workspace=ws, user=u, role=role)
    ada = Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=jj, user=ada_login)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=jj, user=hal_login)
    editors_run(hal)
    parent = Session.objects.create(workspace=ws, agent=ada, created_by=jj, title="jj and ada")
    SessionParticipant.objects.create(session=parent, user=jj, role=SessionParticipant.OWNER)
    turn = Turn.objects.create(chat_session=parent, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="go",
                               idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_user=jj,
                               initiator_assurance="session", status=Turn.RUNNING)
    box = Runner.objects.create(name="cloud-1", kind=Runner.EMDASH, owner=jj, workspace=ws,
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    return {"ws": ws, "jj": jj, "mate": mate, "ada": ada, "hal": hal, "ada_login": ada_login,
            "parent": parent, "turn": turn, "box": box}


def _create(client, w, **body):
    payload = {"agent_slug": "hal", "title": "child",
               "parent": {"turn": str(w["turn"].pk), "session": str(w["parent"].pk)}, **body}
    return client.post("/api/canopy-sessions/", payload, content_type="application/json")


def _enqueue(client, w, key="k1", **body):
    payload = {"agent_slug": "hal", "origin": "api", "idempotency_key": key, "prompt": "do it",
               "parent": {"turn": str(w["turn"].pk), "session": str(w["parent"].pk)}, **body}
    return client.post("/api/harness/turns/", payload, content_type="application/json")


def _as(user) -> Client:
    c = Client()
    c.force_login(user)
    return c


# --- birth: the refusals ------------------------------------------------------

def test_an_agent_child_with_no_ownership_is_refused_naming_the_fix(w):
    r = _create(pat_client(w["ada_login"]), w)
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == ownership.OWNERSHIP_REQUIRED
    assert "--managed" in body["detail"] and "--handoff-reason" in body["detail"]
    assert not Session.objects.filter(title="child").exists()
    assert SessionOwnershipEvent.objects.filter(kind="refused", code=ownership.OWNERSHIP_REQUIRED).exists()


def test_a_handoff_with_no_reason_is_refused(w):
    r = _create(pat_client(w["ada_login"]), w, ownership="handoff")
    assert r.status_code == 422 and r.json()["error"] == ownership.OWNERSHIP_REQUIRED


def test_the_declaration_may_ride_on_parent(w):
    client = pat_client(w["ada_login"])
    r = client.post("/api/canopy-sessions/", {"agent_slug": "hal", "parent": {
        "turn": str(w["turn"].pk), "ownership": "managed"}}, content_type="application/json")
    assert r.status_code == 200, r.content
    assert r.json()["ownership"] == "managed"


def test_a_person_and_a_parentless_agent_create_are_not_refused(w):
    r = _create(_as(w["jj"]), w)
    assert r.status_code == 200, r.content
    assert r.json()["ownership"] == ""
    r = pat_client(w["ada_login"]).post("/api/canopy-sessions/", {"agent_slug": "hal"},
                                        content_type="application/json")
    assert r.status_code == 200, r.content


def test_a_managed_child_names_its_parent_agent_and_logs_its_birth(w):
    r = _create(pat_client(w["ada_login"]), w, ownership="managed")
    assert r.status_code == 200, r.content
    out = r.json()
    assert (out["ownership"], out["owner_agent_slug"], out["relation"]) == ("managed", "ada", "dispatch")
    child = Session.objects.get(pk=out["id"])
    assert list(child.ownership_events.values_list("kind", "to_ownership")) == [("created", "managed")]


def test_a_handoff_defaults_to_the_person_the_parent_turn_works_for(w):
    r = _create(pat_client(w["ada_login"]), w, ownership="handoff", handoff_reason="jj reviews the\nPR")
    assert r.status_code == 200, r.content
    out = r.json()
    assert (out["handoff_to"], out["handoff_reason"]) == ("jj@dimagi.com", "jj reviews the PR")
    child = Session.objects.get(pk=out["id"])
    assert access.role_for(w["jj"], child) in (SessionParticipant.EDITOR, SessionParticipant.OWNER)


def test_a_handoff_to_someone_outside_the_workspace_is_refused(w):
    User.objects.create_user("out", "out@else.org")
    r = _create(pat_client(w["ada_login"]), w, ownership="handoff", handoff_reason="x",
                handoff_to="out@else.org")
    assert r.status_code == 422 and r.json()["error"] == ownership.OWNERSHIP_REQUIRED


# --- turns, and the session a runner makes for one -------------------------------

def test_a_dispatched_turn_is_refused_without_ownership_and_echoes_it_with(w):
    client = pat_client(w["ada_login"])
    r = _enqueue(client, w)
    assert r.status_code == 422 and r.json()["error"] == ownership.OWNERSHIP_REQUIRED
    r = _enqueue(client, w, key="k2", ownership="managed")
    assert r.status_code == 201, r.content
    assert r.json()["ownership"] == "managed"


def test_the_runner_made_session_copies_its_turn_and_the_parent_agent_edits_it(w):
    r = _enqueue(pat_client(w["ada_login"]), w, ownership="managed")
    turn = Turn.objects.get(pk=r.json()["id"])
    session = session_sync._thread_session(w["hal"], "", None, "emdash:child", runner=w["box"], turn=turn)
    assert (session.ownership, session.owner_agent, session.parent_turn) == ("managed", w["ada"], w["turn"])
    assert access.role_for(w["ada_login"], session) == SessionParticipant.EDITOR
    assert access.can_write(w["ada_login"], session)


def test_the_parent_agent_gets_nothing_on_a_handoff_child(w):
    r = _enqueue(pat_client(w["ada_login"]), w, ownership="handoff", handoff_reason="for mate",
                 handoff_to="mate@dimagi.com")
    turn = Turn.objects.get(pk=r.json()["id"])
    session = session_sync._thread_session(w["hal"], "", None, "emdash:h", runner=w["box"], turn=turn)
    assert session.handoff_to == w["mate"]
    assert access.role_for(w["ada_login"], session) is None
    assert access.can_write(w["mate"], session)


# --- spawn caps -----------------------------------------------------------------

@override_settings(SESSION_SPAWN_CAP_MANAGED_PER_TURN=1)
def test_open_managed_children_per_turn_are_capped(w):
    client = pat_client(w["ada_login"])
    assert _create(client, w, ownership="managed").status_code == 200
    r = _enqueue(client, w, ownership="managed")
    assert r.status_code == 422 and r.json()["error"] == ownership.SPAWN_CAP
    assert SessionOwnershipEvent.objects.filter(code=ownership.SPAWN_CAP, agent_slug="ada").exists()


@override_settings(SESSION_SPAWN_CAP_DEPTH=1)
def test_lineage_depth_is_capped(w):
    deeper = Session.objects.create(workspace=w["ws"], agent=w["ada"], parent_session=w["parent"],
                                    relation="dispatch")
    r = pat_client(w["ada_login"]).post("/api/canopy-sessions/", {
        "agent_slug": "hal", "ownership": "managed", "parent": {"session": str(deeper.pk)}},
        content_type="application/json")
    assert r.status_code == 422 and r.json()["error"] == ownership.SPAWN_CAP


# --- transitions ----------------------------------------------------------------

def _managed_child(w):
    r = _create(pat_client(w["ada_login"]), w, ownership="managed")
    return Session.objects.get(pk=r.json()["id"])


def _set(user, session, **body):
    return _as(user).post(f"/api/canopy-sessions/{session.pk}/ownership", body, content_type="application/json")


def test_take_over_then_hand_back(w):
    child = _managed_child(w)
    assert access.can_write(w["jj"], child)  # jj is in the parent conversation
    r = _set(w["jj"], child, ownership="handoff")
    assert r.status_code == 200, r.content
    assert (r.json()["ownership"], r.json()["handoff_to"]) == ("handoff", "jj@dimagi.com")
    assert _set(w["mate"], child, ownership="managed").status_code in (403, 404, 422)
    r = _set(w["jj"], child, ownership="managed")
    assert r.status_code == 200 and r.json()["ownership"] == "managed"
    kinds = list(child.ownership_events.values_list("kind", flat=True))
    assert kinds == ["created", "take_over", "hand_back"]
    take = child.ownership_events.get(kind="take_over")
    assert (take.actor, take.from_ownership, take.to_ownership) == (w["jj"], "managed", "handoff")


def test_hand_off_needs_a_reason_and_logs_who(w):
    child = _managed_child(w)
    client = pat_client(w["ada_login"])
    r = client.post(f"/api/canopy-sessions/{child.pk}/ownership",
                    {"ownership": "handoff", "handoff_to": "mate@dimagi.com"}, content_type="application/json")
    assert r.status_code == 422
    r = client.post(f"/api/canopy-sessions/{child.pk}/ownership",
                    {"ownership": "handoff", "handoff_to": "mate@dimagi.com", "reason": "mate owns the repo"},
                    content_type="application/json")
    assert r.status_code == 200, r.content
    info = _as(w["mate"]).get(f"/api/canopy-sessions/{child.pk}/info").json()
    assert [e["kind"] for e in info["ownership_log"]] == ["created", "hand_off"]
    assert info["ownership_log"][-1]["actor"] == "ada"
    parent_info = _as(w["jj"]).get(f"/api/canopy-sessions/{w['parent'].pk}/info").json()
    assert [c["id"] for c in parent_info["children"]] == [str(child.pk)]


# --- list filters and attention -----------------------------------------------------

def test_list_filters(w):
    child = _managed_child(w)
    other = Session.objects.create(workspace=w["ws"], created_by=w["jj"], title="mine")
    client = _as(w["jj"])

    def ids(qs):
        return {s["id"] for s in client.get(f"/api/canopy-sessions/?{qs}").json()}

    assert ids(f"parent_turn={w['turn'].pk}&ownership=managed") == {str(child.pk)}
    assert ids(f"parent_session={w['parent'].pk}") == {str(child.pk)}
    assert str(other.pk) in ids("ownership=none")
    assert ids("orphaned=true") == set()
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    assert ids("orphaned=true") == {str(child.pk)}
    _set(w["jj"], child, ownership="handoff")
    assert ids("handoff_to=me") == {str(child.pk)}
    Session.objects.filter(pk=child.pk).update(reap_state="needs_judgment")
    assert ids("reap_state=needs_judgment") == {str(child.pk)}


def test_a_handoff_is_on_its_person_s_attention_list_until_closed(w):
    r = _create(pat_client(w["ada_login"]), w, ownership="handoff", handoff_reason="please review")
    child_id = r.json()["id"]
    rows = _as(w["jj"]).get("/api/me/attention/").json()
    found = [i for i in rows["now"] + rows["quiet"] if i["kind"] == "session_handoff"]
    assert [(i["target"]["session"], i["state"], i["reason"]) for i in found] == [
        (child_id, "your_move", "please review")]
    assert _as(w["jj"]).post(f"/api/canopy-sessions/{child_id}/archive").status_code == 200
    rows = _as(w["jj"]).get("/api/me/attention/").json()
    assert not [i for i in rows["now"] + rows["quiet"] if i["kind"] == "session_handoff"]


def test_a_person_s_own_fork_is_theirs_and_asks_nothing(w):
    from apps.canopy_sessions import services

    fork = services.create_session(workspace=w["ws"], created_by=w["jj"], agent=w["ada"],
                                   relation="fork", parent={"session": w["parent"]})
    assert (fork.ownership, fork.handoff_to, fork.handoff_reason) == ("handoff", w["jj"], "you forked this")
    rows = _as(w["jj"]).get("/api/me/attention/").json()
    assert not [i for i in rows["now"] if i["kind"] == "session_handoff"]


# --- the reaper ----------------------------------------------------------------------

def _orphan(w, *, reply="All done, PR merged.", turn_status=Turn.DONE):
    child = _managed_child(w)
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    Turn.objects.create(chat_session=child, origin=Turn.ORIGIN_API, prompt="x", status=turn_status,
                        idempotency_key=uuid.uuid4().hex)
    Message.objects.create(session=child, role=Message.USER, plaintext="go", typed=True, turn_index=0)
    Message.objects.create(session=child, role=Message.ASSISTANT, plaintext=reply, turn_index=1)
    old = timezone.now() - timedelta(days=2)
    Session.objects.filter(pk=child.pk).update(created_at=old)
    Message.objects.filter(session=child).update(created_at=old)
    return child


def test_an_inert_orphan_is_reaped(w):
    child = _orphan(w)
    assert ownership.counts(ownership.reap()) == {"reaped": 1, "needs_judgment": 0}
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ARCHIVED, "reaped")
    assert child.ownership_events.filter(kind="reaped").exists()


@pytest.mark.parametrize("kw", [{"reply": "Should I also update the docs?"},
                                {"turn_status": Turn.FAILED},
                                {"turn_status": Turn.RUNNING}])
def test_anything_not_clearly_inert_needs_judgment(w, kw):
    child = _orphan(w, **kw)
    ownership.counts(ownership.reap())
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ACTIVE, "needs_judgment")


def test_a_classification_error_is_a_judgment_never_a_close(w, monkeypatch):
    child = _orphan(w)

    def boom(_s):
        raise RuntimeError("cannot read")

    monkeypatch.setattr(ownership, "inert", boom)
    ownership.counts(ownership.reap())
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ACTIVE, "needs_judgment")


def test_a_fresh_or_parented_child_is_left_alone(w):
    child = _managed_child(w)
    assert ownership.counts(ownership.reap()) == {"reaped": 0, "needs_judgment": 0}  # parent turn still running
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    assert ownership.counts(ownership.reap()) == {"reaped": 0, "needs_judgment": 0}  # not idle long enough
    child.refresh_from_db()
    assert child.reap_state == ""


# --- lineage stats ------------------------------------------------------------------

def test_lineage_stats_count_by_agent(w):
    client = pat_client(w["ada_login"])
    child = _managed_child(w)
    _create(client, w)  # refused: ownership_required
    client.post(f"/api/canopy-sessions/{child.pk}/close")
    _set(w["jj"], _managed_child(w), ownership="handoff")
    r = _as(w["jj"]).get("/api/canopy-sessions/lineage-stats")
    assert r.status_code == 200, r.content
    rows = {row["agent_slug"]: row for row in r.json()["agents"]}
    ada = rows["ada"]
    assert (ada["dispatched_managed"], ada["closed_by_parent"], ada["take_overs"], ada["ownership_refusals"]) \
        == (2, 1, 1, 1)
    assert _as(w["mate"]).get("/api/canopy-sessions/lineage-stats").json()["agents"] == []


# --- a card's on_approve turns -------------------------------------------------------

def test_on_approve_turns_declare_ownership_and_carry_it(w):
    from apps.agents.models import AgentTask, AgentTaskAction
    from apps.harness import dispatch

    client = pat_client(w["ada_login"])
    card = {"title": "Ship it", "ask_kind": "review", "on_approve": [{"target_agent": "hal", "prompt": "go"}]}
    r = client.post("/api/agents/ada/tasks/", [card], content_type="application/json")
    assert r.status_code == 422 and r.json()["error"] == ownership.OWNERSHIP_REQUIRED
    card["on_approve"][0].update(ownership="handoff")
    r = client.post("/api/agents/ada/tasks/", [card], content_type="application/json")
    assert r.status_code == 422
    card["on_approve"][0].update(ownership="managed")
    r = client.post("/api/agents/ada/tasks/", [card], content_type="application/json")
    assert r.status_code == 201, r.content
    task = AgentTask.objects.get(title="Ship it")
    action = AgentTaskAction(task=task, action="approve", by_user=w["jj"], by="jj")
    [turn] = dispatch.dispatch(task, action=action, actor_workspace_ids={"dimagi"})
    assert turn.ownership == "managed"
