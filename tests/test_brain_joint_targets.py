"""A joint target: one project's learning that also reads other projects' sessions, to find what spans them. It never
reads a project whose readers are not every reader of the target's own, at add and again at each read. And the one read
that tells a project's people whether it is set up for learning (`api_project.project_learning`)."""
from __future__ import annotations

import pytest
from django.test import Client

from apps.agents.models import Agent, AgentProject, ProjectShare
from apps.brain import associate, context, reading, registry, sources
from apps.brain.models import BrainCapability, BrainTarget, LearningConsent, SourceLink
from apps.canopy_sessions.models import Session
from apps.workspaces.models import Workspace
from apps.workspaces.models import WorkspaceMembership as M
from tests.fixtures.brain_world import fire, member, reads, user

pytestmark = pytest.mark.django_db


def _client(u) -> Client:
    c = Client()
    c.force_login(u)
    return c


def _project(w, handle, n, **kw):
    return AgentProject.objects.create(agent=w["ada"], ext_id=f"P{n}", name=handle, handle=handle,
                                       workspace=w["connect"], status=AgentProject.ACTIVE, **kw)


def _session(w, who, *projects):
    s = Session.objects.create(workspace=w["connect"], created_by=who, origin=Session.ORIGIN_WEB, title="t")
    for p in projects:
        associate.put(sources.for_session(s), p, how="dispatched", tier="core")
    return s


@pytest.fixture()
def w():
    registry.ensure_builtin()
    jj, lead, editor, alice, quiet = (user(n) for n in ("jj", "lead", "editor", "alice", "quiet"))
    dimagi = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj, parent=dimagi)
    labs = Workspace.objects.create(slug="labs", display_name="Labs", created_by=jj, parent=dimagi)
    member(jj, dimagi, M.OWNER)
    for u in (lead, editor, alice, quiet):
        member(u, connect)
    LearningConsent.objects.create(user=alice, classes=["project"])
    reads(dimagi)
    ada = Agent.objects.create(slug="ada", name="Ada", owner=jj, workspace=connect)
    registry.ensure_learners()
    cap = BrainCapability.objects.get(slug="project-learning")
    registry.update(cap, by=jj, enabled=True, operators=[ada], entry="/canopy:brain-learn")
    out = {"jj": jj, "lead": lead, "editor": editor, "alice": alice, "quiet": quiet, "connect": connect, "labs": labs,
           "ada": ada}
    out["kc"], out["mbw"], out["both"] = (_project(out, h, n, owner_user=lead)
                                          for n, h in enumerate(("kc", "mbw", "both"), 1))
    return out


def _aim(u, project, includes=()):
    return _client(u).post("/api/w/connect/brain/targets", {"learner": "project-learning", "project": project,
                                                            "includes": list(includes)}, content_type="application/json")


def _joint(w):
    r = _aim(w["lead"], "both", ["kc", "mbw"])
    assert r.status_code == 200, r.content
    assert r.json()["includes"] == ["kc", "mbw"]
    return BrainTarget.objects.get(pk=r.json()["id"])


def test_a_joint_target_reads_every_included_project_once_and_says_which(w):
    kc, mbw = _session(w, w["alice"], w["kc"]), _session(w, w["alice"], w["mbw"])
    shared = _session(w, w["alice"], w["kc"], w["mbw"])
    _session(w, w["alice"])                                               # tied to nothing: never read
    [run] = fire(_joint(w))
    got = [s.session_id for s in reading.candidates(run)]
    assert sorted(got) == sorted([kc.pk, mbw.pk, shared.pk])
    doc = context.document(run)
    assert doc["target"]["project"] == "both" and doc["target"]["includes"] == ["kc", "mbw"]
    assert any("JOINT run" in line and "kc, mbw" in line for line in context.prompt_lines(run))
    tied = {s.session_id: reading._tied_to(run, s) for s in reading.candidates(run)}
    assert tied == {kc.pk: ["kc"], mbw.pk: ["mbw"], shared.pk: ["kc", "mbw"]}


def test_each_project_still_runs_on_its_own(w):
    kc = _session(w, w["alice"], w["kc"])
    _session(w, w["alice"], w["mbw"])
    _joint(w)
    alone = BrainTarget.objects.get(pk=_aim(w["lead"], "kc").json()["id"])
    [run] = fire(alone)
    assert [s.session_id for s in reading.candidates(run)] == [kc.pk]
    assert context.document(run)["target"]["includes"] == []


def test_a_joint_target_never_widens_who_reads(w):
    """`both` shared with labs is read by people who do not read kc: refused at add, and dropped from a target made
    before the share from its next read."""
    _session(w, w["alice"], w["kc"])
    target = _joint(w)
    ProjectShare.objects.create(project=w["both"], workspace=w["labs"])
    target.refresh_from_db()
    assert fire(target) == []
    target.delete()
    r = _aim(w["lead"], "both", ["kc"])
    assert r.status_code == 422 and "must already read kc" in r.json()["detail"]


def test_an_included_project_must_be_one_you_may_aim_at(w):
    AgentProject.objects.filter(pk=w["mbw"].pk).update(owner_user=w["editor"])
    assert _aim(w["lead"], "both", ["kc", "mbw"]).status_code == 403
    assert _aim(w["lead"], "both", ["nope"]).status_code == 403
    assert _aim(w["jj"], "both", ["nope"]).status_code == 422
    assert "is the target itself" in _aim(w["lead"], "both", ["both"]).json()["detail"]


def test_a_finished_project_is_not_read(w):
    _session(w, w["alice"], w["kc"])
    target = _joint(w)
    AgentProject.objects.filter(pk=w["kc"].pk).update(status=AgentProject.DONE)
    assert fire(target) == []


# ---- is a project set up for learning ------------------------------------------------------------------------

def _ready(u, handle="kc"):
    return _client(u).get(f"/api/brain/workspaces/connect/projects/{handle}/learning/")


def test_a_project_s_people_see_what_is_read_and_why_the_rest_is_not(w):
    _session(w, w["alice"], w["kc"])
    _session(w, w["quiet"], w["kc"])
    joint = _joint(w)
    r = _ready(w["lead"])
    assert r.status_code == 200, r.content
    got = r.json()
    assert got["learning_reads"] and got["can_manage"]
    assert got["sessions"]["core"] == 2 and got["sessions"]["eligible"] == 1
    assert got["sessions"]["blocked"] == [{"reason": "no_consent", "sessions": 1,
                                           "explanation": "someone in it has not agreed to canopy learning"}]
    assert [(t["id"], t["due"], t["why_not"]) for t in got["targets"]] == [(joint.pk, 1, "")]
    assert {"slug": "project-learning", "name": "Project learning", "enabled": True, "operators": ["ada"]} in got["learners"]
    assert w["quiet"].email not in r.content.decode()


def test_a_reader_sees_it_but_may_not_manage_and_an_outsider_finds_nothing(w):
    assert _ready(w["editor"]).json()["can_manage"] is False
    assert _ready(user("stranger")).status_code == 404
    assert _ready(w["lead"], "nope").status_code == 404


def _name(u, *names, handle="kc"):
    return _client(u).put(f"/api/brain/workspaces/connect/projects/{handle}/learning/names", {"names": list(names)},
                          content_type="application/json")


def test_naming_a_project_finds_its_sessions_as_candidates(w):
    """A new project has no linked session, so nothing to learn from: its lead names it and the judge has work."""
    def titled(who, title):
        s = Session.objects.create(workspace=w["connect"], created_by=who, origin=Session.ORIGIN_WEB, title=title)
        sources.for_session(s)
        return s
    pulse, _ = titled(w["alice"], "KC Pulse metric"), titled(w["alice"], "Quick backcheck of visits")
    titled(w["quiet"], "KC follow-up")                                    # they have not agreed: never looked at
    associate.run_due()
    r = _name(w["lead"], "KC", " Kangaroo  Care ")
    assert r.status_code == 200, r.content
    assert r.json()["names"] == ["kangaroo care", "kc"]
    associate.run_due()
    assert _ready(w["lead"]).json()["sessions"]["candidate"] == 1
    assert [x.source.session_id for x in SourceLink.objects.filter(subject=str(w["kc"].pk))] == [pulse.pk]
    assert _name(w["lead"]).json()["names"] == []
    associate.run_due()
    assert not SourceLink.objects.filter(subject=str(w["kc"].pk)).exists()


def test_who_may_name_a_project_and_what_marks_one(w):
    assert _name(w["editor"], "kc").status_code == 403
    assert _name(user("stranger"), "kc").status_code == 404
    assert _name(w["lead"], "app").status_code == 422
    assert _name(w["jj"], "kc").status_code == 200
