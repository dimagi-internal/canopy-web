"""A person with an agent in each of two organisations, and one asking for work from the other."""
from __future__ import annotations

import json

from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.harness.models import Runner, RunnerAssignment, Turn
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_workspace
from tests.fixtures.turns import asked_turn, box_login
from tests.token_helpers import bearer_headers

URL = "/api/me/work-requests/"
ASK = {"agent": "ada", "title": "Let a product send its own mail", "covers": "build, merge and deploy product mail",
       "brief": "Build one call that sends one message.\n\nDone when it is live and reported back."}


def _agent(slug, ws, owner):
    login = User.objects.create_user(f"{slug}-agent", f"{slug}@agents.example", "pw")
    wsvc.ensure_member(ws, login, M.EDITOR)
    return Agent.objects.create(slug=slug, name=slug.title(), workspace=ws, owner=owner, user=login)


def work_world() -> dict:
    """jj runs bailey at home and ada at work, and is talking to bailey. The kid is home's, the colleague is work's."""
    jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    kid = User.objects.create_user("kid", "kid@home.example", "pw")
    colleague = User.objects.create_user("col", "col@dimagi.com", "pw")
    home, work = a_workspace("home"), a_workspace("work")
    for ws, user, role in ((home, jj, M.OWNER), (home, kid, M.EDITOR), (work, jj, M.OWNER), (work, colleague, M.EDITOR)):
        wsvc.ensure_member(ws, user, role)
    bailey, ada = _agent("bailey", home, jj), _agent("ada", work, jj)
    box = Runner.objects.create(name="home-box", kind=Runner.CLOUD, owner=jj, workspace=home,
                                last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    RunnerAssignment.objects.create(agent=bailey, runner=box, rank=0)
    chat = Session.objects.create(workspace=home, agent=bailey, status=Session.ACTIVE)
    SessionParticipant.objects.create(session=chat, user=jj, role=SessionParticipant.OWNER)
    return {"jj": jj, "kid": kid, "colleague": colleague, "home": home, "work": work, "bailey": bailey, "ada": ada,
            "box": box, "chat": chat}


def bailey_login(w, by="jj", **fields):
    """bailey's login for a turn `by` started in the conversation, and that turn."""
    turn = asked_turn(w[by], chat_session=w["chat"], status=Turn.RUNNING, claimed_by=w["box"], prompt="ask ada",
                      **fields)
    return box_login(w, turn), turn


def ask_for_work(bearer, **over):
    return Client().post(URL, json.dumps({**ASK, **over}), content_type="application/json", **bearer_headers(bearer))
