"""Transfer requests: moving a session onto someone ELSE's runner needs that runner's yes.

A transfer spends the target box's machine and Claude subscription. Once a
colleague runs an agent on their own laptop, "can write to this session" stopped being the right question for
"may move it onto that box" — so a move onto a box the requester does not
administer waits for its administrator, and one onto your own box just happens.
"""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent, AgentAdmin
from apps.canopy_sessions import transfer_requests
from apps.canopy_sessions.models import RunnerBinding, Session, SessionParticipant, TransferRequest
from apps.harness import initiator, services
from apps.harness.models import Runner, RunnerAdmin, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

SESSION_CAPABLE = {"sessions": True, "projects": ["ace"]}


@built_once
def world():
    jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    st = User.objects.create_user("st", "stewari@dimagi.com", "pw")
    ace = User.objects.create_user("ace", "ace@dimagi-ai.com", "pw")
    bystander = User.objects.create_user("by", "by@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj)
    WorkspaceMembership.objects.create(user=jj, workspace=ws, role=WorkspaceMembership.OWNER)
    for u in (st, ace, bystander):
        WorkspaceMembership.objects.create(user=u, workspace=ws, role=WorkspaceMembership.EDITOR)
    jj_box = Runner.objects.create(name="jj-mbp-cdp", workspace=ws, status=Runner.ONLINE,
                                   owner=jj, host="jj@mbp", capabilities=SESSION_CAPABLE)
    # Paired under the agent's identity; Sarvesh administers it through a grant.
    st_box = Runner.objects.create(name="sarveshtewari-mbp-cdp", workspace=ws,
                                   status=Runner.ONLINE, owner=ace, host="st@mbp",
                                   capabilities=SESSION_CAPABLE)
    RunnerAdmin.objects.create(runner=st_box, user=st, granted_by=ace)
    s = Session.objects.create(workspace=ws, project="ace", title="partner thread", created_by=jj)
    RunnerBinding.objects.create(session=s, runner=jj_box, session_key="a-task",
                                 emdash_project="ace", host=jj_box.host, thread_key=str(s.id))
    return {"jj": jj, "st": st, "bystander": bystander, "jj_box": jj_box, "st_box": st_box,
            "session": s}


def _ask(user, session, runner, brief="pick up the partner thread"):
    return _as(user).post(f"/api/canopy-sessions/{session.id}/transfer",
                          data={"runner": runner, "brief": brief}, content_type="application/json")


def _bound_to(session) -> str:
    return RunnerBinding.objects.get(session=session).runner.name


def test_a_move_onto_someone_elses_box_waits_and_their_approval_carries_it_out(world):
    res = _ask(world["jj"], world["session"], "sarveshtewari-mbp-cdp")  # by NAME
    assert res.status_code == 200, res.content
    body = res.json()
    assert body["status"] == "pending" and body["turn_id"] == ""
    assert "stewari@dimagi.com" in body["approvers"]
    assert _bound_to(world["session"]) == "jj-mbp-cdp"   # nothing moved yet

    # It shows up for the approver.
    waiting = _as(world["st"]).get("/api/canopy-sessions/transfer-requests").json()
    assert [r["id"] for r in waiting] == [body["request_id"]]

    ok = _as(world["st"]).post(f"/api/canopy-sessions/transfer-requests/{body['request_id']}/approve")
    assert ok.status_code == 200, ok.content
    assert ok.json()["status"] == "approved"
    assert ok.json()["transfer"]["runner"] == "sarveshtewari-mbp-cdp"
    assert _bound_to(world["session"]) == "sarveshtewari-mbp-cdp"
    turn = Turn.objects.get(pk=ok.json()["transfer"]["turn_id"])
    assert turn.pinned_runner_id == world["st_box"].id
    assert "pick up the partner thread" in turn.prompt


def test_only_the_targets_administrator_can_approve(world):
    req = _ask(world["jj"], world["session"], str(world["st_box"].id)).json()
    # The requester can't approve their own ask onto a box they don't run…
    r = _as(world["jj"]).post(f"/api/canopy-sessions/transfer-requests/{req['request_id']}/approve")
    assert r.status_code == 403
    # …and a bystander can't even see it.
    r = _as(world["bystander"]).post(f"/api/canopy-sessions/transfer-requests/{req['request_id']}/approve")
    assert r.status_code == 404
    assert _bound_to(world["session"]) == "jj-mbp-cdp"


def test_admin_is_rechecked_at_decision_time(world):
    req = _ask(world["jj"], world["session"], str(world["st_box"].id)).json()
    RunnerAdmin.objects.filter(user=world["st"]).delete()
    r = _as(world["st"]).post(f"/api/canopy-sessions/transfer-requests/{req['request_id']}/approve")
    assert r.status_code in (403, 404)
    assert _bound_to(world["session"]) == "jj-mbp-cdp"


def test_a_move_onto_your_own_box_happens_now(world):
    # A thread Jonathan started that Sarvesh is in; he pulls it onto his own box.
    SessionParticipant.objects.create(session=world["session"], user=world["st"],
                                      role=SessionParticipant.EDITOR)
    res = _ask(world["st"], world["session"], "sarveshtewari-mbp-cdp")
    assert res.status_code == 200, res.content
    assert res.json()["status"] == "moved"
    assert res.json()["transferred_from"] == "jj-mbp-cdp"
    assert _bound_to(world["session"]) == "sarveshtewari-mbp-cdp"


def test_decline_leaves_the_session_where_it_is(world):
    req = _ask(world["jj"], world["session"], "sarveshtewari-mbp-cdp").json()
    r = _as(world["st"]).post(f"/api/canopy-sessions/transfer-requests/{req['request_id']}/decline",
                              data={"note": "mid-demo"}, content_type="application/json")
    assert r.status_code == 200, r.content
    assert r.json()["status"] == "declined" and r.json()["note"] == "mid-demo"
    assert _bound_to(world["session"]) == "jj-mbp-cdp"
    assert not Turn.objects.filter(chat_session=world["session"]).exists()


def test_a_second_pending_request_is_refused(world):
    assert _ask(world["jj"], world["session"], "sarveshtewari-mbp-cdp").json()["status"] == "pending"
    assert _ask(world["jj"], world["session"], "sarveshtewari-mbp-cdp").status_code == 409


def test_the_requester_can_cancel_and_ask_again(world):
    req = _ask(world["jj"], world["session"], "sarveshtewari-mbp-cdp").json()
    r = _as(world["jj"]).post(f"/api/canopy-sessions/transfer-requests/{req['request_id']}/cancel")
    assert r.json()["status"] == "cancelled"
    assert _ask(world["jj"], world["session"], "sarveshtewari-mbp-cdp").json()["status"] == "pending"


def test_an_unanswered_request_expires(world):
    req = _ask(world["jj"], world["session"], "sarveshtewari-mbp-cdp").json()
    TransferRequest.objects.filter(pk=req["request_id"]).update(
        created_at=TransferRequest.objects.get(pk=req["request_id"]).created_at
        - __import__("datetime").timedelta(hours=25))
    r = _as(world["st"]).post(f"/api/canopy-sessions/transfer-requests/{req['request_id']}/approve")
    assert r.status_code == 422 and "expired" in r.json()["detail"]
    assert _bound_to(world["session"]) == "jj-mbp-cdp"


def test_a_slack_born_session_hears_about_it(world, django_capture_on_commit_callbacks):
    from apps.slack import relay

    with mock.patch.object(relay, "notify_transfer_request", return_value=True) as notify:
        with django_capture_on_commit_callbacks(execute=True):
            req = _ask(world["jj"], world["session"], "sarveshtewari-mbp-cdp").json()
        with django_capture_on_commit_callbacks(execute=True):
            _as(world["st"]).post(f"/api/canopy-sessions/transfer-requests/{req['request_id']}/approve")
    assert [c.args[0].status for c in notify.call_args_list] == ["pending", "approved"]
    assert "asked to move this conversation to *sarveshtewari-mbp-cdp*" in relay.transfer_request_text(
        TransferRequest(session=world["session"], to_runner=world["st_box"],
                        requested_by=world["jj"], status="pending"))


def test_a_move_between_two_boxes_of_the_same_owner_never_asks(world):
    """Jonathan's two macOS accounts (ada's user-switch): same owner, same
    subscription holder — even a collaborator moving it needs no one's yes."""
    jj2 = Runner.objects.create(name="jj-other-account", workspace=world["jj_box"].workspace,
                                status=Runner.ONLINE, owner=world["jj"], host="jj2@mbp",
                                capabilities=SESSION_CAPABLE)
    SessionParticipant.objects.create(session=world["session"], user=world["st"],
                                      role=SessionParticipant.EDITOR)
    res = _ask(world["st"], world["session"], jj2.name)
    assert res.status_code == 200, res.content
    assert res.json()["status"] == "moved"
    assert _bound_to(world["session"]) == "jj-other-account"
    assert "same owner" in TransferRequest.objects.get(pk=res.json()["request_id"]).note


# --- a move asked for from inside the session's own turn ---------------------------

@pytest.fixture
def agents_chat(world):
    """jj asked in chat, and the agent answering him is what asks for the move."""
    login = User.objects.get(username="ace")
    agent = Agent.objects.create(slug="ace-agent", name="Ace", workspace=world["session"].workspace,
                                 owner=world["jj"], user=login)
    s = world["session"]
    Session.objects.filter(pk=s.pk).update(agent=agent, project="")
    SessionParticipant.objects.create(session=s, user=login, role=SessionParticipant.EDITOR)
    # Both boxes are jj's; the other box's present admin is an admin of the agent too.
    AgentAdmin.objects.create(agent=agent, user=world["st"], granted_by=world["jj"])
    Runner.objects.filter(pk=world["st_box"].pk).update(owner=world["jj"])
    world["st_box"].refresh_from_db()
    turn = Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="move this to my other box",
                               idempotency_key="q1", status=Turn.RUNNING, claimed_by=world["jj_box"],
                               initiator_kind="user", initiator_user=world["jj"])
    s.refresh_from_db()
    return {**world, "login": login, "turn": turn, "session": s}


def _end(turn):
    from apps.harness.turn_close import close_turn

    close_turn(turn, Turn.DONE, from_states=[Turn.RUNNING])


def test_a_move_asked_for_from_inside_the_turn_is_made_when_it_ends(agents_chat, django_capture_on_commit_callbacks):
    w = agents_chat
    with django_capture_on_commit_callbacks(execute=True):
        res = _ask(w["login"], w["session"], "sarveshtewari-mbp-cdp")
    assert res.status_code == 200, res.content
    assert res.json()["status"] == "after_turn" and res.json()["approvers"] == []
    assert _bound_to(w["session"]) == "jj-mbp-cdp"      # its own answer is still being written
    with django_capture_on_commit_callbacks(execute=True):
        _end(w["turn"])
    assert _bound_to(w["session"]) == "sarveshtewari-mbp-cdp"
    req = TransferRequest.objects.get(pk=res.json()["request_id"])
    assert req.status == "approved" and req.decided_by == w["login"]


def test_the_clock_makes_it_when_the_box_said_busy_past_the_end(agents_chat):
    w = agents_chat
    assert _ask(w["login"], w["session"], "sarveshtewari-mbp-cdp").json()["status"] == "after_turn"
    assert transfer_requests.tick() == 0 and _bound_to(w["session"]) == "jj-mbp-cdp"
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    assert transfer_requests.tick() == 1 and _bound_to(w["session"]) == "sarveshtewari-mbp-cdp"
    assert transfer_requests.tick() == 0


def test_from_outside_a_running_turn_is_still_refused_unless_asked_to_wait(agents_chat):
    w = agents_chat
    SessionParticipant.objects.create(session=w["session"], user=w["st"], role=SessionParticipant.EDITOR)
    assert _ask(w["st"], w["session"], "sarveshtewari-mbp-cdp").status_code == 409
    r = _as(w["st"]).post(f"/api/canopy-sessions/{w['session'].id}/transfer",
                          data={"runner": "sarveshtewari-mbp-cdp", "after_turn": True},
                          content_type="application/json")
    assert r.json()["status"] == "after_turn"


def test_a_right_lost_before_the_turn_ends_stops_the_move(agents_chat):
    w = agents_chat
    req = _ask(w["login"], w["session"], "sarveshtewari-mbp-cdp").json()["request_id"]
    Runner.objects.filter(pk=w["st_box"].pk).update(owner=w["st"])
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    transfer_requests.tick()
    assert _bound_to(w["session"]) == "jj-mbp-cdp"
    row = TransferRequest.objects.get(pk=req)
    assert row.status == "cancelled" and "administrator" in row.note


def test_a_kept_move_can_be_withdrawn_replaced_and_runs_out(agents_chat):
    w = agents_chat
    first = _ask(w["login"], w["session"], "sarveshtewari-mbp-cdp").json()["request_id"]
    second = _ask(w["login"], w["session"], "sarveshtewari-mbp-cdp").json()["request_id"]
    assert TransferRequest.objects.get(pk=first).status == "cancelled"
    r = _as(w["login"]).post(f"/api/canopy-sessions/transfer-requests/{second}/cancel")
    assert r.json()["status"] == "cancelled"
    third = _ask(w["login"], w["session"], "sarveshtewari-mbp-cdp").json()["request_id"]
    TransferRequest.objects.filter(pk=third).update(created_at=timezone.now() - timedelta(hours=25))
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    transfer_requests.tick()
    assert TransferRequest.objects.get(pk=third).status == "expired"
    assert _bound_to(w["session"]) == "jj-mbp-cdp"


def test_a_move_onto_someone_elses_box_still_waits_for_their_yes(agents_chat):
    w = agents_chat
    Runner.objects.filter(pk=w["st_box"].pk).update(owner=w["st"])
    body = _ask(w["login"], w["session"], "sarveshtewari-mbp-cdp").json()
    assert body["status"] == "pending" and body["approvers"]


# --- Stop, cancelling, and saying so in the chat -----------------------------------------

def _move(w, who="jj"):
    return _as(w[who]).get(f"/api/canopy-sessions/{w['session'].pk}").json()["move"]


@pytest.fixture
def kept(agents_chat):
    req = _ask(agents_chat["login"], agents_chat["session"], "sarveshtewari-mbp-cdp").json()["request_id"]
    return {**agents_chat, "req": req}


def _write(w):
    services.enqueue_turn(session=w["session"], origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="ok then",
                          idempotency_key="later", enqueued_by=w["jj"],
                          initiator=initiator.for_user(w["jj"], via="chat", assurance="session"))


def test_stop_drops_the_kept_move_and_the_chat_says_so(kept, django_capture_on_commit_callbacks):
    w = kept
    waiting = _move(w)
    assert waiting["state"] == "waiting" and "sarveshtewari-mbp-cdp" in waiting["text"]
    with django_capture_on_commit_callbacks(execute=True):
        assert _as(w["jj"]).post(f"/api/canopy-sessions/{w['session'].pk}/stop").json()["cancelled"]
        _end(w["turn"])
    transfer_requests.tick()
    assert _bound_to(w["session"]) == "jj-mbp-cdp"
    assert TransferRequest.objects.get(pk=w["req"]).status == "cancelled"
    said = _move(w)
    assert said["state"] == "not_moved" and "stopped by" in said["text"] and not said["can_cancel"]
    _write(w)
    assert _move(w) is None      # said until a person writes again


def test_the_person_whose_chat_it_is_may_cancel_the_agents_kept_move(kept):
    w = kept
    assert _move(w)["can_cancel"] and _move(w)["request_id"] == w["req"]
    r = _as(w["jj"]).post(f"/api/canopy-sessions/transfer-requests/{w['req']}/cancel")
    assert r.status_code == 200, r.content
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    assert transfer_requests.tick() == 0 and _bound_to(w["session"]) == "jj-mbp-cdp"
    assert "cancelled by" in _move(w)["text"]


@pytest.mark.parametrize("case", ["editor", "bystander", "deleted", "pending"])
def test_nobody_else_may_and_only_a_kept_one(kept, case):
    w = kept
    as_ = w["jj"]
    if case == "editor":
        SessionParticipant.objects.get_or_create(session=w["session"], user=w["bystander"],
                                                 defaults={"role": SessionParticipant.EDITOR})
        as_ = w["bystander"]
        assert not _move(w, "bystander")["can_cancel"]
    elif case == "bystander":
        as_ = w["bystander"]
    elif case == "deleted":
        Session.objects.filter(pk=w["session"].pk).update(content_deleted_at=timezone.now())
    else:
        TransferRequest.objects.filter(pk=w["req"]).update(status="pending")
    r = _as(as_).post(f"/api/canopy-sessions/transfer-requests/{w['req']}/cancel")
    assert r.status_code in (403, 404), r.content
    assert TransferRequest.objects.get(pk=w["req"]).status in ("after_turn", "pending")


@pytest.mark.parametrize("case", ["right_lost", "expired", "broke"])
def test_a_kept_move_that_is_not_made_says_why_in_the_chat(kept, case, monkeypatch):
    w = kept
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    if case == "right_lost":
        Runner.objects.filter(pk=w["st_box"].pk).update(owner=w["st"])
    elif case == "expired":
        TransferRequest.objects.filter(pk=w["req"]).update(created_at=timezone.now() - timedelta(hours=25))
    else:
        monkeypatch.setattr(transfer_requests, "_transfer", mock.Mock(side_effect=TypeError("secret detail")))
    transfer_requests.tick()
    said = _move(w)
    assert said["state"] == "not_moved" and "secret detail" not in said["text"]
    assert {"right_lost": "administrator", "expired": "did not end", "broke": "ask for the move again"}[case] in said["text"]


def test_open_chats_are_told_to_look(kept, monkeypatch, django_capture_on_commit_callbacks):
    sent = []
    monkeypatch.setattr("apps.realtime.groups.publish", lambda group, message: sent.append(message))
    with django_capture_on_commit_callbacks(execute=True):
        _as(kept["jj"]).post(f"/api/canopy-sessions/{kept['session'].pk}/stop")
    assert {"type": "session.move"} in sent


def test_slack_says_who_stopped_it_too(kept):
    from apps.slack.relay import transfer_request_text

    transfer_requests.stopped(kept["session"], user=kept["jj"], by="Jo")
    assert "stopped by Jo" in transfer_request_text(TransferRequest.objects.get(pk=kept["req"]))


def test_what_an_administrator_wrote_when_declining_is_for_whoever_asked(world):
    req = _ask(world["jj"], world["session"], "sarveshtewari-mbp-cdp").json()["request_id"]
    SessionParticipant.objects.create(session=world["session"], user=world["bystander"], role=SessionParticipant.VIEWER)
    r = _as(world["st"]).post(f"/api/canopy-sessions/transfer-requests/{req}/decline",
                              data={"note": "on leave"}, content_type="application/json")
    assert r.status_code == 200, r.content
    assert "on leave" in _move(world)["text"]
    assert "on leave" not in _move(world, "bystander")["text"] and "declined" in _move(world, "bystander")["text"]
