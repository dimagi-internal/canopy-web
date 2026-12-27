"""Child-session ownership (apps/canopy_sessions/ownership.py): every rule.

An agent's child declares `managed` or `handoff` or is refused; the caps refuse
`spawn_cap`; the parent agent edits its managed children only; take over, hand off and
hand back are logged; the list filters, attention, the reaper's fail-safe and the
lineage stats read the same columns.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone

from apps.canopy_sessions import access, judging, ownership, reaper
from apps.canopy_sessions.models import Message, Session, SessionOwnershipEvent, SessionParticipant
from apps.harness import session_sync
from apps.harness.models import Turn
from tests.fixtures.accounts import logged_in as _as
from tests.token_helpers import pat_client

from .fixtures.session_ownership import _create, _managed_child, _orphan, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w  # the shared fixture (tests/fixtures/session_ownership.py)
User = get_user_model()


def _enqueue(client, w, key="k1", **body):
    payload = {"agent_slug": "hal", "origin": "api", "idempotency_key": key, "prompt": "do it",
               "parent": {"turn": str(w["turn"].pk), "session": str(w["parent"].pk)}, **body}
    return client.post("/api/harness/turns/", payload, content_type="application/json")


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


def test_managed_from_a_chat_with_no_agent_is_not_told_to_name_the_parent_it_named(w):
    chat = Session.objects.create(workspace=w["ws"], project="canopy-web", created_by=w["jj"], title="code")
    r = _as(w["jj"]).post("/api/canopy-sessions/", {
        "agent_slug": "hal", "ownership": "managed", "parent": {"session": str(chat.pk)}},
        content_type="application/json")
    assert r.status_code == 422, r.content
    said = r.json()["detail"]
    assert "chat with no agent" in said and "Leave `ownership` out" in said and "name that turn" not in said
    r = _as(w["jj"]).post("/api/canopy-sessions/", {"agent_slug": "hal", "parent": {"session": str(chat.pk)}},
                          content_type="application/json")
    assert r.status_code == 200, "what the refusal says to do works"
    assert Session.objects.get(pk=r.json()["id"]).parent_session_id == chat.pk


def test_the_declaration_may_ride_on_parent(w):
    client = pat_client(w["ada_login"])
    r = client.post("/api/canopy-sessions/", {"agent_slug": "hal", "parent": {
        "turn": str(w["turn"].pk), "ownership": "managed"}}, content_type="application/json")
    assert r.status_code == 200, r.content
    assert r.json()["ownership"] == "managed"


def test_a_person_creating_a_child_is_not_refused(w):
    r = _create(_as(w["jj"]), w)
    assert r.status_code == 200, r.content
    assert r.json()["ownership"] == ""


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
    assert ids("orphaned=true") == set()  # its parent turn ended, but it is not quiet yet
    with override_settings(SESSION_ORPHAN_TTL=0):
        assert ids("orphaned=true") == {str(child.pk)}
        assert str(child.pk) not in ids("orphaned=false")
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

def test_a_child_that_reported_back_and_is_inert_is_reaped(w):
    child = _orphan(w)
    assert reaper.counts(reaper.reap()) == {"reaped": 1, "needs_judgment": 0}
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ARCHIVED, "reaped")
    assert child.ownership_events.filter(kind="reaped", reason=reaper.WHY_REPORTED).exists()


def test_an_inert_child_that_never_reported_back_needs_judgment_not_a_close(w):
    child = _orphan(w, reported=False)
    assert reaper.counts(reaper.reap()) == {"reaped": 0, "needs_judgment": 1}
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ACTIVE, "needs_judgment")
    assert child.ownership_events.filter(kind="needs_judgment", reason=reaper.WHY_SILENT).exists()


@pytest.mark.parametrize("reported", [True, False])
def test_a_child_still_working_is_left_alone_however_long_ago_its_parent_turn_ended(w, reported):
    # The incident: a long build a Slack-thread turn dispatched `--managed` was called an
    # orphan the moment that turn ended, while it was still working.
    child = _orphan(w, turn_status=Turn.RUNNING, reported=reported)
    assert reaper.counts(reaper.reap(ignore_ttl=True)) == {"reaped": 0, "needs_judgment": 0}
    assert not reaper.orphans(Session.objects.all()).exists()
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ACTIVE, "")


def test_a_report_from_before_its_last_turn_does_not_count(w):
    child = _orphan(w)
    Session.objects.filter(pk=child.pk).update(reported_back_at=timezone.now() - timedelta(days=3))
    assert reaper.counts(reaper.reap()) == {"reaped": 0, "needs_judgment": 1}
    assert list(reaper.orphans(Session.objects.all())) == [child]


def test_a_reported_child_not_clearly_done_waits_out_the_window(w):
    child = _orphan(w, reply="Should I also update the docs?")
    Message.objects.filter(session=child).update(created_at=timezone.now())
    assert reaper.counts(reaper.reap()) == {"reaped": 0, "needs_judgment": 0}
    with override_settings(SESSION_ORPHAN_TTL=0):
        rows = reaper.reap()
    assert [(r.action, r.why) for r in rows] == [("needs_judgment", reaper.WHY_UNSURE)]


@pytest.mark.parametrize("kw", [{"reply": "Should I also update the docs?"},
                                {"turn_status": Turn.FAILED}])
def test_anything_not_clearly_inert_needs_judgment(w, kw):
    child = _orphan(w, **kw)
    reaper.counts(reaper.reap())
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ACTIVE, "needs_judgment")


def test_a_classification_error_is_a_judgment_never_a_close(w, monkeypatch):
    child = _orphan(w)

    def boom(_s):
        raise RuntimeError("cannot read")

    monkeypatch.setattr(judging, "inert", boom)
    reaper.counts(reaper.reap())
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ACTIVE, "needs_judgment")


def test_a_fresh_or_parented_child_is_left_alone(w):
    child = _managed_child(w)
    assert reaper.counts(reaper.reap()) == {"reaped": 0, "needs_judgment": 0}  # parent turn still running
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    assert reaper.counts(reaper.reap()) == {"reaped": 0, "needs_judgment": 0}  # not idle long enough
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
