"""A team with an address and three agents' mailboxes on it, and mail arriving there
(test_mail_team_address.py, test_mail_team_earlier.py)."""
from __future__ import annotations

import itertools
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User

from apps.agents.models import Agent
from apps.mail import domains, inbound, ses
from apps.mail.models import MailDomain, MailDomainShare
from apps.workspaces import services as wsvc
from apps.workspaces import teams
from apps.workspaces.models import Workspace, WorkspaceMembership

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


def mail(sender, to, cc=(), first=None):
    i = next(_n)
    return SimpleNamespace(
        message_id=f"<m{i}@x>", in_reply_to=first or "", references=[first] if first else [],
        from_addr=sender, from_name="", to=list(to), cc=list(cc), reply_to=[], subject="The plan", text="hi",
        html="", attachments=[], automated=False, headers_whole=True, headers=[])


def receive(parsed):
    """What SES hands canopy: one notification, its recipients every address on it here."""
    return {o["recipient"]: o["outcome"]
            for o in inbound.deliver(parsed, b"raw", "incoming/k", [*parsed.to, *parsed.cc], verdicts={})}
