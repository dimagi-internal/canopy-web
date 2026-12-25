"""Busy areas (`apps/pulse/areas.py`): the rule that flags a week, the families MCP tools fold into, and the case that
motivated it — an agent that ran about 25 times a week, then 142 times from four people in one week."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from apps.agents.models import Agent, AgentProject
from apps.brain import registry
from apps.brain.models import BrainCapability, BrainSource, SourceLink
from apps.events import activity
from apps.events.models import Activity
from apps.pulse import areas, weeks
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.brain_world import aim
from tests.fixtures.built_once import built_once

User = get_user_model()

# A Thursday afternoon, three days into its week.
NOW = dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.UTC)
P = [False] * 8


# ---- the rule, on a series alone --------------------------------------------------------------------------------

def _kinds(values, people=None, partial=None):
    n = len(values)
    return [(f.index, f.kind) for f in areas.judge(values, people or [5] * n, partial or [False] * n)]


def test_a_week_far_above_its_last_four_from_several_people_is_a_spike():
    assert _kinds([25, 25, 25, 25, 142, 11], partial=[False] * 5 + [True]) == [(4, areas.SPIKE)]
    [flag] = areas.judge([25, 25, 25, 25, 142], [1, 2, 2, 2, 4], P[:5])
    assert (flag.value, flag.baseline) == (142, 25.0)


def test_a_spike_needs_size_as_well_as_ratio_and_one_power_user_is_enough():
    assert _kinds([2, 2, 2, 2, 20]) == []                                 # tripled, but only 18 more
    assert _kinds([25, 25, 25, 25, 142], people=[1, 1, 1, 1, 1]) == [(4, areas.SPIKE)]   # one power user counts
    assert _kinds([25, 25, 25, 25, 142], people=[1, 1, 1, 1, 0]) == []    # no person behind it: a script
    assert _kinds([60, 60, 60, 60, 100]) == []                            # 40 more, but not twice the baseline


def test_three_rises_in_a_row_adding_up_is_growth_and_a_spike_wins_the_week():
    assert _kinds([10, 10, 10, 10, 20, 30, 45]) == [(6, areas.GROWTH)]
    assert _kinds([10, 10, 10, 10, 20, 40, 80]) == [(6, areas.SPIKE)]      # growth too, but the spike is the news
    assert _kinds([40, 40, 40, 40, 45, 50, 55]) == []                    # rising, but 15 in all is not news


def test_a_drop_is_only_judged_on_a_week_that_is_over():
    assert _kinds([80, 80, 80, 80, 20]) == [(4, areas.DROP)]
    assert _kinds([80, 80, 80, 80, 20], partial=[False] * 4 + [True]) == []
    assert _kinds([20, 20, 20, 20, 5]) == []                              # a quarter, but only 15 fewer


def test_the_first_weeks_are_only_a_baseline():
    assert _kinds([0, 200, 0, 0]) == []


# ---- tool families ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("tool", "family"), [
    ("brain_read", "brain"), ("kb_search", "kb"), ("knowledge_health", "knowledge"),
    ("hcp_getPreference", "preference"), ("mcp__plugin_canopy_canopy-web__brain_emit", "brain"),
    ("list_workspace_apps", "workspace_app"), ("act_workspace_app_task", "workspace_app"),
    ("create_act_as_request", "act_as"), ("get_dynamic_view", "dynamic_view"),
    ("canopy_sessions_get_session", "session"), ("search_sessions", "session"), ("agents_list_turns", "turn"),
    ("patch_task_by_key", "task"), ("list_projects", "project"), ("get_runner_credential_status", "runner"),
    ("list_events", "event"), ("transfer", "transfer"), ("me", "me"),
])
def test_a_tool_is_counted_in_its_family(tool, family):
    assert areas.tool_family(tool) == family


# ---- counted from the fact log -----------------------------------------------------------------------------------

@built_once
def world(db):
    registry.ensure_builtin()
    registry.ensure_learners()
    owner = User.objects.create(username="owner", email="owner@x.org")
    people = [User.objects.create(username=f"p{i}", email=f"p{i}@x.org") for i in range(4)]
    root = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    lab = Workspace.objects.create(slug="acme-lab", display_name="Lab", created_by=owner, parent=root)
    WorkspaceMembership.objects.create(workspace=root, user=owner, role=WorkspaceMembership.OWNER)
    viewer = User.objects.create(username="viewer", email="viewer@x.org")
    WorkspaceMembership.objects.create(workspace=root, user=viewer, role=WorkspaceMembership.VIEWER)
    login = User.objects.create(username="op-login", email="op@x.org")
    WorkspaceMembership.objects.create(workspace=root, user=login, role=WorkspaceMembership.EDITOR)
    op = Agent.objects.create(slug="op", name="Op", owner=owner, workspace=root, user=login)
    data = Agent.objects.create(slug="labsdata", name="Labs data", owner=owner, workspace=lab)
    system = BrainCapability.objects.get(slug="system-learning")
    registry.update(system, by=owner, operators=[op], entry="/canopy:brain-learn", enabled=True)
    system.refresh_from_db()
    return {"owner": owner, "people": people, "root": root, "lab": lab, "viewer": viewer, "data": data, "op": op,
            "system": system}


def _runs(ws, agent, monday: str, n: int, people, *, thread="", failed=0):
    """`n` runs of `agent` on the Tuesday of the week of `monday`, spread over `people`, `failed` of them failing."""
    at = dt.datetime.fromisoformat(monday).replace(hour=10, tzinfo=dt.UTC) + dt.timedelta(days=1)
    meta = {"thread": thread} if thread else {}
    for i in range(n):
        activity.emit(activity.TURN_ENQUEUED, workspace=ws, actor=people[i % len(people)], agent=agent, at=at,
                      meta=meta, actor_kind=Activity.USER)
    for i in range(failed):
        activity.emit(activity.TURN_FINISHED, workspace=ws, actor=people[0], agent=agent, at=at,
                      meta={"status": "failed", **meta})


def _labsdata_history(w):
    """About 25 runs a week from one or two people for six weeks, 142 from four in the last whole week, and 11 so far
    in the current one."""
    for monday in ("2026-10-26", "2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23", "2026-11-30"):
        _runs(w["lab"], w["data"], monday, 25, w["people"][:2])
    _runs(w["lab"], w["data"], "2026-12-07", 142, w["people"], failed=3)
    _runs(w["lab"], w["data"], "2026-12-14", 11, w["people"][:2])


def _busy(w, n: int, viewer=None) -> dict:
    shown = weeks.recent(n, now=NOW)
    counted = areas.count_areas(["acme", "acme-lab"], areas.with_baseline(shown))
    return areas.busy(counted, shown, root_slug="acme", viewer=viewer or w["owner"])


@pytest.mark.django_db
def test_the_labsdata_week_is_flagged_and_says_no_learner_is_aimed_at_it(world):
    _labsdata_history(world)
    out = _busy(world, 6)
    [area] = out["areas"]
    assert (area["kind"], area["key"], area["label"]) == ("agent", "labsdata", "Labs data")
    assert area["href"] == "/w/acme-lab/agents/labsdata" and area["learners"] == []
    assert area["work"] == [25, 25, 25, 25, 142, 11]
    assert area["people"] == [2, 2, 2, 2, 4, 2] and area["failed"][4] == 3
    assert area["flags"] == [{"week": dt.date(2026, 12, 7), "kind": "spike", "value": 142, "baseline": 25.0}]


@pytest.mark.django_db
def test_a_learner_aimed_at_the_agent_is_named(world):
    _labsdata_history(world)
    aim(world["system"], world["root"], agent=world["data"], by=world["owner"])
    [area] = _busy(world, 3)["areas"]
    assert area["learners"] == ["system-learning"]


@pytest.mark.django_db
def test_a_project_is_busy_through_the_sessions_tied_to_it_and_a_tool_family_through_its_calls(world):
    project = AgentProject.objects.create(agent=world["op"], ext_id="P1", name="Supply", handle="supply",
                                          workspace=world["root"])
    tied = BrainSource.objects.create(kind=BrainSource.SESSION, ref="11111111-1111-1111-1111-111111111111",
                                      workspace=world["root"])
    loose = BrainSource.objects.create(kind=BrainSource.SESSION, ref="22222222-2222-2222-2222-222222222222",
                                       workspace=world["root"])
    SourceLink.objects.create(source=tied, subject=str(project.pk), how=SourceLink.SIGNALS, tier=SourceLink.ADJACENT)
    SourceLink.objects.create(source=loose, subject=str(project.pk), how=SourceLink.JUDGED, tier=SourceLink.CANDIDATE)
    for monday in ("2026-11-09", "2026-11-16", "2026-11-23", "2026-11-30"):
        _runs(world["root"], world["op"], monday, 2, world["people"], thread=f"session:{tied.ref}")
    _runs(world["root"], world["op"], "2026-12-07", 40, world["people"], thread=f"session:{tied.ref}")
    _runs(world["root"], world["op"], "2026-12-07", 40, world["people"], thread=f"session:{loose.ref}")
    at = dt.datetime(2026, 12, 8, 9, tzinfo=dt.UTC)
    for i in range(36):
        activity.emit(activity.MCP_CALL, workspace="acme", actor=world["people"][i % 3], at=at,
                      meta={"tool": "kb_search" if i % 2 else "kb_read", "ok": i != 0})
    found = {(a["kind"], a["key"]): a for a in
             _busy(world, 2)["areas"]}
    supply = found[("project", str(project.pk))]
    assert supply["work"] == [40, 0] and supply["href"] == "/w/acme/projects/supply" and supply["learners"] == []
    kb = found[("tool", "kb")]
    assert kb["work"] == [36, 0] and kb["people"] == [3, 0] and kb["failed"] == [1, 0] and kb["learners"] is None
    assert ("agent", "op") in found                                       # 80 runs against a baseline of 2
    AgentProject.objects.filter(pk=project.pk).update(visibility=AgentProject.PERSONAL)
    hidden = {(a["kind"], a["key"]) for a in _busy(world, 2)["areas"]}
    assert ("project", str(project.pk)) not in hidden and ("tool", "kb") in hidden   # not theirs to read


@pytest.mark.django_db
def test_busy_areas_come_with_the_platform_lens_only(world):
    _labsdata_history(world)

    def get(user):
        c = Client()
        c.force_login(user)
        return c.get("/api/w/acme/workspaces/acme/pulse?weeks=4").json()

    assert get(world["viewer"])["areas"] is None
    body = get(world["owner"])["areas"]
    assert body["baseline_weeks"] == areas.BASELINE_WEEKS and body["min_people"] == areas.MIN_PEOPLE
    assert len(body["areas"][0]["work"]) == 4


@pytest.mark.django_db
def test_counting_areas_costs_the_same_queries_however_many_weeks(world):
    _labsdata_history(world)

    def queries(n):
        with CaptureQueriesContext(connection) as ctx:
            _busy(world, n)
        return len(ctx.captured_queries)

    assert queries(2) == queries(8) <= 8
