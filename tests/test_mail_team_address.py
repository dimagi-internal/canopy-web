"""A team's address: one address that reaches every agent in the team (apps/mail/team_mail.py).

docs/architecture/mail.md § Team address, docs/architecture/teams.md.
"""
from __future__ import annotations

import itertools
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User

from apps.agents.models import Agent
from apps.harness.models import Turn
from apps.mail import agent_mail, domains, inbound, ses
from apps.mail.models import MailDomain, MailDomainShare, MailInboundLog, MailMessage, MailRoute, MailThread
from apps.workspaces import services as wsvc
from apps.workspaces import teams
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.personal_project_world import _client

pytestmark = pytest.mark.django_db
J = "application/json"
BOSS = "boss@dimagi.com"
BOARD = "board@adv.test"
_n = itertools.count(1)


@pytest.fixture()
def world(settings, monkeypatch):
    settings.MAIL_ENABLED = True
    settings.MAIL_AGENT_REPLIES_PER_PERSON = 3
    settings.MAIL_TEAM_REPLIES_PER_PERSON = 2
    monkeypatch.setattr(ses, "keep", lambda k: "kept/" + k.split("/", 1)[-1])
    monkeypatch.setattr(ses, "put_object", lambda *a, **k: None)
    monkeypatch.setattr(ses, "send_raw", lambda **k: f"ses-{next(_n)}")
    boss = User.objects.create_user("boss", BOSS, "pw")
    outsider = User.objects.create_user("orgonly", "orgonly@dimagi.com", "pw")
    org = Workspace.objects.create(slug="org", display_name="Org", created_by=boss)
    WorkspaceMembership.objects.create(user=boss, workspace=org, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(user=outsider, workspace=org, role=WorkspaceMembership.OWNER)
    team = teams.create(org, "Board", by=boss).workspace
    domain = MailDomain.objects.create(workspace=org, name="adv.test", status="verified")
    MailDomainShare.objects.create(domain=domain, workspace=org)
    routes = {}
    for name in ("paul", "ben", "eric"):
        login = User.objects.create_user(name, f"{name}@adv.test", "pw")
        wsvc.ensure_member(team, login)
        agent = Agent.objects.create(slug=name, name=name.title(), workspace=team, owner=boss, user=login)
        routes[name] = domains.save_route(domain, local_part=name, kind="agent", agent_slug=name, workspace=team)
    board = domains.save_route(domain, local_part="board", kind="team", workspace=team)
    return SimpleNamespace(boss=boss, outsider=outsider, org=org, team=team, domain=domain, routes=routes,
                           board=board, agent=agent)


def _mail(sender, to, cc=(), first=None):
    i = next(_n)
    return SimpleNamespace(
        message_id=f"<m{i}@x>", in_reply_to=first or "", references=[first] if first else [],
        from_addr=sender, from_name="", to=list(to), cc=list(cc), reply_to=[], subject="The plan", text="hi",
        html="", attachments=[], automated=False, headers=[])


def _receive(parsed):
    """What SES hands canopy: one notification, its recipients every address on it here."""
    return {o["recipient"]: o["outcome"]
            for o in inbound.deliver(parsed, b"raw", "incoming/k", [*parsed.to, *parsed.cc], verdicts={})}


def _turns(slug: str) -> list[Turn]:
    return [t for t in Turn.objects.filter(origin=Turn.ORIGIN_EMAIL) if t.acting_agent.slug == slug]


def _woken() -> dict[str, int]:
    out: dict[str, int] = {}
    for t in Turn.objects.filter(origin=Turn.ORIGIN_EMAIL):
        out[t.acting_agent.slug] = out.get(t.acting_agent.slug, 0) + 1
    return out


def test_mail_to_the_team_address_reaches_every_agent_as_its_own(world):
    got = _receive(_mail(BOSS, [BOARD]))
    assert got == {BOARD: "team:agent=3"}
    assert _woken() == {"ben": 1, "eric": 1, "paul": 1}
    # Each agent holds the message in its own mailbox, on its own thread, and its turn says how it came.
    assert sorted(MailMessage.objects.values_list("mailbox", flat=True)) == [
        "ben@adv.test", "eric@adv.test", "paul@adv.test"]
    assert {t.agent_slug for t in MailThread.objects.all()} == {"ben", "eric", "paul"}
    (ben,) = _turns("ben")
    ref = ben.origin_ref
    assert ref["mailbox"] == "ben@adv.test" and ref["via"] == BOARD and ref["to"] == [BOARD]


def test_an_agent_named_directly_and_through_the_team_is_woken_once(world):
    got = _receive(_mail(BOSS, ["ben@adv.test", BOARD]))
    assert got["ben@adv.test"] == "agent" and got[BOARD] == "team:agent=2,duplicate=1"
    assert _woken() == {"ben": 1, "eric": 1, "paul": 1}
    assert MailMessage.objects.filter(mailbox="ben@adv.test").count() == 1
    # The other way round too: the team address first.
    got = _receive(_mail(BOSS, [BOARD], cc=["eric@adv.test"]))
    assert got[BOARD] == "team:agent=3" and got["eric@adv.test"] == "duplicate"
    assert _woken() == {"ben": 2, "eric": 2, "paul": 2}


def test_an_agents_own_mail_to_the_team_wakes_the_others_not_itself(world):
    ask = _mail(BOSS, [BOARD])
    _receive(ask)
    reply = _mail("paul@adv.test", [BOSS], cc=[BOARD], first=ask.message_id)
    got = _receive(reply)
    assert got[BOARD] == "team:agent=2"
    assert _woken() == {"ben": 2, "eric": 2, "paul": 1}
    assert not MailMessage.objects.filter(mailbox="paul@adv.test", message_id=reply.message_id).exists()
    # Ben's copy lands on Ben's thread about the plan.
    assert MailThread.objects.filter(agent_slug="ben").count() == 1


def test_the_agent_chain_limit_still_stops_the_debate(world):
    ask = _mail(BOSS, [BOARD])
    _receive(ask)
    thread = MailThread.objects.get(agent_slug="ben")
    for _ in range(2):
        agent_mail.send(world.routes["ben"], to=[BOSS], cc=[BOARD], text="mine", thread=thread)
    got = _receive(_mail("paul@adv.test", [BOSS], cc=[BOARD], first=ask.message_id))
    assert got[BOARD] == "team:agent=1,agent-chain=1"
    assert _woken() == {"ben": 1, "eric": 2, "paul": 1}


def test_the_team_limit_holds_for_a_copy_that_came_to_the_agents_own_address(world):
    ask = _mail(BOSS, [BOARD])
    _receive(ask)
    thread = MailThread.objects.get(agent_slug="ben")
    for _ in range(2):
        agent_mail.send(world.routes["ben"], to=[BOSS], cc=[BOARD], text="mine", thread=thread)
    got = _receive(_mail("paul@adv.test", ["ben@adv.test"], cc=[BOARD], first=ask.message_id))
    assert got["ben@adv.test"] == "stored:agent-chain"
    # With no team address on the mail the agents' own, higher limit applies.
    got = _receive(_mail("paul@adv.test", ["ben@adv.test"], first=ask.message_id))
    assert got["ben@adv.test"] == "agent"


def test_a_sender_the_agents_do_not_accept_is_handled_as_at_their_own_address(world):
    stranger = "someone@else.example"
    _receive(_mail(stranger, ["ben@adv.test"]))
    (direct,) = _turns("ben")
    Turn.objects.all().delete()
    MailMessage.objects.all().delete()
    _receive(_mail(stranger, [BOARD]))
    (via,) = _turns("ben")
    assert (via.status, via.result_note, via.initiator_user_id, via.initiator_contact_id is None) == (
        direct.status, direct.result_note, direct.initiator_user_id, direct.initiator_contact_id is None)
    assert _woken() == {"ben": 1, "eric": 1, "paul": 1}


def test_automated_mail_to_the_team_wakes_nobody(world):
    m = _mail(BOSS, [BOARD])
    m.automated = True
    assert _receive(m) == {BOARD: "team:automated=3"}
    assert _woken() == {}


def test_a_team_with_no_agent_address_drops_the_mail(world):
    MailRoute.objects.filter(kind="agent").update(enabled=False)
    assert _receive(_mail(BOSS, [BOARD])) == {BOARD: "dropped:no-team-agent"}


def test_spam_to_the_team_address_goes_to_each_agents_spam_folder(world, monkeypatch):
    monkeypatch.setattr(ses, "get_object", lambda key: b"From: x@spam.example\r\nTo: board@adv.test\r\n"
                                                       b"Subject: win\r\nMessage-ID: <s@x>\r\n\r\nbuy")
    out = inbound.handle({"notificationType": "Received", "receipt": {
        "recipients": [BOARD], "spamVerdict": {"status": "FAIL"}, "action": {"objectKey": "incoming/s"}}})
    assert out == [{"recipient": BOARD, "outcome": "stored:spam"}]
    assert MailThread.objects.filter(spam=True).count() == 3 and _woken() == {}


def test_a_reply_all_keeps_the_team_address_and_never_the_agents_own(world):
    ask = _mail(BOSS, [BOARD])
    _receive(ask)
    thread = MailThread.objects.get(agent_slug="ben")
    c = _client(world.boss)
    url = f"/api/mail/threads/{world.team.slug}/{thread.uuid}/reply"
    # What `canopy email send --reply-all` sends: no To (canopy picks it), the thread's others on Cc.
    r = c.post(url, {"text": "my view", "cc": [BOARD]}, content_type=J)
    assert r.status_code == 200, r.content
    out = MailMessage.objects.get(direction="out")
    assert out.to == [BOSS] and out.cc == [BOARD]
    # A reply that left the Cc to canopy keeps the team address on it all the same.
    r = c.post(url, {"text": "and one more"}, content_type=J)
    assert r.status_code == 200, r.content
    last = MailMessage.objects.filter(direction="out").order_by("-pk").first()
    assert last.to == [BOSS] and last.cc == [BOARD]
    # Naming the recipients yourself is a choice canopy leaves alone.
    r = c.post(url, {"text": "just you", "to": [BOSS]}, content_type=J)
    assert MailMessage.objects.filter(direction="out").order_by("-pk").first().cc == []


def test_a_team_has_one_address_and_only_a_team_has_one(world):
    with pytest.raises(domains.DomainError) as e:
        domains.save_route(world.domain, local_part="council", kind="team", workspace=world.team)
    assert e.value.status == 409 and BOARD in str(e.value)
    with pytest.raises(domains.DomainError) as e:
        domains.save_route(world.domain, local_part="all", kind="team", workspace=world.org)
    assert e.value.status == 422
    with pytest.raises(domains.DomainError):
        domains.save_route(world.domain, local_part="*", kind="team", workspace=world.team)
    # Saving it again (turning it off and on) is the same address.
    assert domains.save_route(world.domain, local_part="board", kind="team", workspace=world.team,
                              enabled=False).pk == world.board.pk


def test_the_teams_owner_sets_it_through_the_route_api_and_sees_it(world):
    world.board.delete()
    c = _client(world.boss)
    r = c.put(f"/api/mail/domains/{world.team.slug}/{world.domain.pk}/routes",
              {"local_part": "Board", "kind": "team"}, content_type=J)
    assert r.status_code == 200, r.content
    assert r.json()["kind"] == "team" and r.json()["address"] == BOARD
    listed = c.get(f"/api/mail/domains/{world.team.slug}").json()
    assert listed["team"] is True and listed["team_address"] == BOARD
    assert any(x["address"] == BOARD for x in listed["items"][0]["routes"])


def test_nothing_of_the_team_address_shows_above_the_team(world):
    _receive(_mail(BOSS, [BOARD]))
    assert MailInboundLog.objects.filter(recipient=BOARD, workspace=world.team).exists()
    c = _client(world.outsider)
    listed = c.get("/api/mail/domains/org").json()
    assert listed["team"] is False and listed["team_address"] == ""
    assert "board" not in str(listed)
    log = c.get(f"/api/mail/domains/org/{world.domain.pk}/inbound").json()
    assert log["items"] == []
    # The parent cannot take the address either, and is told only that it is taken.
    r = c.put(f"/api/mail/domains/org/{world.domain.pk}/routes", {"local_part": "board", "kind": "drop"},
              content_type=J)
    assert r.status_code == 409 and world.team.slug not in r.content.decode()
