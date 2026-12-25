"""Brain by level (`GET /api/w/<ws>/brain/levels`, `apps/brain/levels.py`).

dimagi → {connect, labs}. System learning is on with a target at dimagi and has read sessions of three people; project
learning is aimed at one project whose outputs nobody decided; the per-person learners are dark and teams have none.
Each level answers whether anything learns there, in words when nothing does; only learning's managers ask, and a
sub-workspace's owner sees only their subtree."""
from __future__ import annotations

import datetime as dt

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent, AgentProject
from apps.brain import facts, levels, registry, sources
from apps.brain.models import BrainCapability, BrainOutput, BrainRun, BrainRunRead, LearningConsent
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.workspaces.models import Workspace
from apps.workspaces.models import WorkspaceMembership as M
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.brain_world import aim, member, reads, user
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


def _finding(cap, ws, title, *, agent=None, repo=None, status="open", age_days=0, kind="finding", subject_type="system",
             subject=None):
    body = {"fix_belongs": {k: v for k, v in (("agent", agent), ("repo", repo)) if v is not None}}
    out = BrainOutput.objects.create(capability=cap, kind=kind, workspace_id=ws, subject_type=subject_type,
                                     subject=subject or ws, title=title, body=body, status=status,
                                     status_at=timezone.now() if status != "open" else None)
    if age_days:
        BrainOutput.objects.filter(pk=out.pk).update(created_at=timezone.now() - dt.timedelta(days=age_days))
        out.refresh_from_db()
    return out


@built_once
def w():
    registry.ensure_builtin()
    registry.ensure_learners()
    jj, md, mem, p4, out = user("jj"), user("md"), user("mem"), user("p4"), user("out")
    dimagi = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj, parent=dimagi)
    labs = Workspace.objects.create(slug="labs", display_name="Labs", created_by=jj, parent=dimagi)
    reads(dimagi)
    member(jj, dimagi, M.OWNER)
    member(md, connect, M.OWNER)
    member(md, dimagi)
    member(mem, connect)
    member(p4, labs)
    member(out, labs)
    for u in (jj, md, mem, p4):
        LearningConsent.objects.create(user=u, classes=["system", "project"])
    login = user("ada_login")
    member(login, dimagi)
    ada = Agent.objects.create(slug="ada", name="Ada", owner=jj, workspace=dimagi, user=login)
    Agent.objects.create(slug="hal", name="Hal", owner=jj, workspace=connect)
    system = BrainCapability.objects.get(slug="system-learning")
    registry.update(system, by=jj, operators=[ada], entry="/canopy:brain-learn", enabled=True)
    project_cap = BrainCapability.objects.get(slug="project-learning")
    registry.update(project_cap, by=jj, operators=[ada], entry="/canopy:brain-learn", enabled=True)
    system.refresh_from_db()
    project_cap.refresh_from_db()
    target = aim(system, dimagi, by=jj)
    supply = AgentProject.objects.create(agent=ada, ext_id="P1", name="Supply", handle="supply", workspace=connect)
    AgentProject.objects.create(agent=ada, ext_id="P2", name="Ledger", handle="ledger", workspace=connect)
    aim(project_cap, connect, project=supply, by=jj)

    run = BrainRun.objects.create(capability=system, subject_type="system", subject="dimagi", scope="dimagi",
                                  purpose="improve", state=BrainRun.DONE, finished_at=timezone.now(), target=target)
    for ws, by, others in ((connect, mem, (md,)), (labs, p4, ()), (dimagi, jj, ())):
        s = Session.objects.create(workspace=ws, created_by=by, origin=Session.ORIGIN_WEB, title="work")
        for o in others:
            SessionParticipant.objects.create(session=s, user=o)
        BrainRunRead.objects.create(run=run, source=sources.for_session(s), received=True)

    f_ada = _finding(system, "dimagi", "ada lost a token", agent="Ada", repo="Canopy-Web", age_days=30)
    f_none = _finding(system, "dimagi", "a tool misfired", agent="", repo="dimagi-internal/canopy")
    f_odd = _finding(system, "dimagi", "two places", agent="ada", repo="canopy (dispatch) and ada", status="done")
    facts.decided(f_odd, by=jj, status="done")
    facts.done(f_odd, by=jj)
    for n in range(2):
        _finding(project_cap, "connect", f"task {n}", kind="task", subject_type="project", subject=str(supply.pk))
    return {"jj": jj, "md": md, "mem": mem, "out": out, "system": system, "labs": labs, "supply": supply,
            "f_ada": f_ada, "f_none": f_none, "f_odd": f_odd}


def _levels(u, ws="dimagi", **query):
    return _client(u).get(f"/api/w/{ws}/brain/levels", query)


def _level(body, name):
    return {r["key"]: r for r in next(lv for lv in body["levels"] if lv["level"] == name)["rows"]}


def test_every_level_answers_in_order(w):
    body = _levels(w["jj"]).json()
    assert [lv["level"] for lv in body["levels"]] == ["system", "workspace", "project", "agent", "app", "person",
                                                       "team"]
    assert body["workspaces"] == ["connect", "dimagi", "labs"] and body["small"] == 3 and body["stale_days"] == 21


def test_system_level_counts_coverage_output_and_loop(w):
    rows = _level(_levels(w["jj"]).json(), "system")
    learning = rows["system-learning"]
    assert learning["learning"] and learning["gap"] == ""
    assert learning["learners"][0]["operators"] == ["ada"] and learning["learners"][0]["target_operators"] == ["ada"]
    cov = learning["coverage"]
    assert cov["sessions_read"] == 3 and cov["people"] == 4 and cov["consent_class"] == "system"
    assert cov["consented"] == 4
    assert cov["effective_people"] == 4.0
    assert learning["output"] == {"raised": 2, "by_kind": {"finding": 3}}
    loop = learning["loop"]
    assert (loop["total"], loop["open"], loop["open_stale"], loop["decided"], loop["done"]) == (3, 2, 1, 1, 1)
    assert loop["median_days_to_fix"] == 0.0 and loop["ever_decided"]
    assert learning["quality"]["audit_precision"] is None
    patterns = rows["system-patterns"]
    assert not patterns["learning"] and patterns["gap"] == levels.GAP_OFF
    assert patterns["output"] is None and patterns["loop"] is None and patterns["coverage"]["sessions_read"] is None


def test_workspace_level_says_when_learning_reads_is_off(w):
    reads(w["labs"], False)
    rows = _level(_levels(w["jj"]).json(), "workspace")
    assert rows["dimagi"]["learning"] and rows["connect"]["learning"]
    assert rows["connect"]["coverage"]["sessions_read"] == 1
    assert rows["connect"]["note"].startswith("Read by the target at dimagi")
    assert rows["labs"]["gap"] == levels.GAP_READS_OFF and rows["labs"]["coverage"]["sessions_read"] is None
    # A workspace's people count below 3 is null, never a 1 or a 2.
    assert rows["connect"]["coverage"]["people"] is None and rows["connect"]["coverage"]["consented"] == 3


def test_workspace_level_says_when_no_target_is_aimed(w):
    w["system"].targets.all().delete()
    rows = _level(_levels(w["jj"]).json(), "workspace")
    assert {r["gap"] for r in rows.values()} == {levels.GAP_NO_TARGET}
    assert _level(_levels(w["jj"]).json(), "system")["system-learning"]["gap"] == levels.GAP_NO_TARGET


def test_project_level_names_outputs_nobody_decided_and_unaimed_projects(w):
    rows = _level(_levels(w["jj"]).json(), "project")
    supply = rows["project-learning:connect/supply"]
    assert supply["learning"] and supply["output"]["by_kind"] == {"task": 2}
    assert not supply["loop"]["ever_decided"] and supply["note"] == "Nobody has decided any of its 2 outputs"
    assert rows["project-link-judge"]["gap"] == levels.GAP_OFF
    assert rows["unaimed"]["gap"] == levels.GAP_NO_PROJECT_LEARNER and rows["unaimed"]["note"] == "ledger"


def test_agent_level_groups_system_findings_by_who_the_fix_belongs_to(w):
    rows = _level(_levels(w["jj"]).json(), "agent")
    assert rows["ada"]["loop"]["total"] == 2 and rows["ada"]["loop"]["done"] == 1
    assert rows["ada"]["loop"]["median_days_to_fix"] == 0.0
    assert rows[levels.NONE_NAMED]["loop"]["total"] == 1
    assert rows["hal"]["gap"] == levels.GAP_NOT_NAMED and rows["hal"]["loop"] is None


def test_app_level_folds_obvious_repo_variants_and_leaves_odd_ones_as_other(w):
    rows = _level(_levels(w["jj"]).json(), "app")
    assert set(rows) == {"canopy-web", "canopy", levels.OTHER}


@pytest.mark.parametrize(("raw", "folded"), [
    ("canopy-web", "canopy-web"), ("Canopy-Web ", "canopy-web"), ("dimagi-internal/canopy-web", "canopy-web"),
    ("https://github.com/dimagi/canopy.git", "canopy"), ("canopy (agent Google identity / gdrive tooling)", "canopy"),
    ("eva (and canopy-salesforce)", levels.OTHER), ("canopy-web (runner) / canopy", levels.OTHER),
    ("otto (bin/hub-ship) / connect-hub", levels.OTHER), ("canopy (dispatch) and ada", levels.OTHER),
    ("connect/connect-invoicing (project skills; build)", levels.OTHER), ("", levels.NONE_NAMED),
    (None, levels.NONE_NAMED), (3, levels.NONE_NAMED),
])
def test_repo_names_fold_conservatively(raw, folded):
    assert levels.repo_of(raw) == folded


def test_person_and_team_levels_say_why_nothing_learns(w):
    body = _levels(w["jj"]).json()
    person = _level(body, "person")
    assert person["coaching"]["gap"] == levels.GAP_OFF and person["agent-memory"]["gap"] == levels.GAP_OFF
    assert person["coaching"]["coverage"]["consent_class"] == "individual"
    assert person["coaching"]["coverage"]["consented"] is None              # nobody agreed: fewer than 3 is null
    assert _level(body, "team")["team-learning"]["gap"] == levels.GAP_OFF       # registered dark, like coaching
    assert not next(lv for lv in body["levels"] if lv["level"] == "team")["learning"]


def test_the_team_level_is_a_project_s_team_learner_and_not_a_project_row(w):
    team = BrainCapability.objects.get(slug="team-learning")
    ada = Agent.objects.get(slug="ada")
    registry.update(team, by=w["jj"], operators=[ada], entry="/canopy:brain-learn", enabled=True)
    team.refresh_from_db()
    assert _level(_levels(w["jj"]).json(), "team")["team-learning"]["gap"] == levels.GAP_NO_TARGET
    aim(team, Workspace.objects.get(slug="connect"), project=w["supply"], by=w["jj"])
    _finding(team, "connect", "handoffs wait a day", kind="pattern", subject_type="project", subject=str(w["supply"].pk))
    body = _levels(w["jj"]).json()
    rows = _level(body, "team")
    assert set(rows) == {"team-learning:connect/supply"}
    row = rows["team-learning:connect/supply"]
    assert row["learning"] and row["output"]["by_kind"] == {"pattern": 1}
    assert not any(k.startswith("team-learning") for k in _level(body, "project"))


def test_a_person_target_turns_the_person_level_on(w):
    coaching = BrainCapability.objects.get(slug="coaching")
    ada = Agent.objects.get(slug="ada")
    registry.update(coaching, by=w["jj"], operators=[ada], entry="/canopy:brain-learn", enabled=True)
    coaching.refresh_from_db()
    assert _level(_levels(w["jj"]).json(), "person")["coaching"]["gap"] == levels.GAP_NO_TARGET
    LearningConsent.objects.filter(user=w["jj"]).update(classes=["system", "project", "individual"])
    aim(coaching, Workspace.objects.get(slug="dimagi"), person=w["jj"], by=w["jj"])
    row = _level(_levels(w["jj"]).json(), "person")["coaching"]
    assert row["learning"] and "1 person" in row["note"]


def test_an_agent_target_s_findings_are_that_agent_s(w):
    hal = Agent.objects.get(slug="hal")
    aim(w["system"], Workspace.objects.get(slug="dimagi"), agent=hal, by=w["jj"])
    _finding(w["system"], "dimagi", "hal waits on CI", subject_type="agent", subject=str(hal.pk))
    rows = _level(_levels(w["jj"]).json(), "agent")
    assert rows["hal"]["output"]["raised"] == 1


def test_only_learning_managers_ask_and_a_sub_owner_sees_their_subtree(w):
    assert _levels(w["mem"], "connect").status_code == 403                  # a member, not a manager
    assert _levels(w["out"], "dimagi").status_code in (403, 404)            # not a member of the root at all
    assert _levels(w["md"], "dimagi").status_code == 403                    # an editor of the parent
    body = _levels(w["md"], "connect").json()
    assert body["workspaces"] == ["connect"]
    assert set(_level(body, "workspace")) == {"connect"}
    # dimagi's system findings are not theirs to read: nothing of them is counted.
    assert not any(r["loop"] for r in _level(body, "agent").values())
    assert _level(body, "system")["system-learning"]["gap"] == levels.GAP_NO_TARGET


def test_the_window_bounds_what_counts_as_raised(w):
    rows = _level(_levels(w["jj"], days=7).json(), "system")
    assert rows["system-learning"]["output"]["raised"] == 2


def test_queries_do_not_grow_with_workspaces_or_agents(w):
    def count():
        with CaptureQueriesContext(connection) as ctx:
            assert _levels(w["jj"]).status_code == 200
        return len(ctx.captured_queries)

    before = count()
    root = Workspace.objects.get(slug="dimagi")
    for n in range(4):
        ws = Workspace.objects.create(slug=f"extra{n}", display_name=f"Extra {n}", created_by=w["jj"], parent=root)
        Agent.objects.create(slug=f"bot{n}", name=f"Bot {n}", owner=w["jj"], workspace=ws)
        _finding(w["system"], ws.slug, f"extra {n}", agent=f"bot{n}", repo=f"repo{n}")
        member(user(f"extra_person{n}"), ws)
    assert count() == before
