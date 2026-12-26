"""A refused request on a PERSON's own login is a question for that person
(`apps/agents/credentials/refused_login.py`): their passkey for "That was me", one press to cancel
the login, the agent's owner told quietly and asked only when they do not answer.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.test import Client, RequestFactory
from django.utils import timezone

from apps.agents import alerts_vault_read as src
from apps.agents.credentials import refused_login, vault_alerts
from apps.agents.models import Agent, AgentAdmin, AgentCredentialAlert
from apps.attention import alerts, plain
from apps.attention.models import Alert, AlertEvent
from apps.harness import turn_asker
from apps.harness.models import Runner
from apps.passkeys.testing import grant_step_up
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user

pytestmark = pytest.mark.django_db
MAC = "canopy-cli/0.2 (python/3.13; darwin)"


@pytest.fixture
def world(monkeypatch):
    jj, sam, ann = _user("jj"), _user("sam"), _user("ann")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    for u in (sam, ann):
        WorkspaceMembership.objects.create(workspace=ws, user=u, role=WorkspaceMembership.EDITOR)
    agent = Agent.objects.create(slug="ace", name="ACE", workspace=ws, owner=jj)
    # Everyone who can ask for an agent's logins administers it, so this is the usual case.
    AgentAdmin.objects.create(agent=agent, user=sam)
    raw, token = PersonalToken.create_for_user(user=sam, label="sam laptop")
    pushed = []
    monkeypatch.setattr(alerts, "SOURCES", ["apps.agents.alerts_vault_read"])
    monkeypatch.setattr(alerts, "send_to_user", lambda user, *a, **k: pushed.append(user.email) or False)
    monkeypatch.setattr(alerts, "WORKER", "tests.test_alerts_refused_login.no_work")
    return {"jj": jj, "sam": sam, "ann": ann, "ws": ws, "agent": agent, "raw": raw, "token": token, "pushed": pushed}


def no_work(now):
    return None


def _refuse(world, user=None, token=None, *, agent=None, facts=None, client=MAC, runner=None):
    request = RequestFactory().get("/", HTTP_USER_AGENT=client)
    request.user = user or world["sam"]
    request.auth_credential = {"type": "pat", "id": (token or world["token"]).pk}
    if facts:
        setattr(request, vault_alerts.FACTS_ATTR, facts)
    return vault_alerts.device_proof_refused(agent or world["agent"], request, reason="no device proof",
                                             runner=runner)


def _alert() -> Alert:
    return Alert.objects.get(kind=src.KIND)


def _browser(user, *, passkey=False):
    c = Client()
    c.force_login(user)
    if passkey:
        grant_step_up(c)
    return c


def _press(client, action, **headers):
    return client.post(f"/api/me/alerts/{_alert().pk}/act", data={"action": action},
                       content_type="application/json", **headers)


def _bearer(world):
    return {"HTTP_AUTHORIZATION": f"Bearer {world['raw']}"}


def _later(**ago):
    """Move everything recorded so far into the past."""
    delta = dt.timedelta(**ago)
    for row in AgentCredentialAlert.objects.all():
        AgentCredentialAlert.objects.filter(pk=row.pk).update(created_at=row.created_at - delta,
                                                              last_seen_at=row.last_seen_at - delta)
    for event in AlertEvent.objects.all():
        AlertEvent.objects.filter(pk=event.pk).update(at=event.at - delta)
    for a in Alert.objects.exclude(closed_at=None):
        Alert.objects.filter(pk=a.pk).update(closed_at=a.closed_at - delta)


def test_the_person_is_asked_and_the_owner_is_only_told(world, mailoutbox, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        _refuse(world)
        alerts.tick(timezone.now())  # the next tick says nothing more
    a = _alert()
    assert a.handler_user_id == world["sam"].pk
    sent = {m.to[0]: m for m in mailoutbox}
    assert len(mailoutbox) == 2 and set(sent) == {"sam@dimagi.com", "jj@dimagi.com"}
    asked, told = sent["sam@dimagi.com"].body, sent["jj@dimagi.com"].body
    assert "a Mac used your Canopy login to ask for ACE's saved logins" in asked and "nothing was given out" in asked
    assert "“That was me”" in asked and "“Not me, cancel this login”" in asked
    assert f"/alerts/{a.pk}" in asked and f"Help me with Canopy alert {a.pk}:" in asked
    assert "There is nothing for you to do" in told
    assert world["pushed"] == ["sam@dimagi.com"]  # the owner's notice never lights up a phone


def test_every_word_a_person_is_sent_is_plain(world):
    _refuse(world)
    row = AgentCredentialAlert.objects.get()
    said = [refused_login.title("ACE"), refused_login.body(row, "ACE"), refused_login.owner_title("ACE", "s@d.org"),
            refused_login.owner_body(row, "ACE", "s@d.org"), *refused_login.owner_notice(row, "ACE", "s@d.org"),
            *refused_login.cancelled_notice("ACE", "s@d.org", True)]
    assert [plain.jargon(t) for t in said if plain.jargon(t)] == []


def test_the_person_gets_two_answers_and_never_dismiss(world):
    _refuse(world)
    a = _alert()
    assert [(x.id, x.passkey) for x in src.actions(a, world["sam"])] == [("was_me", True), ("not_me", False)]
    assert [x.id for x in src.actions(a, world["jj"])] == ["hold_agent", "dismiss"]
    assert src.actions(a, world["ann"]) == []
    assert _press(Client(), "dismiss", **_bearer(world)).status_code == 409


def test_that_was_me_needs_their_passkey_in_a_browser(world):
    _refuse(world)
    r = _press(Client(), "was_me", **_bearer(world))  # whoever holds the login, or their AI
    assert r.status_code == 403 and r.json()["error"] == "person_required"
    assert f"/alerts/{_alert().pk}" in r.json()["detail"]
    r = _press(_browser(world["sam"]), "was_me")
    assert r.status_code == 403 and r.json()["error"] == "step_up_required"
    assert _alert().status == Alert.OPEN
    assert _press(_browser(world["sam"], passkey=True), "was_me").status_code == 200
    assert _alert().status == Alert.RESOLVED
    world["token"].refresh_from_db()
    assert world["token"].is_active


def test_that_was_me_covers_the_same_computer_for_a_day_and_no_other(world):
    _refuse(world)
    _press(_browser(world["sam"], passkey=True), "was_me")
    _refuse(world)
    alerts.tick(timezone.now())
    assert _alert().status == Alert.RESOLVED
    _refuse(world, client="canopy-cli/0.2 (python/3.12; windows)")  # inside the same hour
    assert _alert().status == Alert.OPEN and "a Windows computer" in _alert().body


def test_the_same_computer_is_asked_about_again_after_a_day(world):
    _refuse(world)
    _press(_browser(world["sam"], passkey=True), "was_me")
    _later(days=1, hours=1)
    _refuse(world)
    assert _alert().status == Alert.OPEN


def test_not_me_cancels_the_login_and_tells_the_owner(world, mailoutbox, django_capture_on_commit_callbacks):
    _refuse(world)
    with django_capture_on_commit_callbacks(execute=True):
        assert _press(Client(), "not_me", **_bearer(world)).status_code == 200  # their AI may press it
    world["token"].refresh_from_db()
    assert world["token"].revoked_at is not None and _alert().status == Alert.RESOLVED
    (msg,) = mailoutbox
    assert msg.to == ["jj@dimagi.com"] and "sam@dimagi.com says they did not" in msg.subject
    assert "cancelled that login" in msg.body
    alerts.tick(timezone.now())
    assert _alert().status == Alert.RESOLVED


def test_not_me_leaves_a_login_they_already_vouched_for(world):
    _refuse(world)
    _press(_browser(world["sam"], passkey=True), "was_me")
    _, other = PersonalToken.create_for_user(user=world["sam"], label="other")
    _refuse(world, token=other)
    assert _press(_browser(world["sam"]), "not_me").status_code == 200
    world["token"].refresh_from_db()
    other.refresh_from_db()
    assert world["token"].is_active and not other.is_active


def test_no_answer_in_a_day_asks_the_owner_once(world, mailoutbox, django_capture_on_commit_callbacks):
    _refuse(world)
    _later(hours=23)
    alerts.tick(timezone.now())
    assert _alert().handler_user_id == world["sam"].pk
    _later(hours=2)
    with django_capture_on_commit_callbacks(execute=True):
        alerts.tick(timezone.now())
        alerts.tick(timezone.now())
    a = _alert()
    assert a.handler_user_id == world["jj"].pk and a.title.startswith("sam@dimagi.com hasn't said")
    assert [m.to for m in mailoutbox] == [["jj@dimagi.com"]]
    # They can still answer it.
    assert [x.id for x in src.actions(a, world["sam"])] == ["was_me", "not_me"]


def test_an_owners_own_login_stays_with_them(world, mailoutbox, django_capture_on_commit_callbacks):
    _, token = PersonalToken.create_for_user(user=world["jj"], label="jj")
    with django_capture_on_commit_callbacks(execute=True):
        _refuse(world, user=world["jj"], token=token)
        _later(days=2)
        alerts.tick(timezone.now())
    a = _alert()
    assert a.handler_user_id == world["jj"].pk and a.title.startswith("Was this you?")
    assert [x.id for x in src.actions(a, world["jj"])] == ["was_me", "not_me"]
    assert len(mailoutbox) == 1


def test_two_people_in_one_hour_are_two_questions(world):
    _, token = PersonalToken.create_for_user(user=world["ann"], label="ann")
    _refuse(world)
    _refuse(world, user=world["ann"], token=token)
    assert {a.handler_user_id for a in Alert.objects.all()} == {world["sam"].pk, world["ann"].pk}


def test_an_agents_own_login_is_still_the_owners(world):
    bot = _user("bot")
    Agent.objects.filter(pk=world["agent"].pk).update(user=bot)
    WorkspaceMembership.objects.create(workspace=world["ws"], user=bot, role=WorkspaceMembership.EDITOR)
    _, token = PersonalToken.create_for_user(user=bot, label="bot")
    _refuse(world, user=bot, token=token)
    assert _alert().handler_user_id == world["jj"].pk and not src.asks(_alert())


def test_a_cloud_computer_on_its_owners_login_is_the_agents_owners(world):
    """"Not me" would cancel the login the computer runs on."""
    box = Runner.objects.create(name="shared-1", kind=Runner.CLOUD, owner=world["sam"], status=Runner.ONLINE,
                                workspace=world["ws"], capabilities={})
    _refuse(world, runner=box)
    a = _alert()
    assert a.handler_user_id == world["jj"].pk and not src.asks(a)
    assert "not_me" not in [x.id for x in src.actions(a, world["sam"])]


def test_an_alert_the_rule_no_longer_raises_closes_itself(world, monkeypatch):
    facts = {"late": True, "own_login": True, "serves": True}
    rule = refused_login.nothing_to_do
    assert rule(facts) and not rule({**facts, "serves": False}) and not rule(None)
    monkeypatch.setattr(refused_login, "nothing_to_do", lambda f: False)  # yesterday's rule
    _refuse(world, facts=facts)
    alerts.tick(timezone.now())
    assert _alert().status == Alert.OPEN
    monkeypatch.setattr(refused_login, "nothing_to_do", rule)  # today's
    alerts.tick(timezone.now())
    assert _alert().status == Alert.RESOLVED and _alert().resolved_reason == Alert.REASON_SOURCE


def test_their_agent_reads_the_alert_but_cannot_answer_it(world, monkeypatch):
    """A coach, in a turn Sam asked for, on its own login."""
    _refuse(world)
    coach = _user("coach")
    WorkspaceMembership.objects.create(workspace=world["ws"], user=coach, role=WorkspaceMembership.EDITOR)
    c, pk = _browser(coach), _alert().pk
    assert c.get(f"/api/me/alerts/{pk}").status_code == 404
    monkeypatch.setattr(turn_asker, "asked_by", lambda u: turn_asker.OnBehalf(user=world["sam"], turn=None, agent=None))
    got = c.get(f"/api/me/alerts/{pk}").json()
    assert got["page"] == f"/alerts/{pk}" and [a["id"] for a in got["actions"]] == ["was_me", "not_me"]
    assert "For an AI assistant" in got["details"]
    assert [a["id"] for a in c.get("/api/me/alerts/?for_asker=true").json()] == [pk]
    assert _press(c, "not_me").status_code == 404
    # Only what was handed to that person, never what they could merely see.
    monkeypatch.setattr(turn_asker, "asked_by", lambda u: turn_asker.OnBehalf(user=world["jj"], turn=None, agent=None))
    assert c.get(f"/api/me/alerts/{pk}").status_code == 404


def test_their_page_still_opens_once_it_is_answered(world):
    _refuse(world)
    c = _browser(world["sam"], passkey=True)
    pk = _alert().pk
    _press(c, "was_me")
    got = c.get(f"/api/me/alerts/{pk}").json()
    assert got["status"] == "resolved" and got["actions"] == []
