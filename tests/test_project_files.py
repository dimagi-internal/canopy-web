"""A project's files: a git repository canopy hosts for the project, drafted by whoever may
change the project and published only by a person its vaults already open to.

The case that shaped it: a shared Intacct project whose skill signs in to Intacct with a
script, using the login in the project's vault. The script is tooling many projects'
agents use, so it lives with the project, not in one agent; and since it runs with the
vault's secrets, an agent may propose a change to it but never publish one.
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from apps.agents import definition_git as git
from apps.agents import project_files as pf
from apps.agents.models import Agent, AgentProject, ProjectFilesRevision, ProjectGitRef, ProjectMember
from apps.harness import caller_tokens
from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.canopy_sessions.models import Session
from apps.events.models import Event
from apps.passkeys.testing import grant_step_up
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.token_helpers import bearer_headers

pytestmark = pytest.mark.django_db
BASE = "/api/workspace-projects/dimagi/intacct/files"
SKILL = "---\nname: intacct-login\ndescription: Sign in to Intacct read-only\n---\nRun login.py.\n"
SCRIPT = "import os\nprint('signing in as', os.environ['INTACCT_USER'])\n"


def _user(name):
    return get_user_model().objects.create_user(username=name, email=f"{name}@dimagi.com")


def _client(user):
    c = Client()
    c.force_login(user)
    grant_step_up(c)
    return c


def _pat(user):
    raw, _ = PersonalToken.create_for_user(user=user, label="test")
    return bearer_headers(raw)


@pytest.fixture
def w():
    class W:
        pass

    w = W()
    w.owner, w.lead, w.editor, w.viewer = _user("owner"), _user("lead"), _user("editor"), _user("viewer")
    w.hal_login = _user("hal-login")
    w.ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=w.owner)
    WorkspaceMembership.objects.create(workspace=w.ws, user=w.owner, role=WorkspaceMembership.OWNER)
    for u in (w.lead, w.editor):
        WorkspaceMembership.objects.create(workspace=w.ws, user=u, role=WorkspaceMembership.EDITOR)
    WorkspaceMembership.objects.create(workspace=w.ws, user=w.viewer, role=WorkspaceMembership.VIEWER)
    WorkspaceMembership.objects.create(workspace=w.ws, user=w.hal_login, role=WorkspaceMembership.EDITOR)
    w.hal = Agent.objects.create(slug="hal", name="Hal", workspace=w.ws, owner=w.owner, user=w.hal_login)
    w.project = AgentProject.objects.create(name="Intacct", workspace=w.ws, handle="intacct", owner_user=w.lead)
    w.project.member_agents.add(w.hal)
    return w


def _draft(client, *, base=0, files=None, headers=None, message="first"):
    changes = [{"path": p, "content": c} for p, c in (files or {"skills/intacct-login/SKILL.md": SKILL,
                                                                 "skills/intacct-login/login.py": SCRIPT}).items()]
    return client.put(f"{BASE}/draft", data={"base": base, "changes": changes, "message": message},
                      content_type="application/json", **(headers or {}))


# -- the file policy ----------------------------------------------------------------

def test_the_policy_takes_skills_with_their_scripts_and_docs():
    assert pf.editable("README.md")
    assert pf.editable("docs/how/intacct.md")
    assert pf.editable("skills/intacct-login/SKILL.md")
    assert pf.editable("skills/intacct-login/login.py")
    assert pf.editable("skills/intacct-login/lib/export.sql")
    assert not pf.editable("hooks/pre.sh")
    assert not pf.editable(".claude-plugin/plugin.json")
    assert not pf.editable("skills/Bad Name/SKILL.md")
    assert not pf.editable("skills/x/blob.bin")
    assert not pf.editable("bin/run")


def test_the_policy_refuses_an_executable_a_secret_and_a_stray_path():
    problems = pf.check_tree({
        "skills/x/run.sh": (b"echo hi\n", True),
        "skills/x/conf.py": (b"TOKEN = 'ghp_" + b"a" * 30 + b"'\n", False),
        "bin/tool": (b"x", False),
    })
    assert {(p.path, p.code) for p in problems} == {
        ("skills/x/run.sh", "executable"), ("skills/x/conf.py", "secret"), ("bin/tool", "not_editable")}


# -- drafting and publishing ----------------------------------------------------------

def test_a_member_agent_drafts_and_publishes_and_it_is_recorded_not_mailed(w, mailoutbox):
    """A member agent's turns already hold the project's vault, so it may publish its files
    (unless only a person publishes here); it is recorded as a workspace event, and nobody
    is emailed (the per-publish mail had no value to the project's people)."""
    hal = Client()
    resp = _draft(hal, headers=_pat(w.hal_login))
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body["status"] == "draft" and body["author_agent"] == "hal"
    assert {c["path"] for c in body["changes"]} == {"skills/intacct-login/SKILL.md", "skills/intacct-login/login.py"}

    published = hal.post(f"{BASE}/draft/{body['number']}/publish", data={"expect_root": body["root_sha256"]},
                         content_type="application/json", **_pat(w.hal_login))
    assert published.status_code == 200, published.content
    assert published.json()["status"] == "published" and published.json()["published_by"] == w.hal_login.email
    assert not [m for m in mailoutbox if "published new files" in m.subject]
    recorded = Event.objects.get(kind="project.files.published_by_agent")
    assert recorded.payload["agent"] == "hal" and recorded.payload["revision"] == body["number"]

    listing = _client(w.viewer).get(f"{BASE}/").json()
    assert listing["live"]["number"] == body["number"] and listing["draft"] is None
    assert listing["skills"] == [{"name": "intacct-login", "description": "Sign in to Intacct read-only",
                                  "files": ["skills/intacct-login/login.py"]}]
    assert listing["may_publish"] is False and listing["may_draft"] is False
    got = _client(w.viewer).get(f"{BASE}/content", {"path": "skills/intacct-login/login.py"})
    assert got.status_code == 200 and got.json()["content"] == SCRIPT


def test_a_workspace_editor_off_the_project_neither_drafts_nor_publishes(w):
    """The side door: an editor the project's vault does not open to must not write code its
    agents run with that vault."""
    editor = _client(w.editor)
    resp = _draft(editor)
    assert resp.status_code == 403 and resp.json()["reason"] == "not_on_project"
    rev = _draft(_client(w.lead)).json()
    resp = editor.post(f"{BASE}/draft/{rev['number']}/publish", data={}, content_type="application/json")
    assert resp.status_code == 403 and resp.json()["reason"] == "not_on_project"
    assert editor.get(f"{BASE}/").json()["draft"] is None


def test_an_agent_not_on_the_project_neither_drafts_nor_publishes(w):
    eva_login = _user("eva-login")
    WorkspaceMembership.objects.create(workspace=w.ws, user=eva_login, role=WorkspaceMembership.EDITOR)
    Agent.objects.create(slug="eva", name="Eva", workspace=w.ws, owner=w.owner, user=eva_login)
    resp = _draft(Client(), headers=_pat(eva_login))
    assert resp.status_code == 403 and resp.json()["reason"] == "agent_not_on_project"


def test_a_member_drafts_and_publishes(w):
    ProjectMember.objects.create(project=w.project, user=w.editor, role="member", added_by=w.lead)
    rev = _draft(_client(w.editor)).json()
    assert _client(w.editor).post(f"{BASE}/draft/{rev['number']}/publish", data={},
                                  content_type="application/json").status_code == 200


def test_where_only_a_person_publishes_an_agent_drafts_and_a_person_publishes(w):
    w.project.files_person_publishes = True
    w.project.save(update_fields=["files_person_publishes"])
    rev = _draft(Client(), headers=_pat(w.hal_login)).json()
    refused = Client().post(f"{BASE}/draft/{rev['number']}/publish", data={}, content_type="application/json",
                            **_pat(w.hal_login))
    assert refused.status_code == 403 and refused.json()["reason"] == "person_publishes"
    assert _client(w.lead).post(f"{BASE}/draft/{rev['number']}/publish", data={},
                                content_type="application/json").status_code == 200


def test_agents_publish_unless_the_people_turn_it_on_shared_or_not(w):
    from apps.agents.models import ProjectShare

    other = Workspace.objects.create(slug="connect", display_name="Connect", created_by=w.owner)
    ProjectShare.objects.create(project=w.project, workspace=other)
    assert pf.person_publishes(w.project) is False
    w.project.files_person_publishes = True
    assert pf.person_publishes(w.project) is True


def test_only_the_projects_managers_set_who_publishes(w):
    url = f"{BASE}/settings"
    member_agent = Client().put(url, data={"person_publishes": True}, content_type="application/json",
                                **_pat(w.hal_login))
    assert member_agent.status_code == 403
    resp = _client(w.lead).put(url, data={"person_publishes": True}, content_type="application/json")
    assert resp.status_code == 200 and resp.json()["person_publishes"] is True
    assert resp.json()["person_publishes_set"] is True
    reset = _client(w.lead).put(url, data={"person_publishes": None}, content_type="application/json")
    assert reset.json()["person_publishes_set"] is None and reset.json()["person_publishes"] is False


def test_a_project_admin_and_a_workspace_owner_publish(w):
    ProjectMember.objects.create(project=w.project, user=w.editor, role="admin", added_by=w.lead)
    rev = _draft(_client(w.lead)).json()
    assert _client(w.editor).post(f"{BASE}/draft/{rev['number']}/publish", data={},
                                  content_type="application/json").status_code == 200
    second = _draft(_client(w.lead), base=rev["number"], files={"README.md": "Intacct tooling\n"}).json()
    assert _client(w.owner).post(f"{BASE}/draft/{second['number']}/publish", data={},
                                 content_type="application/json").status_code == 200


def test_a_conversations_caller_token_never_publishes(w):
    rev = _draft(_client(w.lead)).json()
    session = Session.objects.create(workspace=w.ws, project="canopy-web", created_by=w.lead, title="chat")
    turn = Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="publish",
                               idempotency_key="k1", initiator_kind=who.USER, initiator_user=w.lead,
                               initiator_assurance=who.SESSION)
    raw = caller_tokens.mint(turn, scoped=True)
    resp = Client().post(f"{BASE}/draft/{rev['number']}/publish", data={}, content_type="application/json",
                         **bearer_headers(raw))
    assert resp.status_code == 403


def test_an_agent_acting_as_the_lead_publishes_and_is_named(w, monkeypatch):
    """As for a stored agent's definition: an agent acting AS a publisher under an act-as-you
    permission the person approved with their passkey may publish, and the audit row names it."""
    from types import SimpleNamespace
    from unittest import mock

    from apps.agents import api_project_files
    rev = _draft(_client(w.lead)).json()
    grant = SimpleNamespace(pk="g-1", agent_id=7, agent=SimpleNamespace(slug="hal"), person_id=w.lead.pk, person=w.lead)
    monkeypatch.setattr(api_project_files.acting_person, "person_or_act_as", lambda request: (w.lead, grant))
    with mock.patch.object(api_project_files.audit, "note_acting") as noted:
        resp = Client().post(f"{BASE}/draft/{rev['number']}/publish", data={}, content_type="application/json",
                             **_pat(w.lead))
    assert resp.status_code == 200, resp.content
    assert noted.call_args.args[1] == {"agent": "hal", "act_as_grant": "g-1", "for_id": w.lead.pk,
                                       "for": w.lead.email}


def test_an_act_as_permission_that_is_not_live_publishes_nothing(w, monkeypatch):
    from apps.agents import api_project_files
    rev = _draft(_client(w.lead)).json()
    monkeypatch.setattr(api_project_files.acting_person, "person_or_act_as", lambda request: "act_as_expired")
    resp = Client().post(f"{BASE}/draft/{rev['number']}/publish", data={}, content_type="application/json",
                         **_pat(w.lead))
    assert resp.status_code == 403 and resp.json()["reason"] == "act_as_expired"


def test_the_lead_publishes_with_a_pat(w):
    rev = _draft(_client(w.lead)).json()
    resp = Client().post(f"{BASE}/draft/{rev['number']}/publish", data={}, content_type="application/json",
                         **_pat(w.lead))
    assert resp.status_code == 200, resp.content


def test_a_viewer_neither_drafts_nor_sees_a_draft(w):
    _draft(_client(w.lead))
    viewer = _client(w.viewer)
    assert _draft(viewer).status_code == 403
    assert viewer.get(f"{BASE}/").json()["draft"] is None
    assert viewer.get(f"{BASE}/content", {"path": "skills/intacct-login/login.py", "revision": 1}).status_code == 404


def test_a_draft_on_files_no_longer_live_is_refused(w):
    lead = _client(w.lead)
    first = _draft(lead).json()
    lead.post(f"{BASE}/draft/{first['number']}/publish", data={}, content_type="application/json")
    stale = _draft(lead, base=0, files={"README.md": "x\n"})
    assert stale.status_code == 409 and stale.json()["error"] == "stale_base"


def test_a_new_draft_replaces_the_old_and_a_refused_file_refuses_the_draft(w):
    lead = _client(w.lead)
    one = _draft(lead).json()
    two = _draft(lead, files={"README.md": "x\n"}).json()
    assert ProjectFilesRevision.objects.get(project=w.project, number=one["number"]).status == "discarded"
    assert two["status"] == "draft"
    bad = _draft(lead, files={"skills/x/creds.py": "KEY = 'AKIA" + "A" * 16 + "'\n"})
    assert bad.status_code == 422 and bad.json()["problems"][0]["code"] == "secret"
    # The refused draft changed nothing: the earlier draft is still the draft.
    assert pf.draft(w.project).number == two["number"]


def test_a_rollback_is_a_new_revision_and_history_is_kept(w):
    lead = _client(w.lead)
    one = _draft(lead).json()
    lead.post(f"{BASE}/draft/{one['number']}/publish", data={}, content_type="application/json")
    two = _draft(lead, base=one["number"], files={"skills/intacct-login/login.py": None}).json()
    lead.post(f"{BASE}/draft/{two['number']}/publish", data={}, content_type="application/json")
    assert "skills/intacct-login/login.py" not in {f["path"] for f in lead.get(f"{BASE}/").json()["live"]["files"]}
    back = lead.post(f"{BASE}/revisions/{one['number']}/rollback", data={}, content_type="application/json").json()
    assert back["status"] == "published" and back["number"] == two["number"] + 1
    assert [r["status"] for r in lead.get(f"{BASE}/revisions/").json()] == ["published", "superseded", "superseded"]


def test_the_repository_is_real_git(w):
    lead = _client(w.lead)
    rev = _draft(lead).json()
    lead.post(f"{BASE}/draft/{rev['number']}/publish", data={}, content_type="application/json")
    refs = git.refs_of(w.project.pk, model=ProjectGitRef, owner=pf.OWNER)
    assert refs[git.MAIN] == rev["commit"] == refs[git.tag_ref(rev["number"])]
    assert git.DRAFT not in refs
    files = git.files_at(pf.object_store(w.project), rev["commit"])
    assert files["skills/intacct-login/login.py"] == (SCRIPT.encode(), False)


def test_only_its_author_or_a_publisher_discards_a_draft(w):
    rev = _draft(_client(w.lead)).json()
    other = _user("other")
    WorkspaceMembership.objects.create(workspace=w.ws, user=other, role=WorkspaceMembership.EDITOR)
    assert _client(other).delete(f"{BASE}/draft/{rev['number']}").status_code == 404  # off the project: no draft
    assert _client(w.lead).delete(f"{BASE}/draft/{rev['number']}").json()["status"] == "discarded"
