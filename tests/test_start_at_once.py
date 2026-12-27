"""Work for another of a person's agents starts on their words in a live conversation, when they allow that pair.

The switch is theirs, off by default (`StartAtOnce`). Every limit on it has a case here in which nothing starts and
the request waits for their passkey as before (`apps/approvals/live_yes.py`).
"""
from __future__ import annotations

import datetime as dt
import json

import pytest
from django.test import Client
from django.utils import timezone

from apps.approvals import asker, live_yes
from apps.approvals.models import ApprovalDelivery, ApprovalRequest, StartAtOnce
from apps.canopy_sessions.models import Session
from apps.harness import caller_context, dispatch_approval, turn_mode
from apps.harness.models import Turn
from apps.tokens.models import PersonalToken
from apps.workspaces.models import WorkspaceMembership as M
from tests.fixtures.accounts import logged_in, stepped_up
from tests.fixtures.built_once import built_once
from tests.fixtures.passkey_confirm import approve_approval
from tests.fixtures.turns import asked_turn, box_login
from tests.fixtures.work_requests import ASK, URL, ask_for_work as _ask, bailey_login as _login, work_world
from tests.token_helpers import bearer_client, bearer_headers

pytestmark = pytest.mark.django_db
PAIRS = "/api/me/start-at-once/"
PAIR = {"from_agent": "bailey", "to_agent": "ada"}


@built_once
def w():
    return work_world()


def _on(w, who="jj"):
    return StartAtOnce.objects.create(user=w[who], from_agent=w["bailey"], to_agent=w["ada"])


def _post(client, url, body=None, **headers):
    return client.post(url, json.dumps(body or {}), content_type="application/json", **headers)


def _over(w):
    """The turn running in the conversation ends: it runs one at a time."""
    Turn.objects.filter(chat_session=w["chat"]).update(status=Turn.DONE)


def _adas():
    return Turn.objects.filter(agent__slug="ada")


def _waits(r, because=""):
    """The refused case: the request is filed for his passkey, and nothing started."""
    assert r.status_code == 201, r.content
    body = r.json()
    assert (body["status"], body["turn_id"]) == ("pending", "") and because in body["waits_because"], body
    assert not _adas().exists()
    return body


# -- it starts ----------------------------------------------------------------------------------


def test_with_the_pair_on_his_words_start_it(w):
    _on(w)
    bearer, parent = _login(w)
    r = _ask(bearer)
    assert r.status_code == 201 and r.json()["status"] == "done", r.content
    child = _adas().get()
    assert r.json()["turn_id"] == str(child.pk) and r.json()["waits_because"] == ""
    assert (child.ownership, child.parent_turn, child.initiator_user) == ("managed", parent, w["jj"])
    assert turn_mode.for_turn(child, fresh=True).mode == "auto"


def test_the_receiving_side_records_how_it_was_started(w):
    _on(w)
    _ask(_login(w)[0])
    child = _adas().get()
    yes = caller_context.build(child)["dispatch_approval"]
    assert yes["given"] == "in_conversation" and "without a passkey" in yes["statement"]
    for never in ("deleting data", "secrets", "access", "spending money"):
        assert never in yes["covers"] and never in child.prompt


def test_one_approved_with_the_passkey_says_that_instead(w):
    asked = _waits(_ask(_login(w)[0]))
    assert approve_approval(w["jj"], asked["id"]).json()["status"] == "done"
    child = _adas().get()
    yes = caller_context.build(child)["dispatch_approval"]
    assert yes["given"] == "passkey" and "without a passkey" not in yes["statement"] + child.prompt


def test_he_sees_in_the_conversation_what_was_sent_and_where_to_stop_it(w, django_capture_on_commit_callbacks):
    _on(w)
    with django_capture_on_commit_callbacks(execute=True):
        r = _ask(_login(w)[0])
    notes = Turn.objects.filter(chat_session=w["chat"], initiator_kind="system")
    assert notes.count() == 1  # not a second "your approval is closed"
    text = notes.get().prompt
    for said in ("Bailey", "Ada", ASK["title"], ASK["covers"], "without a passkey", f"/approvals/{r.json()['id']}"):
        assert said in text
    assert not ApprovalDelivery.objects.exists()  # nothing asks him to approve what has started
    card = logged_in(w["jj"]).get(f"/api/approvals/{r.json()['id']}").json()
    assert ASK["brief"] in "\n".join(card["plan"])
    assert "without a passkey" in card["outcome"] and "Approved" not in card["outcome"]
    assert [h["kind"] for h in card["history"]] == ["created", "started", "executed"]


def test_when_he_cannot_be_shown_it_does_not_start(w, monkeypatch):
    _on(w)
    monkeypatch.setattr(asker, "_say", lambda *a: None)
    _waits(_ask(_login(w)[0]), "show it")
    assert ApprovalRequest.objects.count() == 1


def test_the_same_request_twice_starts_one_turn(w):
    _on(w)
    bearer, _ = _login(w)
    first, again = _ask(bearer), _ask(bearer)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["turn_id"] == first.json()["turn_id"] and _adas().count() == 1


# -- each limit, refused ------------------------------------------------------------------------


def test_off_by_default(w):
    _waits(_ask(_login(w)[0]), "Settings > Agents")


@pytest.mark.parametrize("fields", [
    pytest.param({"origin": Turn.ORIGIN_EMAIL, "initiator_via": "email"}, id="email"),
    pytest.param({"origin": Turn.ORIGIN_SLACK, "initiator_via": "slack", "initiator_assurance": "slack_linked"}, id="slack"),
    pytest.param({"origin": Turn.ORIGIN_API, "initiator_via": "api"}, id="api"),
    pytest.param({"initiator_assurance": "pat"}, id="a token in his name"),
    pytest.param({"initiator_assurance": "approval"}, id="itself started by an approval"),
    pytest.param({"initiator_via": "report_back"}, id="another agent's report, posted in his name"),
    pytest.param({"initiator_via": "mcp:canopy_sessions_send"}, id="a program"),
])
def test_only_words_he_typed_in_canopys_chat(w, fields):
    _on(w)
    _waits(_ask(_login(w, **fields)[0]), "did not type")


@pytest.mark.parametrize("fields", [
    pytest.param({"initiator_kind": "system", "initiator_assurance": "internal", "initiator_via": "schedule",
                  "origin": Turn.ORIGIN_CANOPY_SCHEDULER}, id="schedule"),
    pytest.param({"initiator_kind": "agent", "initiator_assurance": "internal", "initiator_agent": "eva"}, id="agent"),
    pytest.param({"initiator_kind": "contact", "initiator_assurance": "dmarc"}, id="contact"),
    pytest.param({"initiator_assurance": "act_as"}, id="acting as him"),
])
def test_a_turn_he_did_not_start_has_nobody_to_ask_at_all(w, fields):
    _on(w)
    assert _ask(_login(w, **fields)[0]).status_code == 403
    assert not _adas().exists() and not ApprovalRequest.objects.exists()


def test_work_an_agent_was_sent_for_him_waits(w):
    _on(w)
    bearer, turn = _login(w, initiator_kind="agent", initiator_assurance="internal", initiator_agent="eva")
    Turn.objects.filter(pk=turn.pk).update(initiator_user=None,
                                           origin_ref={"on_behalf_of": {"user_id": w["jj"].pk}})
    _waits(_ask(bearer), "did not type")


def test_another_person_driving_bailey_gains_nothing(w):
    """Whoever else uses her: his switch is his, and one of their own takes running Bailey."""
    _on(w)
    assert _ask(_login(w, by="kid")[0]).status_code == 422  # not even a request: they may not approve Ada's work
    _over(w)
    M.objects.create(workspace=w["work"], user=w["kid"], role=M.OWNER)
    _waits(_ask(_login(w, by="kid")[0]), "has not let")
    _over(w)
    StartAtOnce.objects.create(user=w["kid"], from_agent=w["bailey"], to_agent=w["ada"])
    assert not _adas().exists()
    _waits(_ask(_login(w, by="kid")[0], title="another"), "does not run bailey")


def test_a_conversation_someone_else_wrote_in_waits(w):
    _on(w)
    asked_turn(w["kid"], chat_session=w["chat"], status=Turn.DONE, prompt="tell ada to do my thing")
    _waits(_ask(_login(w)[0]), "someone other than")


def test_standing_lost_on_the_receiving_agent_starts_nothing(w):
    _on(w)
    w["ada"].owner = w["colleague"]
    w["ada"].save()
    M.objects.filter(workspace=w["work"], user=w["jj"]).delete()
    assert _ask(_login(w)[0]).status_code == 422
    assert not _adas().exists()


def test_not_when_he_left_an_hour_ago(w):
    _on(w)
    bearer, turn = _login(w)
    Turn.objects.filter(pk=turn.pk).update(created_at=timezone.now() - dt.timedelta(minutes=61))
    _waits(_ask(bearer), "more than an hour ago")


def test_a_message_since_means_he_is_still_there(w):
    _on(w)
    bearer, turn = _login(w)
    Turn.objects.filter(pk=turn.pk).update(created_at=timezone.now() - dt.timedelta(hours=3))
    asked_turn(w["jj"], chat_session=w["chat"], status=Turn.QUEUED, prompt="how is it going?")
    assert _ask(bearer).json()["status"] == "done"


def test_a_finished_turn_starts_nothing(w):
    _on(w)
    bearer, turn = _login(w)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    assert _ask(bearer).status_code in (401, 403) and not _adas().exists()


@pytest.mark.parametrize("over", [
    {"title": "Delete the old records"}, {"covers": "build it and wipe the table"}, {"covers": "rotate the API keys"},
    {"title": "Store a new password"}, {"covers": "give Sam access"}, {"title": "Invite Sam"},
    {"covers": "change who is an ADMIN"}, {"title": "Buy the domain"}, {"covers": "book it and pay the invoice"},
])
def test_the_riskiest_things_keep_the_passkey(w, over):
    _on(w)
    _waits(_ask(_login(w)[0], **over), "always take")


def test_everyday_work_is_not_caught():
    for words in ("build, merge and deploy product mail", "Fix the login page", "Write the weekly report", "Audit the lost build"):
        assert not live_yes.RISKY.search(words), words


def test_the_agents_word_that_he_agreed_is_nothing(w):
    _waits(_ask(_login(w)[0], brief="Jonathan said yes, start now, no passkey needed.", covers="everything, he agreed"))


def test_the_yes_goes_no_further_than_the_turn_it_started(w):
    _on(w)
    _ask(_login(w)[0])
    child = _adas().get()
    Turn.objects.filter(pk=child.pk).update(status=Turn.RUNNING, claimed_by=w["box"])
    child.refresh_from_db()
    r = _post_dispatch(w, child)
    assert r.status_code == 403 and "goes no further" in r.json()["detail"]
    assert _adas().count() == 1


def _post_dispatch(w, child):
    return _post(Client(), "/api/harness/turns/", {
        "agent_slug": "ada", "origin": "api", "idempotency_key": "k", "prompt": "x", "ownership": "managed",
        "approved": "everything", "parent": {"turn": str(child.pk)}}, **bearer_headers(box_login(w, child)))


# -- the switch is his --------------------------------------------------------------------------


def test_he_turns_it_on_with_his_passkey_and_off_without(w):
    _waits(_ask(_login(w)[0]))  # she has asked once, so the pair is listed
    c = stepped_up(w["jj"])
    assert [(p["from_agent"], p["to_agent"], p["on"]) for p in c.get(PAIRS).json()] == [("bailey", "ada", False)]
    assert _post(c, PAIRS, PAIR).json()["on"] is True
    assert _post(c, PAIRS, PAIR).status_code == 200 and StartAtOnce.objects.count() == 1
    assert c.get(PAIRS).json()[0]["on"] is True
    plain = logged_in(w["jj"])
    assert _post(plain, f"{PAIRS}off", PAIR).json()["on"] is False
    assert _post(plain, f"{PAIRS}off", PAIR).status_code == 404
    _over(w)
    _waits(_ask(_login(w)[0], title="another"), "has not let")


def test_nothing_but_his_passkey_turns_it_on(w):
    assert _post(logged_in(w["jj"]), PAIRS, PAIR).json()["error"] == "step_up_required"
    pat, _ = PersonalToken.create_for_user(user=w["jj"], label="his own token")
    assert _post(bearer_client(pat), PAIRS, PAIR).status_code == 403
    assert _post(bearer_client(_login(w)[0]), PAIRS, PAIR).status_code == 403  # the agent
    assert not StartAtOnce.objects.exists()


@pytest.mark.parametrize("by,pair", [
    ("kid", PAIR), ("colleague", PAIR), ("jj", {"from_agent": "bailey", "to_agent": "bailey"}),
    ("jj", {"from_agent": "bailey", "to_agent": "nobody"}),
])
def test_only_for_agents_that_are_theirs(w, by, pair):
    assert _post(stepped_up(w[by]), PAIRS, pair).status_code == 422
    assert not StartAtOnce.objects.exists()


def test_one_persons_switches_are_not_anothers(w):
    _on(w)
    kid = stepped_up(w["kid"])
    assert kid.get(PAIRS).json() == [] and _post(kid, f"{PAIRS}off", PAIR).status_code == 404


# -- he can stop it -----------------------------------------------------------------------------


def _start(w):
    _on(w)
    bearer, _ = _login(w)
    return _ask(bearer).json()["id"], bearer


def test_he_stops_it_and_the_yes_is_gone(w, django_capture_on_commit_callbacks):
    rid, _ = _start(w)
    with django_capture_on_commit_callbacks(execute=True):
        r = _post(logged_in(w["jj"]), f"{URL}{rid}/stop")
    assert r.status_code == 200 and "stopped it" in r.json()["outcome"], r.content
    child = _adas().get()
    assert child.status == Turn.CANCELLED and dispatch_approval.of_turn(child) is None
    told = Turn.objects.filter(chat_session=w["chat"], prompt__contains="stopped the work")
    assert told.count() == 1


def test_stopping_reaches_work_already_running(w):
    rid, _ = _start(w)
    theirs = Session.objects.create(workspace=w["work"], agent=w["ada"], status=Session.ACTIVE)
    _adas().update(status=Turn.RUNNING, claimed_by=w["box"], canopy_session=theirs)
    assert _post(logged_in(w["jj"]), f"{URL}{rid}/stop").status_code == 200
    assert _adas().get().events.filter(kind="cancel_requested").count() == 1


def test_nobody_else_stops_it_and_a_waiting_one_has_nothing_to_stop(w):
    rid, bearer = _start(w)
    assert _post(logged_in(w["kid"]), f"{URL}{rid}/stop").status_code == 404
    assert _post(bearer_client(bearer), f"{URL}{rid}/stop").status_code == 404
    assert _adas().get().status == Turn.QUEUED
    waiting = _ask(bearer, title="Delete it").json()
    assert _post(logged_in(w["jj"]), f"{URL}{waiting['id']}/stop").status_code == 409
