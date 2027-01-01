"""One open question per alert, however many chats look at it (`alerts.open_question`).

Two chats of one agent each looked into the same alert and asked its owner the same thing: the first had handed the
alert over with its question, and nothing the second read said that a question was with them.
"""
from __future__ import annotations

import datetime as dt
import sys
import types

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert, AlertEvent
from apps.canopy_sessions import content_deletion
from apps.canopy_sessions.models import Message, Session
from apps.harness import alert_work, auto_debug, sensitivity
from apps.harness.models import FailureInvestigation, Runner, Turn, TurnAgentToken
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in
from tests.fixtures.repair_agent import looks_into_failures
from tests.token_helpers import bearer_client

pytestmark = pytest.mark.django_db

KIND = "fake_question_kind"
FIX = alerts.Action(id="fix", label="Fix", closes=True)
HANDBACK = "/api/canopy-sessions/lineage/handback"
WORDS = "May the old copy be thrown away?"


@pytest.fixture()
def w(monkeypatch):
    owner = User.objects.create_user("owner", "owner@dimagi.com", "pw")
    bob = User.objects.create_user("bob", "bob@dimagi.com", "pw")
    login = User.objects.create_user("helper", "helper@dimagi-ai.com", "pw")
    other_login = User.objects.create_user("second", "second@dimagi-ai.com", "pw")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    for user, role in ((owner, "owner"), (bob, "editor"), (login, "editor"), (other_login, "editor")):
        WorkspaceMembership.objects.get_or_create(workspace=ws, user=user, defaults={"role": role})
    agent = looks_into_failures(Agent.objects.create(
        slug="helper", name="Helper", email="helper@dimagi-ai.com", workspace=ws, owner=owner, user=login))
    other = Agent.objects.create(slug="second", name="Second", email="second@dimagi-ai.com", workspace=ws,
                                 owner=owner, user=other_login)
    mod = types.ModuleType("tests._fake_question_source")
    mod.KIND, mod.SEVERITY, mod.CONFIRM_WITHIN, mod.HANDLER = KIND, Alert.ACTION, None, alerts.AGENT
    mod.CLOSING_ACTION_IDS = ("fix",)
    mod.offered = {u.pk: [FIX] for u in (owner, bob, login, other_login)}
    mod.reconcile = lambda now: []
    mod.actions = lambda alert, user: list(mod.offered.get(user.pk, []))
    mod.perform = lambda alert, user, action_id: None
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    monkeypatch.setattr(alerts, "SOURCES", [mod.__name__])
    box = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, workspace=ws, location=Runner.LOCAL, owner=owner,
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now(), host="cloud-1")
    return types.SimpleNamespace(owner=owner, bob=bob, login=login, other_login=other_login, ws=ws, agent=agent,
                                 other=other, source=mod, box=box, n=0)


def _tick(w, **kw):
    alerts.apply_reconcile(KIND, [alerts.Raise(subject_key="thing", workspace="acme", title="It broke", url="/x",
                                               scopes=("workspace:acme",), **kw)], timezone.now())
    return Alert.objects.get(kind=KIND)


def _chat(w, *, agent=None, person=None, discovered=False):
    """A chat a person has with the agent, its turn running; `client` is the agent's login for that turn.
    `discovered`: one its runner made for the turn (mail, dispatched work), which the agent's login may read."""
    agent = agent or w.agent
    w.n += 1
    s = Session.objects.create(
        workspace=w.ws, agent=agent, title="chat", created_by=None if discovered else person or w.owner,
        origin=Session.ORIGIN_RUNNER if discovered else Session.ORIGIN_WEB)
    turn = _say(w, s, person=person, agent=agent)
    raw, token = PersonalToken.create_for_user(user=agent.user, label="turn")
    TurnAgentToken.objects.create(turn=turn, runner=w.box, token=token)
    return types.SimpleNamespace(session=s, turn=turn, client=bearer_client(raw), agent=agent)


def _say(w, session, *, person=None, agent=None, **kw):
    w.n += 1
    linked = ({"chat_session": session} if session.created_by_id else
              {"agent": agent or w.agent, "canopy_session": session, "origin": Turn.ORIGIN_EMAIL})
    Turn.objects.filter(sensitivity.turns_of_q(session.pk)).update(status=Turn.DONE)  # a chat runs one at a time
    return Turn.objects.create(**{**dict(
        origin=Turn.ORIGIN_API, idempotency_key=f"t{w.n}", prompt=f"message {w.n}",
        status=Turn.RUNNING, claimed_by=w.box, claimed_at=timezone.now(), started_at=timezone.now(),
        initiator_kind="user", initiator_assurance="session", initiator_user=person or w.owner), **linked, **kw})


def _ask(chat, alert, words=WORDS, kind="asks"):
    return chat.client.post(HANDBACK, {"kind": kind, "turn_id": str(chat.turn.pk), "alert": alert.pk,
                                       "question": words}, content_type="application/json")


def _hand(chat, alert, to="owner@dimagi.com"):
    return chat.client.post(f"/api/me/alerts/{alert.pk}/hand-off", {"what_to_do": WORDS, "to_email": to},
                            content_type="application/json")


def _read(client, alert):
    r = client.get(f"/api/me/alerts/{alert.pk}")
    assert r.status_code == 200, r.content
    return r.json()["question"]


# -- the second chat is told, and refused ---------------------------------------------------------

def test_a_second_chat_sees_that_the_alert_was_handed_over_with_a_question(w):
    a = _tick(w)
    first, second = _chat(w, discovered=True), _chat(w)
    r = _hand(first, a)
    assert r.status_code == 200, r.content
    [row] = second.client.get("/api/me/alerts/").json()
    assert row["question"]["words"] == WORDS and row["question"]["agent"] == "helper" and row["question"]["asked_at"]
    assert row["question"]["url"] == f"/w/acme/sessions/{first.session.pk}"  # its own work: its login reads it
    assert _read(second.client, a) == row["question"]
    # Recording the same question again is refused, with that answer, and the handback is not marked.
    r = _ask(second, a)
    assert r.status_code == 409, r.content
    assert r.json()["code"] == "already-asked" and WORDS in r.json()["detail"]
    second.session.refresh_from_db()
    assert second.session.handback == ""
    assert a.questions.get().session == first.session


def test_a_question_asked_in_a_chat_is_on_the_alert(w, mailoutbox):
    a = _tick(w)
    first, second = _chat(w), _chat(w)
    assert _ask(first, a).status_code == 200
    first.session.refresh_from_db()
    assert first.session.handback == "asks"
    assert _read(second.client, a)["agent"] == "helper"
    assert _ask(second, a).status_code == 409
    assert _hand(second, a).status_code == 409  # nor by handing it over, which would mail it
    assert Alert.objects.get(pk=a.pk).handler_agent == w.agent
    assert mailoutbox == []  # recording a question tells nobody
    # The chat that asked may put it better, and may hand the alert over.
    assert _ask(first, a, "May the old copy go?").status_code == 200
    assert a.questions.get().words == "May the old copy go?"
    assert _hand(first, a).status_code == 200


def test_another_agent_and_another_question_are_refused_too(w):
    a = _tick(w)
    assert _ask(_chat(w), a).status_code == 200
    r = _ask(_chat(w, agent=w.other), a, "Should the machine be made bigger?")
    assert r.status_code == 409 and WORDS not in r.content.decode()


def test_the_agents_own_alert_turn_is_told(w):
    a = _tick(w)
    assert "do not ask again" not in alert_work.prompt([a])
    _ask(_chat(w), a)
    a.refresh_from_db()
    line = alert_work.prompt([a])
    assert "a person was asked about it" in line and "do not ask again" in line and WORDS not in line


def test_two_at_once_the_second_waits_for_the_row_and_is_refused(w):
    """Both read "nobody asked"; what counts is re-read under the row's lock."""
    a = _tick(w)
    first, second = _chat(w), _chat(w)
    stale = Alert.objects.get(pk=a.pk)
    alerts.ask(a, words=WORDS, session=first.session)
    with pytest.raises(alerts.AlreadyAsked):
        alerts.ask(stale, words=WORDS, session=second.session)


# -- who reads what -------------------------------------------------------------------------------

def test_the_words_and_the_link_are_for_those_who_read_the_chat(w):
    a = _tick(w)
    chat = _chat(w)
    _ask(chat, a)
    mine = _read(logged_in(w.owner), a)
    assert mine["words"] == WORDS and mine["url"].endswith(str(chat.session.pk))
    theirs = _read(logged_in(w.bob), a)
    assert (theirs["agent"], theirs["words"], theirs["url"]) == ("helper", "", "") and theirs["asked_at"]
    assert _read(_chat(w, agent=w.other).client, a)["words"] == ""
    # The history is read by everyone who sees the alert, so it never holds the words.
    r = logged_in(w.bob).get(f"/api/me/alerts/{a.pk}/history")
    assert (r.json()[-1]["kind"], r.json()[-1]["actor_email"]) == ("asked", "")
    assert WORDS not in r.content.decode() and str(chat.session.pk) not in r.content.decode()


def test_a_request_kept_to_the_alerts_workspace_is_not_given_a_chat_outside_it(w):
    a = _tick(w)
    chat = _chat(w)
    _ask(chat, a)
    side = Workspace.objects.create(slug="side", display_name="Side", created_by=w.owner)
    WorkspaceMembership.objects.create(user=w.owner, workspace=side, role="owner")
    Session.objects.filter(pk=chat.session.pk).update(workspace=side)
    assert _read(logged_in(w.owner), a)["words"] == WORDS
    r = logged_in(w.owner).get(f"/api/w/acme/me/alerts/{a.pk}")
    assert r.status_code == 200, r.content
    q = r.json()["question"]
    assert (q["agent"], q["words"], q["url"]) == ("helper", "", "")


def test_what_a_hand_off_asked_is_read_by_those_who_read_its_history(w):
    a = _tick(w)
    _hand(_chat(w), a)
    q = _read(logged_in(w.bob), a)
    assert (q["words"], q["url"]) == (WORDS, "")
    # An agent reading it FOR the person it was handed to is judged on its own access, not theirs.
    w.source.offered.pop(w.other_login.pk)
    q = _read(_chat(w, agent=w.other).client, a)
    assert (q["agent"], q["words"], q["url"]) == ("helper", "", "")


def test_an_alert_the_caller_cannot_read_takes_no_question(w):
    a = _tick(w)
    w.source.offered.pop(w.other_login.pk)
    chat = _chat(w, agent=w.other)
    assert _ask(chat, a).status_code == 404
    chat.session.refresh_from_db()
    assert chat.session.handback == "" and not a.questions.exists()


def test_a_sensitive_conversations_words_are_not_kept(w, monkeypatch):
    a = _tick(w)
    chat = _chat(w)
    monkeypatch.setattr("apps.harness.sensitivity.is_sensitive", lambda obj: obj == chat.session)
    alerts.ask(a, words=WORDS, session=chat.session)
    assert a.questions.get().words == "" and alerts.open_question(a) is not None


def test_deleting_the_chats_words_deletes_them_here(w):
    a = _tick(w)
    chat = _chat(w)
    _ask(chat, a)
    Turn.objects.update(status=Turn.DONE)
    content_deletion.delete_content(chat.session, by=w.owner)
    a.refresh_from_db()
    assert a.questions.get().words == "" and alerts.open_question(a) is None


# -- when it is over ------------------------------------------------------------------------------

def _is_open(a):
    return alerts.open_question(Alert.objects.get(pk=a.pk)) is not None


def test_it_ends_when_the_alert_closes_and_does_not_come_back_with_it(w):
    a = _tick(w)
    _ask(_chat(w), a)
    alerts.resolve(a, reason=Alert.REASON_SOURCE)
    assert not a.questions.exists()
    a = _tick(w)
    assert a.status == Alert.OPEN and not _is_open(a)
    _ask(_chat(w), a)
    alerts.dismiss(a, w.owner)
    alerts.undismiss(a, w.owner)
    assert not _is_open(a)


@pytest.mark.parametrize("handed", [False, True])
def test_it_ends_when_the_person_answers_in_the_chat(w, handed):
    a = _tick(w)
    chat = _chat(w, discovered=handed)
    assert (_hand if handed else _ask)(chat, a).status_code == 200
    _say(w, chat.session, initiator_user=w.login)          # the agent's own work is no answer
    _say(w, chat.session, initiator_via="pr_watch", initiator_kind="system", initiator_user=None)
    _say(w, chat.session, initiator_via="transfer")        # nor is canopy moving the chat in their name
    assert _is_open(a)
    _say(w, chat.session)
    assert not _is_open(a)
    assert _ask(_chat(w), a).status_code == 200


def test_a_line_typed_on_the_chats_machine_is_an_answer(w):
    a = _tick(w)
    chat = _chat(w)
    _ask(chat, a)
    Message.objects.create(session=chat.session, role=Message.USER, plaintext=chat.turn.prompt, typed=True,
                           turn_index=1)
    assert _is_open(a)  # the asking turn's own prompt, written late
    Message.objects.create(session=chat.session, role=Message.USER, plaintext="yes", typed=True, turn_index=2)
    assert not _is_open(a)


def test_it_ends_with_the_chat_that_asked(w):
    a = _tick(w)
    chat = _chat(w)
    _ask(chat, a)
    Session.objects.filter(pk=chat.session.pk).update(status=Session.ARCHIVED)
    assert not _is_open(a)


def test_it_ends_when_the_chat_needs_nothing_any_more(w):
    a = _tick(w)
    chat = _chat(w)
    _ask(chat, a)
    r = chat.client.post(HANDBACK, {"kind": "finished", "turn_id": str(chat.turn.pk)}, content_type="application/json")
    assert r.status_code == 200 and not _is_open(a)


def test_a_person_handed_the_alert_still_has_the_question_once_the_chat_is_closed(w):
    """The turn that hands alerts over closes by itself minutes later; the person still has the question, so readers
    are told. But a closed chat blocks nobody."""
    a = _tick(w)
    chat = _chat(w, discovered=True)
    _hand(chat, a)
    Session.objects.filter(pk=chat.session.pk).update(status=Session.ARCHIVED)
    assert _is_open(a)
    later = _chat(w)
    assert _read(later.client, a)["words"] == WORDS
    assert _ask(later, a, "Something else entirely?").status_code == 200
    assert _read(logged_in(w.owner), a)["words"] == "Something else entirely?"


def test_a_handed_question_goes_when_the_alert_goes_to_someone_else(w):
    a = _tick(w)
    chat = _chat(w, discovered=True)
    _hand(chat, a, to="bob@dimagi.com")
    Session.objects.filter(pk=chat.session.pk).update(status=Session.ARCHIVED)
    WorkspaceMembership.objects.filter(user=w.bob).delete()
    a = _tick(w)
    assert a.handler_agent == w.agent and not _is_open(a)


def test_it_stays_when_the_alerts_fact_changes(w):
    a = _tick(w, fingerprint="1")
    _ask(_chat(w), a)
    a = _tick(w, fingerprint="2")
    assert a.events.filter(kind=AlertEvent.CHANGED).exists() and _is_open(a)


# -- the callers that were right stay right -------------------------------------------------------

def test_a_plain_handback_and_a_login_with_no_turn_work_as_before(w):
    a = _tick(w)
    chat = _chat(w)
    r = chat.client.post(HANDBACK, {"kind": "asks", "turn_id": str(chat.turn.pk)}, content_type="application/json")
    assert r.status_code == 200 and not _is_open(a)
    for body in ({"kind": "finished", "alert": a.pk, "question": WORDS}, {"kind": "asks", "alert": a.pk}):
        r = chat.client.post(HANDBACK, {**body, "turn_id": str(chat.turn.pk)}, content_type="application/json")
        assert r.status_code == 422
    # Nobody has asked: a hand-off from a login that is no turn's works.
    r = logged_in(w.login).post(f"/api/me/alerts/{a.pk}/hand-off", {"what_to_do": WORDS},
                                content_type="application/json")
    assert r.status_code == 200, r.content
    assert _is_open(a)


def test_an_investigations_hand_off_is_the_alerts_question(w, monkeypatch):
    monkeypatch.setattr(alerts, "SOURCES", ["apps.harness.alerts.turn_failure"])
    inv = FailureInvestigation.objects.create(workspace=w.ws, fingerprint="f", first_seen=timezone.now(),
                                              last_seen=timezone.now())
    debug = _chat(w, discovered=True)
    r = debug.client.post(f"/api/harness/failure-investigations/{inv.pk}/hand-off", {"ask": "Sign in again."},
                          content_type="application/json")
    assert r.status_code == 200, r.content
    a = Alert.objects.get()
    q = alerts.open_question(a)
    assert (q.words, q.session, q.handed) == ("Sign in again.", debug.session, True)
    auto_debug.hand_off(inv, ask="Press Restart.", to=w.owner)  # a person's own hand-off asks nobody anything new
    assert a.questions.get().words == "Sign in again."


# -- an investigation's alert ---------------------------------------------------------------------

@pytest.fixture()
def inv(w, monkeypatch):
    monkeypatch.setattr(alerts, "SOURCES", ["apps.harness.alerts.turn_failure"])
    found = FailureInvestigation.objects.create(workspace=w.ws, fingerprint="f", first_seen=timezone.now(),
                                                last_seen=timezone.now())
    auto_debug.sync_alert(found)
    return found


INV = "/api/harness/failure-investigations/"


def _hand_inv(chat, inv, ask="Sign in again."):
    r = chat.client.post(f"{INV}{inv.pk}/hand-off", {"ask": ask}, content_type="application/json")
    assert r.status_code == 200, r.content


def test_an_investigation_shows_the_question_by_the_alerts_own_rule(w, inv):
    a = Alert.objects.get()
    first, second = _chat(w), _chat(w, discovered=True)
    assert second.client.get(f"{INV}{inv.pk}").json()["question"] is None
    assert _ask(first, a).status_code == 200
    q = second.client.get(f"{INV}{inv.pk}").json()["question"]
    assert q == _read(second.client, a) and q["agent"] == "helper" and q["asked_at"]
    assert (q["words"], q["url"]) == ("", "")  # not this login's conversation
    assert logged_in(w.owner).get(f"{INV}{inv.pk}").json()["question"]["words"] == WORDS


def test_an_investigations_question_is_not_shown_to_who_may_not_read_its_alert(w, inv):
    """A machine's owner has the alert in the machine's workspace, where who handles the investigation may not be."""
    _ask(_chat(w), Alert.objects.get())
    side = Workspace.objects.create(slug="side", display_name="Side", created_by=w.bob)
    Alert.objects.update(workspace=side)
    r = logged_in(w.owner).get(f"{INV}{inv.pk}")
    assert r.status_code == 200 and r.json()["question"] is None


def test_an_investigations_page_tells_only_who_reads_the_alert_that_a_person_was_asked(w, inv):
    """The page opens for whoever reads one of its sessions, who may not read the alert."""
    a = Alert.objects.get()
    failed = _chat(w, person=w.bob)
    inv.turn_ids = [str(failed.turn.pk)]
    inv.save()
    assert _ask(_chat(w), a).status_code == 200

    def kinds(user):
        r = logged_in(user).get(f"{INV}{inv.pk}/view")
        assert r.status_code == 200, r.content
        return [e["kind"] for e in r.json()["alert"]["events"]]

    assert logged_in(w.bob).get(f"/api/me/alerts/{a.pk}").status_code == 404
    assert "asked" in kinds(w.owner) and "asked" not in kinds(w.bob) and "raised" in kinds(w.bob)


def test_an_investigations_hand_off_goes_beside_another_chats_question(w, inv):
    """Never refused: its one turn would end with nobody having it. Both questions then stand on their own."""
    a = Alert.objects.get()
    first, debug = _chat(w), _chat(w, discovered=True)
    assert _ask(first, a).status_code == 200
    _hand_inv(debug, inv)
    assert _read(logged_in(w.owner), a)["words"] == "Sign in again."
    assert _ask(first, a, "May the old copy go?").status_code == 200  # still its own question to reword
    r = first.client.post(HANDBACK, {"kind": "finished", "turn_id": str(first.turn.pk)}, content_type="application/json")
    assert r.status_code == 200
    assert _read(logged_in(w.owner), a)["words"] == "Sign in again."


# -- a turn in a session that takes no handback ---------------------------------------------------

def _scheduled(w):
    chat = _chat(w, discovered=True)
    Turn.objects.filter(pk=chat.turn.pk).update(origin=Turn.ORIGIN_CANOPY_SCHEDULER, initiator_kind="system",
                                                initiator_via="schedule")
    return chat


def test_a_session_that_takes_no_handback_still_records_its_question(w):
    a = _tick(w)
    chat, second = _scheduled(w), _scheduled(w)
    r = _ask(chat, a)
    assert r.status_code == 200 and r.json()["recorded"] is False and "question is on the alert" in r.json()["detail"]
    chat.session.refresh_from_db()
    assert chat.session.handback == ""
    assert _read(logged_in(w.owner), a)["agent"] == "helper"
    assert _ask(second, a).status_code == 409 and _ask(_chat(w), a).status_code == 409
    assert _ask(second, a, kind="finished").status_code == 422
    r = chat.client.post(HANDBACK, {"kind": "finished", "turn_id": str(chat.turn.pk)}, content_type="application/json")
    assert r.status_code == 200 and r.json()["recorded"] is False and not _is_open(a)


# -- a hand-off's question outlives what its chat asks after it -----------------------------------

@pytest.mark.parametrize("end", ["finished", "closed"])
@pytest.mark.parametrize("same_chat", [True, False])
def test_a_handed_question_outlives_a_later_one(w, end, same_chat):
    a = _tick(w)
    chat = _chat(w)
    assert _hand(chat, a).status_code == 200
    if not same_chat:
        Session.objects.filter(pk=chat.session.pk).update(status=Session.ARCHIVED)
        chat = _chat(w)
    assert _ask(chat, a, "Only for this chat?").status_code == 200
    assert _read(logged_in(w.owner), a)["words"] == "Only for this chat?"
    assert _read(logged_in(w.bob), a)["words"] == ""  # a chat's words are no hand-off's
    if end == "finished":
        r = chat.client.post(HANDBACK, {"kind": "finished", "turn_id": str(chat.turn.pk)},
                             content_type="application/json")
        assert r.status_code == 200
    else:
        Session.objects.filter(pk=chat.session.pk).update(status=Session.ARCHIVED)
    assert _read(logged_in(w.bob), a)["words"] == WORDS


# -- a conversation canopy does not know ----------------------------------------------------------

def test_a_hand_off_from_an_unknown_conversation_is_refused_while_another_has_asked(w):
    a = _tick(w)
    first, mail = _chat(w), _chat(w, discovered=True)
    Turn.objects.filter(pk=mail.turn.pk).update(canopy_session=None)
    assert _ask(first, a).status_code == 200
    assert _hand(mail, a).status_code == 409
    r = logged_in(w.login).post(f"/api/me/alerts/{a.pk}/hand-off", {"what_to_do": WORDS},
                                content_type="application/json")
    assert r.status_code == 409 and Alert.objects.get(pk=a.pk).handler_agent == w.agent
    Session.objects.filter(pk=first.session.pk).update(status=Session.ARCHIVED)
    assert _hand(mail, a).status_code == 200


# -- an old one -----------------------------------------------------------------------------------

def test_a_question_left_unanswered_refuses_nobody_after_three_days(w, monkeypatch):
    a = _tick(w)
    first, second = _chat(w), _chat(w)
    _ask(first, a)
    now = timezone.now()
    monkeypatch.setattr(alerts.timezone, "now", lambda: now + dt.timedelta(days=2, hours=23))
    assert _hand(second, a).status_code == 409
    monkeypatch.setattr(alerts.timezone, "now", lambda: now + dt.timedelta(days=3, minutes=1))
    assert _read(logged_in(w.owner), a)["words"] == WORDS
    assert "a person was asked about it" in alert_work.prompt([a]) and "do not ask again" not in alert_work.prompt([a])
    assert _hand(second, a).status_code == 200


def test_asking_again_does_not_start_the_three_days_over(w, monkeypatch):
    a = _tick(w)
    first, second = _chat(w), _chat(w)
    _ask(first, a)
    now = timezone.now()
    monkeypatch.setattr(alerts.timezone, "now", lambda: now + dt.timedelta(days=2))
    assert _ask(first, a, words="Is the old copy still needed?").status_code == 200
    monkeypatch.setattr(alerts.timezone, "now", lambda: now + dt.timedelta(days=3, minutes=1))
    assert _read(logged_in(w.owner), a)["words"] == "Is the old copy still needed?"
    assert _hand(second, a).status_code == 200


def test_an_agent_of_another_workspace_is_named_only_to_those_who_may_see_it(w):
    a = _tick(w)
    side = Workspace.objects.create(slug="side", display_name="Side", created_by=w.owner)
    WorkspaceMembership.objects.create(user=w.owner, workspace=side, role="owner")
    chat = _chat(w, agent=w.other)
    assert _ask(chat, a).status_code == 200
    Agent.objects.filter(pk=w.other.pk).update(workspace=side)
    Session.objects.filter(pk=chat.session.pk).update(workspace=side)
    bob = logged_in(w.bob)
    assert bob.get(f"/api/agents/{w.other.slug}/").status_code == 404
    assert _read(bob, a)["agent"] == "" and _read(bob, a)["asked_at"]
    assert w.other.slug not in bob.get(f"/api/me/alerts/{a.pk}/history").content.decode()
    assert "second" not in alert_work.prompt([Alert.objects.get(pk=a.pk)])
    assert "second" not in _hand(_chat(w), a).content.decode()
    assert _read(logged_in(w.owner), a)["agent"] == "second"
