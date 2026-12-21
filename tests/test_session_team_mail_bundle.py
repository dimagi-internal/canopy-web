"""One email to a team's address is one bundle in the session lists: every agent's session of it
carries the same `bundle.key` (`canopy_sessions/team_mail.py`), and nothing else does."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.harness.models import Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.token_helpers import pat_headers

pytestmark = pytest.mark.django_db
VIA = "virtual-board@dimagi.ai"


@pytest.fixture()
def w():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="board", display_name="Virtual board", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    agents = {s: Agent.objects.create(slug=s, name=s, workspace=ws, owner=owner) for s in ("ben", "eric")}
    return owner, ws, agents


def _mail(ws, agent, message_id, *, via=VIA, session=None):
    """A work session as the runner records it: linked to its email turn by `canopy_session`."""
    anchor = Session.objects.create(workspace=ws, agent=agent, title="anchor")
    s = session or Session.objects.create(workspace=ws, agent=agent, title="Board pack", origin=Session.ORIGIN_RUNNER)
    Turn.objects.create(chat_session=anchor, canopy_session=s, origin=Turn.ORIGIN_EMAIL, turn_mode="auto",
                        idempotency_key=f"{agent.slug}{message_id}{via}", status=Turn.DONE,
                        origin_ref={"thread_id": agent.slug, "message_id": message_id,
                                    **({"via": via} if via else {})})
    return s


def _bundles(client, owner, query=""):
    r = client.get(f"/api/canopy-sessions/?workspace=board&state=all{query}", **pat_headers(owner))
    assert r.status_code == 200, r.content
    return {row["id"]: row["bundle"] for row in r.json()}


@pytest.mark.parametrize("query", ["", "&reply=true"])
def test_the_copies_of_one_team_email_share_a_bundle(client, w, query):
    owner, ws, a = w
    ben, eric = _mail(ws, a["ben"], "<one@x>"), _mail(ws, a["eric"], "<one@x>")
    got = _bundles(client, owner, query)
    assert got[str(ben.pk)] == got[str(eric.pk)]
    b = got[str(ben.pk)]
    assert b["address"] == VIA and b["team"] == "Virtual board"
    assert "one@x" not in b["key"]


def test_another_email_is_another_bundle(client, w):
    owner, ws, a = w
    one, two = _mail(ws, a["ben"], "<one@x>"), _mail(ws, a["ben"], "<two@x>")
    got = _bundles(client, owner)
    assert got[str(one.pk)]["key"] != got[str(two.pk)]["key"]


def test_a_later_round_stays_in_its_bundle(client, w):
    owner, ws, a = w
    ben, eric = _mail(ws, a["ben"], "<one@x>"), _mail(ws, a["eric"], "<one@x>")
    _mail(ws, a["eric"], "<bens-reply@x>", session=eric)
    got = _bundles(client, owner)
    assert got[str(ben.pk)] == got[str(eric.pk)]


def test_mail_to_one_agent_and_a_plain_chat_have_no_bundle(client, w):
    owner, ws, a = w
    direct = _mail(ws, a["ben"], "<one@x>", via="")
    chat = Session.objects.create(workspace=ws, agent=a["ben"], title="chat", created_by=owner)
    got = _bundles(client, owner)
    assert got[str(direct.pk)] is None and got[str(chat.pk)] is None


def test_the_list_across_your_workspaces_carries_it_too(client, w):
    owner, ws, a = w
    s = _mail(ws, a["ben"], "<one@x>")
    r = client.get("/api/me/sessions/?state=all", **pat_headers(owner))
    assert {row["id"]: row["bundle"] for row in r.json()}[str(s.pk)]["team"] == "Virtual board"
