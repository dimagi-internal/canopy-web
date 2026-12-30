"""A learning group: several projects learned from together, to find what spans them, and nothing more. What it finds is
read only by people who read every project it has held, and each project's own learning is untouched. Also the one read
that tells a project's people whether it is set up for learning (`api_project.project_learning`)."""
from __future__ import annotations

import pytest

from apps.agents.models import Agent, AgentProject
from apps.brain import associate, context, emit, groups, outputs, reading, registry, sources, state
from apps.brain.models import (
    BrainCapability,
    BrainOutput,
    BrainRun,
    BrainTarget,
    LearningConsent,
    LearningGroup,
    LearningGroupMember,
    SourceLink,
)
from apps.canopy_sessions.models import Session
from apps.events.models import SettingChange
from apps.harness.models import AgentSchedule
from apps.workspaces.models import Workspace
from apps.workspaces.models import WorkspaceMembership as M
from tests.fixtures.brain_world import fire, member, reads, said, user
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
GROUPS = "/api/brain/workspaces/connect/groups/"


def _project(w, handle, n, **kw):
    return AgentProject.objects.create(agent=w["ada"], ext_id=f"P{n}", name=handle, handle=handle,
                                       workspace=w["connect"], status=AgentProject.ACTIVE, **kw)


def _session(w, who, *projects):
    s = said(Session.objects.create(workspace=w["connect"], created_by=who, origin=Session.ORIGIN_WEB, title="t"), who)
    for p in projects:
        associate.put(sources.for_session(s), p, how="dispatched", tier="core")
    return s


@built_once
def w():
    registry.ensure_builtin()
    jj, lead, other, editor, alice, quiet = (user(n) for n in ("jj", "lead", "other", "editor", "alice", "quiet"))
    dimagi = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj, parent=dimagi)
    member(jj, dimagi, M.OWNER)
    for u in (lead, other, editor, alice, quiet):
        member(u, connect)
    LearningConsent.objects.create(user=alice, classes=["project"])
    reads(dimagi)
    ada = Agent.objects.create(slug="ada", name="Ada", owner=jj, workspace=connect)
    registry.ensure_learners()
    for slug in ("project-learning", "project-link-judge"):
        registry.update(BrainCapability.objects.get(slug=slug), by=jj, enabled=True, operators=[ada],
                        entry="/canopy:brain-learn")
    out = {"jj": jj, "lead": lead, "other": other, "editor": editor, "alice": alice, "quiet": quiet, "connect": connect,
           "ada": ada}
    out["kc"], out["mbw"] = _project(out, "kc", 1, owner_user=lead), _project(out, "mbw", 2, owner_user=other)
    return out


def _make(u, *projects, name="KC and MBW", **kw):
    return _client(u).post(GROUPS, {"name": name, "projects": list(projects), **kw}, content_type="application/json")


def _aim(u, learner="project-learning", **where):
    return _client(u).post("/api/w/connect/brain/targets", {"learner": learner, **where}, content_type="application/json")


def _patch(u, **body):
    return _client(u).patch(f"{GROUPS}kc-and-mbw/", body, content_type="application/json")


def _grouped(w) -> BrainTarget:
    assert _make(w["jj"], "kc", "mbw", about="Labs tooling").status_code == 200
    r = _aim(w["lead"], group="kc-and-mbw")
    assert r.status_code == 200, r.content
    assert (r.json()["group"], r.json()["project"], r.json()["label"]) == ("kc-and-mbw", "", "connect/kc-and-mbw")
    return BrainTarget.objects.get(pk=r.json()["id"])


# ---- what its runs read and write ----------------------------------------------------------------------------

def test_a_group_s_run_reads_every_project_once_and_is_told_what_to_look_for(w):
    kc, mbw = _session(w, w["alice"], w["kc"]), _session(w, w["alice"], w["mbw"])
    shared = _session(w, w["alice"], w["kc"], w["mbw"])
    _session(w, w["alice"])                                               # tied to nothing: never read
    _session(w, w["quiet"], w["kc"])                                      # they have not agreed: never read
    [run] = fire(_grouped(w))
    assert run.subject_type == "group" and run.scope == "connect"
    tied = {s.session_id: reading.tied_to(run, s) for s in reading.candidates(run)}
    assert tied == {kc.pk: ["kc"], mbw.pk: ["mbw"], shared.pk: ["kc", "mbw"]}
    target = context.document(run)["target"]
    assert target["kind"] == "group" and target["project"] == ""
    assert target["group"] == {"handle": "kc-and-mbw", "name": "KC and MBW", "about": "Labs tooling",
                               "projects": ["kc", "mbw"]}
    words = "\n".join(context.prompt_lines(run))
    assert "the learning group kc-and-mbw" in words and "kc, mbw together" in words and "Labs tooling" in words


def test_each_project_still_runs_on_its_own(w):
    kc = _session(w, w["alice"], w["kc"])
    _session(w, w["alice"], w["mbw"])
    _grouped(w)
    alone = BrainTarget.objects.get(pk=_aim(w["lead"], project="kc").json()["id"])
    [run] = fire(alone)
    assert [s.session_id for s in reading.candidates(run)] == [kc.pk]
    assert context.document(run)["target"]["group"] is None


def _read(run):
    page = reading.read_next(run)
    return {tuple(s["projects"]): s["source"] for s in page["sources"]}


def test_what_it_finds_rests_on_two_projects(w):
    _session(w, w["alice"], w["kc"])
    _session(w, w["alice"], w["mbw"])
    [run] = fire(_grouped(w))
    by = _read(run)
    with pytest.raises(emit.EmitRefusedError, match="two or more"):
        emit.emit(run, kind="idea", title="t", body={}, source_ids=[by[("kc",)]])
    with pytest.raises(emit.EmitRefusedError, match="takes no update_draft"):
        emit.emit(run, kind="update_draft", title="t", body={}, source_ids=list(by.values()))
    out = emit.emit(run, kind="idea", title="t", body={}, source_ids=list(by.values()), key="k")
    assert (out.subject_type, out.workspace_id) == ("group", "connect")
    # One project's new sighting of a finding already held folds into it.
    assert emit.emit(run, kind="idea", title="t", body={}, source_ids=[by[("kc",)]], key="k").folded


def test_with_fewer_than_two_projects_to_read_it_does_not_run(w):
    _session(w, w["alice"], w["kc"])
    target = _grouped(w)
    AgentProject.objects.filter(pk=w["mbw"].pk).update(status=AgentProject.DONE)
    assert fire(target) == []
    r = _client(w["lead"]).post(f"/api/w/connect/brain/targets/{target.pk}/runs")
    assert r.status_code == 422 and "fewer than 2 active projects" in r.json()["detail"]
    [got] = _client(w["lead"]).get(GROUPS).json()
    assert [p["read"] for p in got["projects"]] == [False, False]


# ---- who reads it --------------------------------------------------------------------------------------------

def _found(w) -> BrainOutput:
    _session(w, w["alice"], w["kc"], w["mbw"])
    [run] = fire(_grouped(w))
    return emit.emit(run, kind="idea", title="spans both", body={}, source_ids=list(_read(run).values()))


def _sees(u, out) -> bool:
    return outputs.visible_to(u).filter(pk=out.pk).exists()


def test_its_findings_are_read_by_those_who_read_every_project(w):
    out = _found(w)
    assert _sees(w["editor"], out) and not _sees(user("stranger"), out)
    rows = _client(w["editor"]).get("/api/w/connect/brain/outputs/").json()
    assert [(o["id"], o["subject_type"], o["may_set_status"]) for o in rows] == [(out.pk, "group", True)]
    AgentProject.objects.filter(pk=w["mbw"].pk).update(visibility=AgentProject.PERSONAL)
    assert not _sees(w["editor"], out) and _sees(w["other"], out)
    assert _client(w["editor"]).get(GROUPS).json() == []


def test_a_project_taken_out_or_deleted_still_bounds_what_was_found(w):
    out = _found(w)
    third = _project(w, "third", 3, owner_user=w["lead"])
    assert _patch(w["lead"], projects=["kc", "third"]).status_code == 200
    assert [p.handle for p in groups.current(LearningGroup.objects.get())] == ["kc", "third"]
    AgentProject.objects.filter(pk=w["mbw"].pk).update(visibility=AgentProject.PERSONAL)
    assert not _sees(w["editor"], out)
    AgentProject.objects.filter(pk=w["mbw"].pk).update(visibility=AgentProject.WORKSPACE)
    assert _sees(w["editor"], out)
    LearningGroupMember.objects.filter(project=third).update(project=None)           # what deleting a project leaves
    assert not _sees(w["editor"], out) and not _sees(w["jj"], out)
    assert _patch(w["jj"], projects=["kc", "mbw"]).status_code == 200                # its managers can still put it right


def test_a_run_is_named_by_its_group(w):
    _found(w)
    [row] = state.run_page(w["jj"], {"connect"})["runs"]
    assert row["subject"] == "kc-and-mbw" and row["context"]["target"]["group"]["projects"] == ["kc", "mbw"]


# ---- who changes it ------------------------------------------------------------------------------------------

def test_a_project_is_grouped_by_someone_who_may_aim_at_it(w):
    assert _make(w["lead"], "kc", "mbw").status_code == 403                # leads kc, not mbw
    assert _make(w["editor"], "kc", "mbw").status_code == 403
    assert _make(user("stranger"), "kc", "mbw").status_code == 404
    assert "2 to 20" in _make(w["jj"], "kc").json()["detail"]
    assert _make(w["jj"], "kc", "nope").status_code == 422
    assert _make(w["jj"], "kc", "mbw").status_code == 200
    assert _make(w["jj"], "kc", "mbw").status_code == 422                  # the handle is taken
    assert SettingChange.objects.filter(summary__contains="made the learning group connect/kc-and-mbw").count() == 1


def test_the_lead_of_any_project_in_it_runs_and_changes_it(w):
    target = _grouped(w)                                                   # aimed by kc's lead
    _session(w, w["alice"], w["kc"], w["mbw"])
    assert _client(w["editor"]).post(f"/api/w/connect/brain/targets/{target.pk}/runs").status_code == 403
    assert _client(w["other"]).post(f"/api/w/connect/brain/targets/{target.pk}/runs").status_code == 200
    _project(w, "third", 3)
    assert _patch(w["other"], about="Photos").json()["about"] == "Photos"
    assert _patch(w["other"], projects=["kc", "mbw", "third"]).status_code == 403
    assert _patch(w["editor"], about="x").status_code == 403
    [got] = _client(w["editor"]).get(GROUPS).json()
    assert got["can_manage"] is False and [t["id"] for t in got["targets"]] == [target.pk]


def test_what_may_be_aimed_at_a_group(w):
    _grouped(w)
    assert "takes no learning group" in _aim(w["jj"], learner="project-link-judge", group="kc-and-mbw").json()["detail"]
    assert "aim it at one thing" in _aim(w["jj"], group="kc-and-mbw", project="kc").json()["detail"]
    assert "already aimed" in _aim(w["jj"], group="kc-and-mbw").json()["detail"]
    assert _aim(w["jj"], group="nope").status_code == 422
    assert _aim(w["editor"], group="kc-and-mbw").status_code == 403
    assert _aim(w["jj"], project="kc", includes=["mbw"]).status_code == 422             # what a group replaced


def test_deleting_it_takes_its_targets_and_findings_and_leaves_the_projects(w):
    out = _found(w)
    schedule = BrainTarget.objects.get().schedule_id
    assert _client(w["editor"]).delete(f"{GROUPS}kc-and-mbw/").status_code == 403
    assert _client(w["lead"]).delete(f"{GROUPS}kc-and-mbw/").status_code == 204
    out.refresh_from_db()
    assert (out.state, out.title, out.body) == (BrainOutput.WITHDRAWN, "", {})
    assert not BrainTarget.objects.exists() and not AgentSchedule.objects.filter(pk=schedule).exists()
    assert AgentProject.objects.filter(status=AgentProject.ACTIVE).count() == 2


# ---- is a project set up for learning ------------------------------------------------------------------------

def _ready(u, handle="kc"):
    return _client(u).get(f"/api/brain/workspaces/connect/projects/{handle}/learning/")


def test_a_project_s_people_see_what_is_read_and_why_the_rest_is_not(w):
    _session(w, w["alice"], w["kc"])
    _session(w, w["quiet"], w["kc"])
    joint = _grouped(w)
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
    quiet = titled(w["quiet"], "KC follow-up")                            # they have not agreed: linked, never judged
    associate.run_due()
    r = _name(w["lead"], "KC", " Kangaroo  Care ")
    assert r.status_code == 200, r.content
    assert r.json()["names"] == ["kangaroo care", "kc"]
    associate.run_due()
    assert _ready(w["lead"]).json()["sessions"]["candidate"] == 2
    assert {x.source.session_id for x in SourceLink.objects.filter(subject=str(w["kc"].pk))} == {pulse.pk, quiet.pk}
    judge = BrainCapability.objects.get(slug="project-link-judge")
    judged = reading.eligible_for(BrainRun(capability=judge, subject_type="project", subject=str(w["kc"].pk),
                                           purpose=reading.JUDGE))
    assert set(judged.values_list("session_id", flat=True)) == {pulse.pk}   # the judge is a learning run: consent
    assert _name(w["lead"]).json()["names"] == []
    associate.run_due()
    assert not SourceLink.objects.filter(subject=str(w["kc"].pk)).exists()


def test_who_may_name_a_project_and_what_marks_one(w):
    assert _name(w["editor"], "kc").status_code == 403
    assert _name(user("stranger"), "kc").status_code == 404
    assert _name(w["lead"], "app").status_code == 422
    assert _name(w["jj"], "kc").status_code == 200


def test_a_reader_who_may_not_manage_is_not_told_why_sessions_are_not_read(w):
    _session(w, w["alice"], w["kc"])
    _session(w, w["quiet"], w["kc"])
    got = _ready(w["editor"]).json()
    assert got["can_manage"] is False and got["sessions"]["core"] == 2 and got["sessions"]["blocked"] == []


def test_deleting_it_leaves_no_words_in_a_finding_s_judgment(w):
    out = _found(w)
    BrainOutput.objects.filter(pk=out.pk).update(judgment={"basis": "alice said so"})
    assert _client(w["lead"]).delete(f"{GROUPS}kc-and-mbw/").status_code == 204
    out.refresh_from_db()
    assert (out.state, out.judgment) == (BrainOutput.WITHDRAWN, {})


def test_whoever_runs_a_group_s_target_may_have_a_run_read_again(w):
    target = _grouped(w)
    _session(w, w["alice"], w["kc"], w["mbw"])
    [run] = fire(target)
    url = f"/api/w/connect/brain/runs/{run.pk}/reread"
    assert _client(w["editor"]).post(url, {}, content_type="application/json").status_code == 403
    assert _client(w["other"]).post(url, {}, content_type="application/json").status_code == 200
