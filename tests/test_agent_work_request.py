"""One person's agent hands work to their agent in ANOTHER organisation, carrying their yes (`agent.work_request`).

Jonathan asks bailey (his family's organisation) for something that is ada's (his company's). bailey's login cannot
see ada, so it cannot carry his yes there. It asks him instead: he reads the brief and approves with his passkey, and
ada's turn is his own verified request for exactly that. Pinned: canopy works out the person; only they see or decide
it; their standing on the target is asked when it is filed and when it is approved; one approval starts one turn; and
the asking agent learns nothing of agents its person cannot approve work for.
"""
from __future__ import annotations

import json

import pytest
from django.test import Client

from apps.agents.models import Agent
from apps.approvals import authority, cards
from apps.approvals.models import ApprovalRequest
from apps.canopy_sessions import child_signals, lineage_api
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.harness import caller_context, turn_mode
from apps.harness.dispatch_marker import NOT_APPROVAL_SENTENCE
from apps.harness.models import Turn
from apps.harness.turn_close import close_turn
from apps.tokens.models import PersonalToken
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership as M
from tests.access_helpers import editors_run
from tests.fixtures.accounts import logged_in
from tests.fixtures.built_once import built_once
from tests.fixtures.passkey_confirm import approve_approval
from tests.fixtures.work_requests import ASK, URL, ask_for_work as _ask, bailey_login as _login, work_world
from tests.token_helpers import bearer_headers

pytestmark = pytest.mark.django_db
@built_once
def w():
    return work_world()


def _asked(w, **over):
    bearer, turn = _login(w)
    r = _ask(bearer, **over)
    assert r.status_code == 201, r.content
    return r.json(), bearer, turn


def _started(w, **over):
    asked, bearer, parent = _asked(w, **over)
    r = approve_approval(w["jj"], asked["id"])
    assert r.status_code == 200 and r.json()["status"] == "done", r.content
    return Turn.objects.get(agent=w["ada"]), asked, bearer, parent


# -- the yes arrives ----------------------------------------------------------------------------


def test_bailey_cannot_reach_ada_any_other_way(w):
    bearer, turn = _login(w)
    r = Client().post("/api/harness/turns/", json.dumps(
        {"agent_slug": "ada", "origin": "api", "idempotency_key": "k", "prompt": "x", "ownership": "managed",
         "approved": "everything", "parent": {"turn": str(turn.pk)}}),
        content_type="application/json", **bearer_headers(bearer))
    assert r.status_code in (403, 404) and not Turn.objects.filter(agent=w["ada"]).exists()


def test_asking_starts_nothing(w):
    asked, *_ = _asked(w)
    assert asked["status"] == "pending" and asked["turn_id"] == ""
    assert asked["approve_url"].endswith(f"/approvals/{asked['id']}")
    assert not Turn.objects.filter(agent=w["ada"]).exists()


def test_approved_it_is_his_own_verified_request_for_that_and_runs_auto(w):
    child, _asked_out, _bearer, parent = _started(w)
    envelope = caller_context.build(child)
    assert (envelope["verified"], envelope["relationship"], envelope["who"]["user"]["email"]) == (
        True, "owner", "jj@dimagi.com")
    yes = envelope["dispatch_approval"]
    assert (yes["approved_by"], yes["scope"], yes["dispatched_by"], yes["parent_turn"]) == (
        "jj@dimagi.com", ASK["covers"], "bailey", str(parent.pk))
    assert turn_mode.for_turn(child, fresh=True).mode == "auto"
    assert child.prompt.startswith(f"# {ASK['title']}\n\n{ASK['brief']}")
    assert NOT_APPROVAL_SENTENCE not in child.prompt and f"“{ASK['covers']}”" in child.prompt


def test_bailey_follows_the_work_and_his_conversation_lists_the_yes(w):
    child, asked, bearer, parent = _started(w)
    assert (child.ownership, child.parent_turn, child.parent_session) == ("managed", parent, w["chat"])
    seen = Client().get(f"{URL}{asked['id']}", **bearer_headers(bearer)).json()
    assert (seen["status"], seen["turn_id"]) == ("done", str(child.pk))
    info = logged_in(w["jj"]).get(f"/api/canopy-sessions/{w['chat'].pk}/info").json()
    assert [(r["agent_slug"], r["scope"]) for r in info["carried_approvals"]] == [("ada", ASK["covers"])]


def test_the_conversation_that_asked_hears_a_no(w, django_capture_on_commit_callbacks):
    asked, *_ = _asked(w)
    with django_capture_on_commit_callbacks(execute=True):
        r = logged_in(w["jj"]).post(f"/api/approvals/{asked['id']}/decide",
                                    json.dumps({"decision": "decline", "comment": "not now"}),
                                    content_type="application/json")
    assert r.status_code == 200, r.content
    assert not Turn.objects.filter(agent=w["ada"]).exists()
    told = Turn.objects.filter(chat_session=w["chat"]).order_by("-created_at").first()
    assert told.initiator_kind == "system" and "not now" in told.prompt


# -- what he reads ------------------------------------------------------------------------------


def test_the_page_shows_the_whole_brief_and_what_the_yes_covers(w):
    asked, *_ = _asked(w, brief="x" * 11000 + " the end")
    card = logged_in(w["jj"]).get(f"/api/approvals/{asked['id']}").json()
    plan = "\n".join(card["plan"])
    assert "x" * 11000 + " the end" in plan and ASK["covers"] in plan and "without stopping to ask" in plan
    assert card["title"] == f"Ask Ada to: {ASK['title']}" and card["step_up"] and card["can_decide"]


def test_nobody_else_sees_it_or_decides_it(w):
    asked, *_ = _asked(w)
    for other in ("kid", "colleague"):
        c = logged_in(w[other])
        assert c.get(f"/api/approvals/{asked['id']}").status_code == 404
        assert c.get(f"{URL}{asked['id']}").status_code == 404
        assert approve_approval(w[other], asked["id"]).status_code == 404
    assert not Turn.objects.filter(agent=w["ada"]).exists()


def test_the_kind_itself_takes_only_his_yes(w):
    """The page's 404 stands in front; the decision asks again (`services.decide`)."""
    asked, *_ = _asked(w)
    req = ApprovalRequest.objects.get(pk=asked["id"])
    assert [authority.may_approve(req, w[u]) for u in ("jj", "kid", "colleague")] == [True, False, False]


def test_a_click_without_the_passkey_is_not_a_yes(w):
    asked, bearer, _ = _asked(w)
    decide = {"decision": "approve"}
    r = logged_in(w["jj"]).post(f"/api/approvals/{asked['id']}/decide", json.dumps(decide), content_type="application/json")
    assert r.status_code == 403 and r.json()["error"] == "passkey_for_this_request"
    r = Client().post(f"/api/approvals/{asked['id']}/decide", json.dumps(decide), content_type="application/json",
                      **bearer_headers(bearer))
    assert r.status_code == 404  # the agent that asked
    assert not Turn.objects.filter(agent=w["ada"]).exists()


# -- one request, one turn ----------------------------------------------------------------------


def test_one_approval_starts_one_turn(w):
    child, asked, bearer, _ = _started(w)
    assert approve_approval(w["jj"], asked["id"]).status_code == 409
    again = _ask(bearer)
    assert again.status_code == 200 and again.json()["turn_id"] == str(child.pk)
    assert Turn.objects.filter(agent=w["ada"]).count() == 1


def test_other_words_are_another_request(w):
    asked, bearer, _ = _asked(w)
    other = _ask(bearer, brief=ASK["brief"] + " And tell nobody.")
    assert other.status_code == 201 and other.json()["id"] != asked["id"]


def test_only_so_many_wait_at_once(w):
    bearer, _ = _login(w)
    assert [_ask(bearer, title=f"job {n}").status_code for n in range(6)] == [201] * 5 + [409]
    assert _ask(bearer, title="job 0").status_code == 200  # the same one again is read back, not refused


# -- whose yes counts ---------------------------------------------------------------------------


def test_an_agent_he_cannot_approve_reads_the_same_as_none(w):
    bearer, _ = _login(w, by="kid")
    real, none = _ask(bearer), _ask(bearer, agent="nobody")
    assert (real.status_code, none.status_code) == (422, 422)
    assert real.json()["detail"].replace("ada", "X") == none.json()["detail"].replace("nobody", "X")
    assert not ApprovalRequest.objects.exists()


def test_an_editors_yes_counts_but_the_work_still_asks(w):
    editors_run(w["ada"], manual_only=False)
    wsvc.ensure_member(w["home"], w["colleague"], M.EDITOR)
    SessionParticipant.objects.create(session=w["chat"], user=w["colleague"], role=SessionParticipant.EDITOR)
    r = _ask(_login(w, by="colleague")[0])
    assert r.status_code == 201, r.content
    assert "still checks with you" in "\n".join(ApprovalRequest.objects.get().plan)
    assert approve_approval(w["colleague"], r.json()["id"]).json()["status"] == "done"
    child = Turn.objects.get(agent=w["ada"])
    assert child.requested_turn_mode == "" and turn_mode.for_turn(child, fresh=True).mode == "manual"


def test_an_editor_the_owner_reviews_cannot_approve(w):
    editors_run(w["ada"], manual_only=True)
    wsvc.ensure_member(w["home"], w["colleague"], M.EDITOR)
    assert _ask(_login(w, by="colleague")[0]).status_code == 422


def test_standing_lost_before_the_yes_starts_nothing(w):
    asked, *_ = _asked(w)
    Agent.objects.filter(pk=w["ada"].pk).update(owner=w["colleague"])
    M.objects.filter(workspace=w["work"], user=w["jj"]).delete()
    assert approve_approval(w["jj"], asked["id"]).json().get("status") != "done"
    assert not Turn.objects.filter(agent=w["ada"]).exists()


# -- who may ask --------------------------------------------------------------------------------


def test_a_stored_token_has_nobody_to_ask(w):
    bearer, _ = PersonalToken.create_for_user(user=w["bailey"].user, label="stored")
    assert _ask(bearer).status_code == 403


@pytest.mark.parametrize("fields", [{"initiator_assurance": "widget"},
                                    {"initiator_kind": "system", "initiator_assurance": "internal"}])
def test_a_turn_no_verified_person_asked_for_cannot(w, fields):
    assert _ask(_login(w, **fields)[0]).status_code == 403
    assert not ApprovalRequest.objects.exists()


def test_a_person_cannot_file_one_and_the_general_route_refuses_it(w):
    c = logged_in(w["jj"])
    assert c.post(URL, json.dumps(ASK), content_type="application/json").status_code == 403
    forged = {**ASK, "person": w["jj"].pk, "asked_by": "bailey", "turn": str(_login(w)[1].pk)}
    r = c.post("/api/approvals/", json.dumps({"kind": "agent.work_request", "params": forged}),
               content_type="application/json")
    assert r.status_code == 422 and "its own route" in r.json()["detail"]


@pytest.mark.parametrize("over", [{"person": 1}, {"covers": "  "}, {"brief": ""}, {"covers": "x" * 301},
                                  {"covers": "a <!-- b"}, {"brief": "x" * 12001}])
def test_a_request_it_cannot_take_is_refused(w, over):
    assert _ask(_login(w)[0], **over).status_code == 422
    assert not ApprovalRequest.objects.exists()


def test_a_sensitive_conversations_words_stay_in_it(w, monkeypatch):
    from apps.harness import sensitivity
    monkeypatch.setattr(sensitivity, "any_sensitive", lambda *a: True)
    r = _ask(_login(w)[0])
    assert r.status_code == 422 and "sensitive" in r.json()["detail"]


def test_the_link_is_about_him_not_a_workspace(w):
    asked, *_ = _asked(w)
    assert cards.url(ApprovalRequest.objects.get(pk=asked["id"])) == f"/approvals/{asked['id']}"


# -- the session it started, which bailey's login cannot open --------------------------------------


@pytest.fixture
def far(w, settings):
    """ada's session for the approved work, managed by bailey, as its runner makes it: `(child, its turn, bearer)`."""
    settings.CHAT_STUB_EXECUTOR = False
    child, _asked_out, bearer, _parent = _started(w)
    session = Session.objects.create(workspace=w["work"], agent=w["ada"], title="the work", origin="runner",
                                     ownership="managed", owner_agent=w["bailey"], relation="dispatch",
                                     parent_session=w["chat"], parent_turn=child.parent_turn)
    Turn.objects.filter(pk=child.pk).update(canopy_session=session, status=Turn.RUNNING)
    child.refresh_from_db()
    return session, child, bearer


CANNOT = "you cannot open it, write in it, answer it or close it"


def _close(headers, session):
    return Client().post(f"/api/canopy-sessions/{session.pk}/close?take_reports=true", **headers)


def test_the_asking_agent_is_told_the_session_closes_itself(w, far):
    session, _turn, bearer = far
    r = _close(bearer_headers(bearer), session)
    assert r.status_code == 200, r.content
    assert (r.json()["ok"], r.json()["reason"]) == (False, "out_of_reach")
    assert "do not ask the person" in r.json()["detail"]
    session.refresh_from_db()
    assert session.status == Session.ACTIVE     # nothing it may not do became possible
    assert Client().get(f"/api/canopy-sessions/{session.pk}", **bearer_headers(bearer)).status_code == 404


def test_every_other_agent_still_learns_nothing_of_it(w, far):
    session, *_ = far
    Session.objects.filter(pk=session.pk).update(owner_agent=w["ada"])
    assert _close(bearer_headers(far[2]), session).status_code == 404


@pytest.mark.parametrize("kind", lineage_api.KINDS)
def test_its_reports_say_what_bailey_can_do_about_it(w, far, kind):
    text = lineage_api.report_prompt(far[0], w["jj"], "It is live.", kind=kind, agent=w["ada"])
    assert CANNOT in text and text.index(CANNOT) < text.index("<report ")


def test_canopys_own_messages_about_it_say_so_too(w, far, django_capture_on_commit_callbacks):
    session, turn, _ = far
    child_signals.tell_asked(session.pk, {"question": "Which one?", "options": [{"number": 1, "label": "This"}]})
    with django_capture_on_commit_callbacks(execute=True):
        close_turn(turn, Turn.FAILED, "stopped", from_states=[Turn.RUNNING])
    told = Turn.objects.filter(chat_session=w["chat"], initiator_via__in=["child_asked", "child_failed"])
    assert sorted(t.initiator_via for t in told) == ["child_asked", "child_failed"]
    assert all(CANNOT in t.prompt for t in told)


def test_work_that_never_got_a_session_says_so_too(w, django_capture_on_commit_callbacks):
    child, *_ = _started(w)
    with django_capture_on_commit_callbacks(execute=True):
        close_turn(child, Turn.FAILED, "no box", from_states=[Turn.QUEUED])
    assert CANNOT in Turn.objects.get(chat_session=w["chat"], initiator_via="child_failed").prompt


def test_the_envelope_marks_it(w, far):
    listed = child_signals.children_of(w["chat"])
    assert [CANNOT in c["note"] and f"/sessions/{far[0].pk}" in c["note"] for c in listed] == [True]
    assert not child_signals.is_managing(w["chat"])     # so no tool to close or answer it is offered
    do = caller_context._managed_children(Turn(chat_session=w["chat"]))["do"]
    assert do.index("do not try to close it") < do.index("Close one as soon as")


def test_closing_one_canopy_closed_already_says_that(w, far):
    Session.objects.filter(pk=far[0].pk).update(status=Session.ARCHIVED)
    assert _close(bearer_headers(far[2]), far[0]).json()["reason"] == "already_closed"


def test_a_session_in_its_own_workspace_is_still_baileys_to_close(w, far):
    session, *_ = far
    near = Session.objects.create(workspace=w["home"], agent=w["bailey"], ownership="managed", owner_agent=w["bailey"],
                                  parent_session=w["chat"], parent_turn=session.parent_turn)
    assert CANNOT not in lineage_api.report_prompt(near, w["jj"], "Done.", agent=w["bailey"])
    assert _close(bearer_headers(far[2]), near).json()["ok"]
