"""Use of a specialty given across organisations (`apps/agents/specialty_sharing.py`).

The case that shaped it: one organisation's agents work from a specialty, and an agent of
another organisation should too, without that opening anything else of the project.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.db import IntegrityError, transaction
from django.test import Client

from apps.agents import move, services, specialties, specialty_sharing, specialty_upkeep
from apps.agents import project_files as pf
from apps.agents.models import Agent, AgentProject, ProjectService, SpecialtyAdoption, SpecialtyGrant
from apps.harness import turn_asker
from apps.mcp import project_gateway
from apps.mcp.models import MCPAuditLog
from apps.mcp.projects import readable_project
from apps.mcp.refusals import Refusal
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user
from tests.token_helpers import bearer_headers
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
OWN = "/api/workspace-projects/home/programmer/"
GRANTS = OWN + "use-grants/"
THEIRS = "/api/shared-specialties/"
SKILL = "---\nname: review\ndescription: Review a change\n---\nRead the diff.\n"
R = WorkspaceMembership


def _call(user, method, url, body=None):
    raw, _ = PersonalToken.create_for_user(user=user, label="t")
    return getattr(Client(), method)(url, data=body, content_type="application/json", **bearer_headers(raw))


@built_once
def w():
    w = SimpleNamespace()
    w.admin, w.editor, w.there, w.member, w.both = (
        _user(n) for n in ("admin", "editor", "there-admin", "there-member", "both"))
    w.home = Workspace.objects.create(slug="home", display_name="Home org", created_by=w.admin)
    w.away = Workspace.objects.create(slug="away", display_name="Away org", created_by=w.there)
    w.below = Workspace.objects.create(slug="away-below", display_name="Below", created_by=w.there, parent=w.away)
    w.third = Workspace.objects.create(slug="third", display_name="Third", created_by=w.both)
    w.lead_login, w.guest_login = _user("lead-login"), _user("guest-login")
    for ws, u, role in ((w.home, w.admin, R.ADMIN), (w.home, w.editor, R.EDITOR), (w.away, w.there, R.ADMIN),
                        (w.away, w.member, R.EDITOR), (w.home, w.both, R.ADMIN), (w.away, w.both, R.ADMIN),
                        (w.home, w.lead_login, R.EDITOR), (w.away, w.guest_login, R.ADMIN)):
        WorkspaceMembership.objects.create(workspace=ws, user=u, role=role)
    w.lead = Agent.objects.create(slug="lead", name="Lead", workspace=w.home, owner=w.admin, user=w.lead_login)
    w.guest = Agent.objects.create(slug="guest", name="Guest", workspace=w.away, owner=w.there, user=w.guest_login,
                                   inherit_workspace_defaults=False)
    w.project = AgentProject.objects.create(
        name="Programmer", workspace=w.home, handle="programmer", owner_user=w.admin, agent=w.lead,
        kind=AgentProject.SPECIALTY, use_when="writing code", notes="private notes")
    rev = pf.create_draft(w.project, base=0, message="first", by=w.lead_login, changes=[
        {"path": "README.md", "content": "Start with the failing test.\n"},
        {"path": "skills/review/SKILL.md", "content": SKILL}])
    pf.publish(w.project, rev.number, by=w.lead_login)
    return w


def _offer(w, user=None, **body):
    return _call(user or w.admin, "post", GRANTS, body or {"workspace": "away"})


def _accepted(w, **body):
    gid = _offer(w, **body).json()["id"]
    assert _call(w.there, "post", f"{THEIRS}{gid}/accept/").status_code == 200
    return gid


def _adopted(w):
    gid = _accepted(w)
    r = _call(w.there, "put", f"{THEIRS}{gid}/agents/guest/")
    assert r.status_code == 200, r.content
    return gid


def _opens(user) -> bool:
    try:
        project_gateway._resolve(user, "home/programmer")
        return True
    except Refusal:
        return False


# ---- both sides decide ----


def test_nothing_opens_until_the_other_side_accepts_and_an_agent_adopts(w):
    assert _offer(w).json()["status"] == "waiting"
    gid = SpecialtyGrant.objects.get().pk
    assert not _opens(w.guest_login)
    assert _call(w.there, "put", f"{THEIRS}{gid}/agents/guest/").status_code == 409

    assert _call(w.there, "post", f"{THEIRS}{gid}/accept/").json()["status"] == "accepted"
    assert _opens(w.guest_login) and _opens(w.member)
    assert specialties.held_by(w.guest) == []  # accepted, and no agent made to work from it

    assert _call(w.there, "put", f"{THEIRS}{gid}/agents/guest/").json()["agents"] == ["guest"]
    assert specialties.held_by(w.guest) == [
        {"address": "home/programmer", "name": "Programmer", "use_when": "writing code"}]


def test_offering_takes_an_admin_of_its_workspace(w):
    assert _offer(w, w.editor, workspace="away").status_code == 403
    assert _offer(w, w.there, workspace="away").status_code == 404
    assert _offer(w, w.lead_login, workspace="away").status_code == 403
    assert not SpecialtyGrant.objects.exists()


def test_accepting_takes_an_admin_of_the_side_named(w):
    gid = _offer(w).json()["id"]
    assert _call(w.member, "post", f"{THEIRS}{gid}/accept/").status_code == 403
    assert _call(w.admin, "post", f"{THEIRS}{gid}/accept/").status_code == 404  # the offering side
    # An agent's own login is an admin there, and acts for nobody.
    assert _call(w.guest_login, "post", f"{THEIRS}{gid}/accept/").status_code == 403
    assert SpecialtyGrant.objects.get().accepted_at is None


def test_an_agent_decides_only_as_far_as_the_person_in_its_turn(w, monkeypatch):
    grant = specialty_sharing.offer(w.admin, w.project, workspace="away")
    for person, may in ((w.member, False), (w.there, True)):
        monkeypatch.setattr(turn_asker, "asked_by",
                            lambda user, p=person: SimpleNamespace(user=p) if user == w.guest_login else None)
        assert specialty_sharing.may_accept(w.guest_login, grant) is may
    # The person holds it and the agent does not: still no.
    monkeypatch.setattr(turn_asker, "asked_by", lambda user: SimpleNamespace(user=w.there))
    assert not specialty_sharing.may_accept(w.lead_login, grant)


def test_adopting_takes_someone_who_may_change_the_agent(w):
    gid = _accepted(w)
    assert _call(w.member, "put", f"{THEIRS}{gid}/agents/guest/").status_code == 403
    assert _call(w.there, "put", f"{THEIRS}{gid}/agents/lead/").status_code == 404
    assert not SpecialtyAdoption.objects.exists()


# ---- use is not reading the project ----


def test_use_opens_the_guide_and_skills_and_nothing_else(w):
    _adopted(w)
    assert "Its page:" in project_gateway._card(w.editor, w.project)
    ProjectService.objects.create(project=w.project, kind="kb", name="kb", kb_key="kb/1.sqlite.gz")
    card = project_gateway._card(w.guest_login, w.project)
    assert "Start with the failing test." in card and "review" in card
    assert "Its page:" not in card and "private notes" not in card
    assert "Read the diff." in project_gateway._skill_text(w.project, "review")
    assert readable_project(w.guest_login, "home", "programmer") is None  # its knowledge base

    for user in (w.guest_login, w.there):
        for url in (OWN, OWN + "files/", OWN + "shares/", OWN + "members/", GRANTS):
            assert _call(user, "get", url).status_code == 404, url
        assert _call(user, "patch", OWN, {"notes": "x"}).status_code == 404
        assert _call(user, "put", OWN + "files/draft", {"base": 1, "message": "m", "changes": [
            {"path": "README.md", "content": "x"}]}).status_code == 404
    assert w.guest not in w.project.member_agents.all()
    assert not services.may_join_workspace_project(w.guest, w.project)
    assert _call(w.there, "get", "/api/workspace-projects/?workspace=away").json() == []


def test_its_use_is_logged_on_the_side_that_used_it_and_counted_without_a_name(w, monkeypatch):
    _adopted(w)
    monkeypatch.setattr(project_gateway, "get_access_token", lambda: None)
    project_gateway._record_use(w.guest_login, w.project, "project_skill", "review")
    assert MCPAuditLog.objects.get().workspace_slug == "away"
    use = specialty_upkeep.use(w.project)
    assert use["loaded"] == 1 and "guest" not in [a["slug"] for a in use["agents"]]
    assert "guest" not in _call(w.admin, "get", GRANTS).content.decode()


def test_only_a_specialty_and_only_while_it_is_active(w):
    _adopted(w)
    r = _call(w.admin, "patch", OWN, {"kind": "project"})
    assert r.status_code == 409 and "access list" in r.json()["detail"]
    AgentProject.objects.filter(pk=w.project.pk).update(status="paused")
    assert not _opens(w.guest_login) and specialties.held_by(w.guest) == []
    assert _call(w.there, "get", THEIRS + "?workspace=away").json()[0]["status"] == "paused"

    plain = AgentProject.objects.create(name="Work", workspace=w.home, handle="work")
    r = _call(w.admin, "post", f"/api/workspace-projects/home/{plain.handle}/use-grants/", {"workspace": "away"})
    assert r.status_code == 422


# ---- who it can name ----


def test_a_workspace_covers_those_below_it_and_no_other_organisation(w):
    gid = _accepted(w)
    deep = Agent.objects.create(slug="deep", name="Deep", workspace=w.below, owner=w.there)
    assert _call(w.there, "put", f"{THEIRS}{gid}/agents/deep/").status_code == 200
    assert [s["address"] for s in specialties.held_by(deep)] == ["home/programmer"]
    outsider = _user("outsider")
    WorkspaceMembership.objects.create(workspace=w.third, user=outsider, role=R.ADMIN)
    assert not _opens(outsider)
    assert _call(outsider, "delete", f"{THEIRS}{gid}/").status_code == 404


def test_one_agent_or_one_person_can_be_named(w):
    # `admin` shares no workspace with either, so neither is confirmed to exist.
    assert _offer(w, agent="guest").status_code == 404
    assert _offer(w, email=w.member.email).status_code == 404

    gid = _offer(w, w.both, agent="guest").json()["id"]
    assert _call(w.there, "post", f"{THEIRS}{gid}/accept/").status_code == 200
    assert _opens(w.guest_login) and not _opens(w.member)
    assert _call(w.there, "put", f"{THEIRS}{gid}/agents/guest/").status_code == 200

    gid = _offer(w, w.both, email=w.member.email).json()["id"]
    assert _call(w.there, "post", f"{THEIRS}{gid}/accept/").status_code == 404  # theirs alone
    assert _call(w.member, "post", f"{THEIRS}{gid}/accept/").status_code == 200
    assert _opens(w.member)
    assert not specialty_sharing.covers(SpecialtyGrant.objects.get(pk=gid), w.guest)


def test_an_offer_names_exactly_one_side(w):
    assert _offer(w, workspace="away", agent="guest").status_code == 422
    assert _offer(w, workspace="home").status_code == 422
    assert _offer(w, workspace="nowhere").status_code == 404
    assert _offer(w).json()["id"] == _offer(w).json()["id"]
    with pytest.raises(IntegrityError), transaction.atomic():
        SpecialtyGrant.objects.create(project=w.project, workspace=w.away, agent=w.guest)


# ---- ending it ----


@pytest.mark.parametrize("side", ["own", "theirs", "drop"])
def test_either_side_ends_it_at_once(w, side):
    gid = _adopted(w)
    if side == "own":
        r = _call(w.admin, "delete", f"{GRANTS}{gid}/")
        assert r.json() == {"stopped_agents": []}  # which agents is the other side's
    elif side == "theirs":
        assert _call(w.member, "delete", f"{THEIRS}{gid}/").status_code == 403
        assert _call(w.there, "delete", f"{THEIRS}{gid}/").json() == {"stopped_agents": ["guest"]}
    else:
        assert _call(w.there, "delete", f"{THEIRS}{gid}/agents/guest/").json()["agents"] == []
    assert specialties.held_by(w.guest) == [] and not SpecialtyAdoption.objects.exists()
    assert _opens(w.guest_login) is (side == "drop")


def test_moving_the_agent_out_of_reach_ends_its_adoption(w):
    _adopted(w)
    WorkspaceMembership.objects.create(workspace=w.third, user=w.there, role=R.OWNER)
    plan = move.plan(w.guest, w.third, by=w.there)
    assert "specialty_adoptions" in {row["kind"] for row in plan.stops_working}
    Agent.objects.filter(pk=w.guest.pk).update(workspace=w.third)
    assert SpecialtyAdoption.objects.exists()
    assert specialties.held_by(Agent.objects.get(pk=w.guest.pk)) == []  # asked at the read, not only by the move
    Agent.objects.filter(pk=w.guest.pk).update(workspace=w.away)
    move.move(Agent.objects.get(pk=w.guest.pk), w.third, by=w.there)
    assert not SpecialtyAdoption.objects.exists()


def test_a_specialty_that_leaves_its_organisation_takes_no_grants_along(w):
    _adopted(w)
    AgentProject.objects.filter(pk=w.project.pk).update(agent=None)
    services.promote_project(AgentProject.objects.get(pk=w.project.pk), "programmer", "third")
    assert not SpecialtyGrant.objects.exists()


def test_an_agent_holds_at_most_so_many_counting_both_ways(w, monkeypatch):
    monkeypatch.setattr(specialties, "HELD_MAX", 1)
    AgentProject.objects.create(name="Own", workspace=w.away, handle="own", kind=AgentProject.SPECIALTY,
                                use_when="x").member_agents.add(w.guest)
    gid = _accepted(w)
    assert _call(w.there, "put", f"{THEIRS}{gid}/agents/guest/").status_code == 409
    assert not SpecialtyAdoption.objects.exists()
