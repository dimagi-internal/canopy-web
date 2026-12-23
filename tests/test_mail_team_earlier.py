"""An agent that joins a team mid-conversation is given the start of it, from its teammates'
copies (apps/mail/earlier.py): the team's mail only, and only what the person writing was on."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User

from apps.agents.models import Agent
from apps.mail import caller_thread, domains, ses
from apps.mail.models import MailAttachment, MailMessage, MailRoute, MailThread
from apps.workspaces import services as wsvc
from tests.fixtures.mail_team import BOARD, BOSS, world  # noqa: F401 — the fixture
from tests.fixtures.mail_team import mail as _mail
from tests.fixtures.mail_team import receive as _receive
from tests.fixtures.personal_project_world import _client

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _links(monkeypatch):
    monkeypatch.setattr(ses, "presign", lambda key, filename: f"https://files.test/{filename}")


def _join(w, name="atul"):
    login = User.objects.create_user(name, f"{name}@adv.test", "pw")
    wsvc.ensure_member(w.team, login)
    Agent.objects.create(slug=name, name=name.title(), workspace=w.team, owner=w.boss, user=login)
    domains.save_route(w.domain, local_part=name, kind="agent", agent_slug=name, workspace=w.team)
    return login


def _started(w):
    """The question, with its deck, and Paul's answer to the board. Then atul joins."""
    ask = _mail(BOSS, [BOARD])
    ask.text = "Here is the deck."
    _receive(ask)
    for m in MailMessage.objects.filter(message_id=ask.message_id):
        MailAttachment.objects.create(message=m, filename="deck.pdf", content_type="application/pdf", size=3)
    answer = _mail("paul@adv.test", [BOSS], cc=[BOARD], first=ask.message_id)
    answer.text = "Paul's view."
    _receive(answer)
    return ask, _join(w)


def _read(w, login, agent="atul"):
    t = MailThread.objects.filter(agent_slug=agent).latest("pk")
    r = _client(login).get(f"/api/mail/threads/{w.team.slug}/{t.uuid}")
    assert r.status_code == 200, r.content
    return r.json()


def test_a_newcomer_gets_the_start_of_the_conversation_with_its_attachments(world):  # noqa: F811
    ask, atul = _started(world)
    _receive(_mail(BOSS, [BOARD], first=ask.message_id))
    t = _read(world, atul)
    assert t["message_count"] == len(t["messages"]) == 1
    assert [m["text"] for m in t["earlier"]] == ["Here is the deck.", "Paul's view."]  # each email once
    assert [a["url"] for a in t["earlier"][0]["attachments"]] == ["https://files.test/deck.pdf"]


def test_a_teammates_mail_can_be_the_first_a_newcomer_sees(world):  # noqa: F811
    ask, atul = _started(world)
    _receive(_mail("ben@adv.test", [BOSS], cc=[BOARD], first=ask.message_id))
    assert [m["text"] for m in _read(world, atul)["earlier"]] == ["Here is the deck.", "Paul's view."]


def test_one_who_was_there_from_the_start_gets_nothing_extra(world):  # noqa: F811
    ask, _ = _started(world)
    _receive(_mail(BOSS, [BOARD], first=ask.message_id))
    assert _read(world, User.objects.get(username="ben"), "ben")["earlier"] == []


def test_a_side_conversation_with_one_teammate_stays_theirs(world):  # noqa: F811
    ask, atul = _started(world)
    side = _mail(BOSS, ["ben@adv.test"], first=ask.message_id)
    side.text = "Between us."
    _receive(side)
    _receive(_mail(BOSS, [BOARD], first=ask.message_id))
    assert "Between us." not in [m["text"] for m in _read(world, atul)["earlier"]]


def test_someone_who_was_not_on_it_does_not_bring_it_up(world):  # noqa: F811
    ask, atul = _started(world)
    _receive(_mail("orgonly@dimagi.com", [BOARD], first=ask.message_id))
    assert _read(world, atul)["earlier"] == []


def test_no_team_address_no_earlier_mail(world):  # noqa: F811
    ask, atul = _started(world)
    _receive(_mail(BOSS, [BOARD], first=ask.message_id))
    MailRoute.objects.filter(kind=MailRoute.TEAM).delete()
    assert _read(world, atul)["earlier"] == []


def test_a_confined_caller_token_reads_only_its_own_thread(world, monkeypatch):  # noqa: F811
    ask, atul = _started(world)
    _receive(_mail(BOSS, [BOARD], first=ask.message_id))
    monkeypatch.setattr(caller_thread, "confined", lambda request: True)
    monkeypatch.setattr(caller_thread, "confine", lambda request, thread: None)
    assert _read(world, atul)["earlier"] == []
