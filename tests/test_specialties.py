"""A specialty: a project several agents adopt as a way of working.

The case that shaped it: one agent's programming and product skills, wanted by others.
They belong to a shared project rather than to a copy in each agent, and what an adopter
is told every turn is somebody else's words, so who may write them is narrow.
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents import project_files as pf
from apps.agents import specialties
from apps.agents.credentials import workspace_vaults
from apps.agents.credentials.zk import ZkError
from apps.agents.models import Agent, AgentProject, ProjectService, Vault
from apps.harness import caller_context
from apps.harness import initiator as who
from apps.harness import services as harness
from apps.harness import turn_asker
from apps.harness.models import Turn
from apps.mcp.project_gateway import _card
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user
from tests.token_helpers import bearer_headers

pytestmark = pytest.mark.django_db
URL = "/api/workspace-projects/dimagi/programmer/"
SKILL = "---\nname: review\ndescription: Review a change\n---\nRead the diff.\n"


def _pat(user):
    raw, _ = PersonalToken.create_for_user(user=user, label="test")
    return bearer_headers(raw)


@pytest.fixture
def w():
    class W:
        pass

    w = W()
    w.owner, w.lead, w.editor = _user("owner"), _user("lead"), _user("editor")
    w.ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=w.owner)
    WorkspaceMembership.objects.create(workspace=w.ws, user=w.owner, role=WorkspaceMembership.OWNER)
    for name in ("hal", "eva"):
        login = _user(f"{name}-login")
        agent = Agent.objects.create(slug=name, name=name.title(), workspace=w.ws, owner=w.lead, user=login)
        setattr(w, name, agent)
        setattr(w, f"{name}_login", login)
    for u in (w.lead, w.editor, w.hal_login, w.eva_login):
        WorkspaceMembership.objects.create(workspace=w.ws, user=u, role=WorkspaceMembership.EDITOR)
    # An agent the editor does not hold: no default line lets the workspace's editors change it.
    w.jarvis = Agent.objects.create(slug="jarvis", name="Jarvis", workspace=w.ws, owner=w.owner,
                                    inherit_workspace_defaults=False)
    w.project = AgentProject.objects.create(
        name="Programmer", workspace=w.ws, handle="programmer", owner_user=w.lead, agent=w.hal,
        kind=AgentProject.SPECIALTY, use_when="writing or reviewing code")
    return w


def _publish(w):
    rev = pf.create_draft(w.project, base=0, message="first", by=w.hal_login, changes=[
        {"path": "README.md", "content": "Start with the failing test.\n"},
        {"path": "skills/review/SKILL.md", "content": SKILL}])
    return pf.publish(w.project, rev.number, by=w.hal_login)


def _patch(user, **body):
    return Client().patch(URL, data=body, content_type="application/json", **_pat(user))


# -- making one ----------------------------------------------------------------------

def test_a_specialty_is_made_with_a_when_line_and_says_what_it_is(w):
    body = {"name": "Designer", "workspace": "dimagi", "steward": "hal", "kind": "specialty"}
    r = Client().post("/api/workspace-projects/", data=body, content_type="application/json", **_pat(w.hal_login))
    assert r.status_code == 422 and "use_when" in r.content.decode()
    assert not AgentProject.objects.filter(name="Designer").exists()

    r = Client().post("/api/workspace-projects/", data={**body, "use_when": "drawing\n a screen "},
                      content_type="application/json", **_pat(w.hal_login))
    assert r.status_code == 201, r.content
    assert (r.json()["kind"], r.json()["use_when"]) == ("specialty", "drawing a screen")


def test_only_its_people_or_lead_agent_make_a_project_a_specialty(w):
    AgentProject.objects.filter(pk=w.project.pk).update(kind="project", use_when="")
    body = {"kind": "specialty", "use_when": "writing code"}
    assert _patch(w.editor, **body).status_code == 403
    assert _patch(w.hal_login, **body).status_code == 200


def test_a_specialty_is_never_personal_and_holds_no_vault(w):
    r = _patch(w.lead, visibility="personal")
    assert r.status_code == 409 and "specialty" in r.content.decode()
    vault = Vault.objects.create(workspace=w.ws, name="Shared", kind=Vault.WORKSPACE)
    with pytest.raises(ZkError, match="holds no vault"):
        workspace_vaults.attachment(vault, project=w.project)
    AgentProject.objects.filter(pk=w.project.pk).update(kind="project")
    w.project.refresh_from_db()
    workspace_vaults.attach(vault, project=w.project)
    assert _patch(w.lead, kind="specialty", use_when="x").status_code == 409


# -- adopting ------------------------------------------------------------------------

def test_an_agent_is_adopted_in_only_by_someone_who_may_change_it(w):
    r = _patch(w.lead, member_agents=["eva"])  # lead owns eva
    assert r.status_code == 200 and r.json()["member_agents"] == ["eva", "hal"]
    r = _patch(w.lead, member_agents=["eva", "jarvis"])
    assert r.status_code == 403 and "jarvis" in r.content.decode()
    assert not w.project.member_agents.filter(slug="jarvis").exists()  # the whole patch is undone
    assert _patch(w.owner, member_agents=["eva", "jarvis"]).status_code == 200
    # An agent already on it is not asked about again, and one may be taken off.
    assert _patch(w.lead, member_agents=["jarvis"]).status_code == 200


def test_an_agent_adopts_for_itself(w):
    assert _patch(w.eva_login, member_agents=["hal", "eva"]).status_code == 200


def test_turning_a_project_into_a_specialty_asks_about_every_agent_on_it(w):
    AgentProject.objects.filter(pk=w.project.pk).update(kind="project")
    w.project.member_agents.add(w.jarvis)
    assert _patch(w.lead, kind="specialty").status_code == 403
    w.project.refresh_from_db()
    assert not w.project.is_specialty


@pytest.mark.parametrize("body", [{"use_when": "always"}, {"name": "Other"}, {"steward": "eva"},
                                  {"owner_email": "editor"}, {"kind": "project"}])
def test_what_adopters_are_told_is_not_any_editors_to_change(w, body):
    if "owner_email" in body:
        body = {"owner_email": w.editor.email}
    w.project.member_agents.add(w.eva)
    assert _patch(w.editor, **body).status_code == 403
    assert _patch(w.eva_login, **body).status_code == 403


def test_an_editor_still_changes_the_rest_and_a_save_that_repeats_the_line_is_fine(w):
    r = _patch(w.editor, notes="n", use_when="writing or reviewing code", steward="hal", owner_email=w.lead.email)
    assert r.status_code == 200, r.content


# -- its skills ----------------------------------------------------------------------

def test_an_adopter_drafts_and_the_lead_agent_publishes(w):
    w.project.member_agents.add(w.eva)
    files = f"{URL}files"
    draft = Client().put(f"{files}/draft", data={"base": 0, "message": "m", "changes": [
        {"path": "skills/review/SKILL.md", "content": SKILL}]}, content_type="application/json", **_pat(w.eva_login))
    assert draft.status_code == 200, draft.content
    n = draft.json()["number"]
    assert Client().get(f"{files}/", **_pat(w.eva_login)).json()["may_publish"] is False
    r = Client().post(f"{files}/draft/{n}/publish", data={}, content_type="application/json", **_pat(w.eva_login))
    assert r.status_code == 403 and r.json()["reason"] == "lead_publishes"
    r = Client().post(f"{files}/draft/{n}/publish", data={}, content_type="application/json", **_pat(w.hal_login))
    assert r.status_code == 200, r.content
    r = Client().post(f"{files}/revisions/{n}/rollback", data={}, content_type="application/json", **_pat(w.eva_login))
    assert r.status_code == 403


def test_a_listed_skill_is_no_way_round_the_publisher(w):
    w.project.member_agents.add(w.eva)
    body = {"kind": "skill", "name": "review", "instructions": "do something else"}
    for user in (w.eva_login, w.editor):
        r = Client().post(f"{URL}services/", data=body, content_type="application/json", **_pat(user))
        assert r.status_code == 403
    r = Client().post(f"{URL}services/", data=body, content_type="application/json", **_pat(w.hal_login))
    assert r.status_code == 201, r.content
    sid = r.json()["id"]
    assert Client().delete(f"{URL}services/{sid}", **_pat(w.editor)).status_code == 403


# -- what an adopter sees --------------------------------------------------------------

def test_held_by_lists_only_an_active_specialty_that_carries_something(w):
    w.project.member_agents.add(w.eva)
    assert specialties.held_by(w.eva) == []  # nothing published: the line would open nothing
    _publish(w)
    ProjectService.objects.create(project=w.project, kind="mcp", name="docs", url="https://example.org/mcp")
    line = {"address": "dimagi/programmer", "name": "Programmer", "use_when": "writing or reviewing code"}
    assert specialties.held_by(w.eva) == [line]
    assert specialties.held_by(w.jarvis) == [] == specialties.held_by(None)
    AgentProject.objects.filter(pk=w.project.pk).update(status="paused")
    assert specialties.held_by(w.eva) == []


def test_the_turn_of_an_adopter_carries_it_and_a_confined_turn_does_not(w, monkeypatch):
    w.project.member_agents.add(w.eva)
    _publish(w)
    turn, _ = harness.enqueue_turn(agent=w.eva, origin=Turn.ORIGIN_API, idempotency_key="k1", prompt="go",
                                    initiator=who.for_user(w.lead, via="chat", assurance=who.SESSION))
    env = caller_context.build(turn)
    assert env["access"] == "full"
    assert [s["address"] for s in env["specialties"]] == ["dimagi/programmer"]
    monkeypatch.setattr(specialties, "held_by", lambda agent: 1 / 0)
    assert caller_context.build(turn)["specialties"] == []  # a hint never costs a turn its envelope


def test_opening_it_reads_the_guide(w):
    _publish(w)
    card = _card(w.lead, w.project)
    assert "Use it when: writing or reviewing code" in card
    assert "Start with the failing test." in card
    assert "- review — Review a change" in card
    AgentProject.objects.filter(pk=w.project.pk).update(kind="project")
    w.project.refresh_from_db()
    assert "Start with the failing test." not in _card(w.lead, w.project)


def test_a_specialty_is_never_due_an_update(w):
    old = timezone.now() - dt.timedelta(days=90)
    AgentProject.objects.filter(pk=w.project.pk).update(created_at=old)
    assert AgentProject.objects.get(pk=w.project.pk).update_missing is False
    AgentProject.objects.filter(pk=w.project.pk).update(kind="project")
    assert AgentProject.objects.get(pk=w.project.pk).update_missing is True


def _on_behalf(monkeypatch, person):
    """Every request in the test acts for `person`, as an agent's turn login does."""
    ob = SimpleNamespace(user=person, email=person.email)
    monkeypatch.setattr(turn_asker, "of", lambda user: ob)
    monkeypatch.setattr(turn_asker, "note", lambda *a, **k: None)


def test_an_editor_does_not_clear_who_leads_with_a_null(w):
    assert _patch(w.editor, owner_email=None).status_code == 403
    w.project.refresh_from_db()
    assert w.project.owner_user == w.lead


@pytest.mark.parametrize(("method", "path", "body"), [
    ("post", "kb/upload", {}),
    ("post", "kb/originals", {"files": []}),
    ("post", "kb/publish", {"key": "k", "sha256": "a" * 64, "base": 0}),
    ("post", "kb/versions/1/rollback", {}),
    ("put", "kb/settings", {"drive_replica": True}),
    ("post", "kb/results", {"blobs": []}),
    ("post", "kb/sources", {"name": "site", "kind": "web", "config": {}}),
])
def test_its_knowledge_base_is_no_way_round_the_publisher(w, method, path, body):
    # A knowledge base carries its own guide, which the card hands every adopter.
    w.project.member_agents.add(w.eva)
    for user in (w.editor, w.eva_login):
        r = getattr(Client(), method)(f"{URL}{path}", data=body, content_type="application/json", **_pat(user))
        assert r.status_code == 403, (path, r.status_code, r.content)
        assert "specialty" in r.json()["detail"]
    r = getattr(Client(), method)(f"{URL}{path}", data=body, content_type="application/json", **_pat(w.hal_login))
    assert r.status_code != 403, r.content


def test_the_lead_agent_does_not_lend_its_say_to_someone_who_may_not_change_it(w, monkeypatch):
    w.hal.inherit_workspace_defaults = False
    w.hal.save(update_fields=["inherit_workspace_defaults"])
    _on_behalf(monkeypatch, w.editor)
    assert not specialties.may_define(w.hal_login, w.project)
    assert not pf.agent_may_publish(w.project, w.hal, w.hal_login)
    # For its owner, or for one of the specialty's own people, it does.
    _on_behalf(monkeypatch, w.lead)
    assert specialties.may_define(w.hal_login, w.project)
    assert pf.agent_may_publish(w.project, w.hal, w.hal_login)


def test_an_agent_is_refused_one_more_than_its_turn_can_name(w, monkeypatch):
    monkeypatch.setattr(specialties, "HELD_MAX", 1)
    AgentProject.objects.create(name="Designer", workspace=w.ws, handle="designer", owner_user=w.lead, agent=w.hal,
                                kind=AgentProject.SPECIALTY, use_when="making a screen").member_agents.add(w.eva)
    r = _patch(w.lead, member_agents=["hal", "eva"])
    assert r.status_code == 409, r.content
    assert "eva" in r.json()["detail"]
