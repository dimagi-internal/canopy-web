"""What is learned stays where it belongs: an organisation never learns from a session about another's affairs, and a
project may keep its learning to its people. The case both come from: one person in a work organisation and a family."""
from __future__ import annotations

import json

import pytest

from apps.agents.models import AgentTask, ProjectMember
from apps.brain import elsewhere, outputs, readers, sources
from apps.brain.eligibility import eligible_sources, explain
from apps.brain.models import BrainOutput, BrainSource, LearningConsent
from apps.canopy_sessions import access, audience
from apps.canopy_sessions.models import CoachingOptIn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in as client
from tests.fixtures.brain_project_leg import project_leg_world
from tests.fixtures.brain_world import member, reads, user
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def w():
    out = project_leg_world()
    out["home"] = Workspace.objects.create(slug="home", display_name="Home", created_by=out["alice"])
    member(out["alice"], out["home"], WorkspaceMembership.OWNER)
    reads(out["home"])
    out["team"] = Workspace.objects.create(slug="acme-sales", display_name="Sales", created_by=out["owner"],
                                           parent=out["ws"])
    return out


def fold(session, **canopy):
    """The session's activity changes, saved as `activity.store` saves it."""
    session.activity = {"canopy": canopy}
    session.save(update_fields=["activity"])


def learns(w) -> tuple[bool, str]:
    src = BrainSource.objects.get(pk=w["source"].pk)
    listed = eligible_sources(w["proj"], "learn").filter(pk=src.pk).exists()
    said = explain(src, w["proj"], "learn")
    assert listed == said.ok, "the listing and the judgement must agree"
    return said.ok, said.reason


# ---- an organisation learns only from its own affairs --------------------------------------------

@pytest.mark.parametrize(("canopy", "ok"), [
    ({}, True),
    ({"apps": {"acme/board": "write"}}, True),
    ({"projects": {"acme-sales/q3": "write", "supply": "read"}}, True),      # its own tree, or a bare handle
    ({"projects": {"nowhere/x": "write"}}, True),                            # no such workspace says nothing
    ({"apps": {"home/finances": "read"}}, False),                            # reading it put it in the conversation
    ({"apps": {"home/finances": "write"}}, False),
    ({"projects": {"home/chores": "read"}}, False),
])
def test_a_session_about_another_organisation_is_not_learned_from(w, canopy, ok):
    assert learns(w) == (True, "")
    fold(w["session"], **canopy)
    assert learns(w) == ((True, "") if ok else (False, "about_another_organisation"))


def test_a_task_of_another_organisation_counts_as_its_affairs(w):
    task = AgentTask.objects.create(workspace=w["home"], title="pay the bill")
    fold(w["session"], tasks={task.key: "read"})
    assert learns(w) == (False, "about_another_organisation")


def test_a_source_made_after_the_work_knows_it_too(w):
    BrainSource.objects.all().delete()
    w["session"].activity = {"canopy": {"apps": {"home/finances": "read"}}}
    type(w["session"]).objects.filter(pk=w["session"].pk).update(activity=w["session"].activity)
    assert sources.for_session(w["session"]).elsewhere is True
    assert elsewhere.is_elsewhere(w["session"])


def test_nobody_reads_it_through_learning_and_its_own_people_still_do(w):
    s = w["session"]
    LearningConsent.objects.filter(user=w["alice"]).update(classes=["individual", "project"])
    CoachingOptIn.objects.create(user=w["alice"], set_by=w["alice"])
    s.refresh_from_db()
    assert access.can_read(w["owner"], s)                                  # an owner, through learning mode
    assert access.can_read(w["reader"], s, brain=True)                     # through the project
    fold(s, apps={"home/finances": "read"})
    assert not access.can_read(w["owner"], s)
    assert not access.can_read(w["reader"], s, brain=True)
    assert w["owner"].pk not in audience.readers(s) and w["reader"].pk not in audience.readers(s)
    assert access.can_read(w["alice"], s) and access.can_read(w["bob"], s)


def test_the_person_is_told_why(w):
    fold(w["session"], apps={"home/finances": "read"})
    got = client(w["alice"]).get(f"/api/me/learning/sessions/{w['session'].pk}/").json()
    assert got["elsewhere"] is True and got["excluded"] is False


# ---- a project may keep its learning to its people -----------------------------------------------

def finding(w):
    return BrainOutput.objects.create(capability=w["proj"], workspace=w["ws"], kind="finding", title="t", body={},
                                      subject_type="project", subject=str(w["project"].pk))


def sees(u, out) -> bool:
    return outputs.visible_to(u, as_person=True).filter(pk=out.pk).exists()


def put(u, w, only: bool):
    return client(u).put("/api/brain/workspaces/acme/projects/supply/learning/audience",
                         data=json.dumps({"people_only": only}), content_type="application/json",
                         headers={"X-Canopy-Workspace": "acme"})


def test_a_project_can_keep_its_learning_to_its_people(w):
    out, s, project = finding(w), w["session"], w["project"]
    project.owner_user = w["alice"]
    project.save()
    assert sees(w["reader"], out) and w["reader"].pk in readers.project_reader_ids(s)
    assert put(w["owner"], w, True).status_code == 200
    assert sees(w["alice"], out) and not sees(w["reader"], out) and not sees(w["carol"], out)
    assert not access.can_read(w["reader"], s, brain=True)
    assert w["reader"].pk not in readers.project_reader_ids(s)
    ProjectMember.objects.create(project=project, user=w["reader"])         # added by name: on it, so they read it
    assert sees(w["reader"], out) and access.can_read(w["reader"], s, brain=True)
    assert w["reader"].pk in readers.project_reader_ids(s)


def test_who_may_choose_it_and_a_project_with_no_lead_cannot_shut_itself_in(w):
    assert put(w["owner"], w, True).status_code == 422                      # nobody leads it
    w["project"].owner_user = w["alice"]
    w["project"].save()
    assert put(w["reader"], w, True).status_code == 403
    assert put(w["alice"], w, True).json()["people_only"] is True
    admin = user("admin")
    member(admin, w["ws"], WorkspaceMembership.ADMIN)
    assert put(admin, w, False).status_code == 403                          # an admin may close it, not open it
    assert put(w["alice"], w, False).json()["people_only"] is False
