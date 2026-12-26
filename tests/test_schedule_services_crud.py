"""Request-free schedule service layer — auth resolution + CRUD, shared by the
REST routes and the MCP tools."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness import schedule_services as ss
from apps.harness import schedule_turns
from apps.harness.models import AgentSchedule, Turn
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import jj_signs_up
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

owner = built_once(jj_signs_up)


@built_once
def ws(owner):
    w = Workspace.objects.create(
        slug="dimagi", display_name="Dimagi", created_by=owner, access_request_domains=[]
    )
    wsvc.ensure_member(w, owner, WorkspaceMembership.OWNER)
    return w


@built_once
def agent(ws):
    return Agent.objects.create(slug="eva", name="Eva", workspace=ws)


def test_resolve_agent_for_member(owner, agent):
    assert ss._resolve_agent(owner, "eva").slug == "eva"


def test_resolve_agent_missing_raises_not_found(owner, ws):
    with pytest.raises(ss.ScheduleNotFound):
        ss._resolve_agent(owner, "nope")


def test_resolve_agent_non_member_raises_not_found(agent):
    """A non-member gets ScheduleNotFound — the same as a missing agent, so
    tenancy never leaks existence."""
    outsider = User.objects.create_user("mallory", "mallory@evil.com", "pw")
    with pytest.raises(ss.ScheduleNotFound):
        ss._resolve_agent(outsider, "eva")


def test_resolve_agent_wrong_tenant_pin_raises_not_found(owner, agent):
    """The workspace_slug pin (the REST tenant-URL) must match the agent's."""
    with pytest.raises(ss.ScheduleNotFound):
        ss._resolve_agent(owner, "eva", workspace_slug="some-other-ws")


def test_resolve_schedule_wrong_agent_raises_not_found(owner, agent, ws):
    other = Agent.objects.create(slug="echo", name="Echo", workspace=ws)
    sched = AgentSchedule.objects.create(
        agent=other, name="s", prompt="p", cron="0 9 * * 5", timezone="UTC"
    )
    with pytest.raises(ss.ScheduleNotFound):
        ss._resolve_schedule(owner, "eva", sched.id)


def _fields(**over):
    f = dict(
        name="Goal review", prompt="/eva:goal-review", cron="0 9 1 * *",
        timezone="America/New_York", enabled=True, routing="prefer_local",
        grace_minutes=120, notify=["inbox"],
    )
    f.update(over)
    return f


def test_create_and_list(owner, agent):
    s = ss.create_schedule(owner, "eva", _fields())
    assert s.name == "Goal review"
    assert [x.id for x in ss.list_schedules(owner, "eva")] == [s.id]


def test_create_duplicate_name_raises(owner, agent):
    ss.create_schedule(owner, "eva", _fields())
    with pytest.raises(ss.DuplicateScheduleName) as exc:
        ss.create_schedule(owner, "eva", _fields(prompt="different"))
    assert exc.value.name == "Goal review"


def test_update_applies_only_supplied_fields(owner, agent):
    s = ss.create_schedule(owner, "eva", _fields())
    out = ss.update_schedule(owner, "eva", s.id, {"enabled": False})
    assert out.enabled is False
    assert out.cron == "0 9 1 * *"  # untouched


@pytest.mark.parametrize("change", [{"cron": "* * * * *"}, {"timezone": "Asia/Kolkata"}, {"enabled": True}])
def test_new_times_or_switching_on_never_owe_a_slot_already_past(owner, agent, change):
    was = {"enabled": False} if "enabled" in change else {}
    s = ss.create_schedule(owner, "eva", {"name": "S", "prompt": "x", "cron": "0 9 * * *", **was})
    AgentSchedule.objects.filter(pk=s.pk).update(last_slot=dt.datetime(2026, 1, 1, tzinfo=dt.UTC))
    before = timezone.now()
    out = ss.update_schedule(owner, "eva", s.id, change)
    assert schedule_turns.fire_after_of(out) >= before


def test_a_change_that_moves_no_times_keeps_what_is_owed(owner, agent):
    s = ss.create_schedule(owner, "eva", {"name": "S", "prompt": "x", "cron": "0 9 * * *"})
    owed = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    AgentSchedule.objects.filter(pk=s.pk).update(last_slot=owed)
    out = ss.update_schedule(owner, "eva", s.id, {"prompt": "y", "cron": "0 9 * * *", "enabled": True})
    assert schedule_turns.fire_after_of(out) == owed


def test_serialize_shape(owner, agent):
    s = ss.create_schedule(owner, "eva", _fields())
    d = ss.serialize_schedule(s)
    assert d["agent_slug"] == "eva"
    assert d["fire_after"] == s.created_at  # last_slot is None -> created_at
    assert len(d["next_runs"]) == 3
    assert d["last_status"] == ""


def test_delete_supersedes_open_turns_then_removes(owner, agent):
    """The wedge regression: an executing occurrence must be retired BEFORE the
    row is deleted, or it holds one_executing_turn_per_agent forever."""
    s = ss.create_schedule(owner, "eva", _fields())
    turn, _ = schedule_turns.fire_schedule(s, dt.datetime(2026, 7, 17, 13, tzinfo=dt.UTC))
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)

    ss.delete_schedule(owner, "eva", s.id)

    turn.refresh_from_db()
    assert turn.status == Turn.MISSED  # retired, not stranded
    assert not AgentSchedule.objects.filter(pk=s.id).exists()
    # Proof it is unwedged: a new executing turn for the agent is insertable.
    Turn.objects.create(
        agent=agent, origin=Turn.ORIGIN_API, idempotency_key="b1", status=Turn.RUNNING
    )


def test_run_now_enqueues_manual_turn(owner, agent):
    s = ss.create_schedule(owner, "eva", _fields())
    ss.run_schedule_now(owner, "eva", s.id)
    assert Turn.objects.filter(origin=Turn.ORIGIN_CANOPY_SCHEDULER).count() == 1


def test_preview_cron_returns_three(owner, agent):
    out = ss.preview_cron(owner, "eva", "0 9 * * 5", "America/New_York")
    assert len(out) == 3


def test_mcp_shape_no_workspace_pin_still_gated(agent):
    """workspace_slug=None (the MCP path) still requires membership."""
    outsider = User.objects.create_user("m", "m@evil.com", "pw")
    with pytest.raises(ss.ScheduleNotFound):
        ss.list_schedules(outsider, "eva")


def test_week_schedules_gathers_enabled_with_fires(owner, agent, ws):
    ss.create_schedule(owner, "eva", _fields(name="Daily", cron="0 9 * * *", timezone="UTC"))
    ss.create_schedule(owner, "eva", _fields(name="Paused", cron="0 9 * * *", timezone="UTC", enabled=False))
    start = dt.datetime(2026, 7, 13, 0, 0, tzinfo=dt.UTC)

    rows = ss.week_schedules({ws.slug}, start)

    assert len(rows) == 1  # the disabled one is excluded
    row = rows[0]
    assert row["schedule"]["name"] == "Daily"
    assert row["workspace_slug"] == ws.slug
    assert len(row["fires"]) == 8  # daily; window over-fetches 8 days (client trims to 7)


def test_week_schedules_includes_final_local_hour_on_fallback_week(owner, agent, ws):
    """DST fall-back regression: the grid renders 7 LOCAL calendar days, which is
    169h on a fall-back week (a 25h local day), but `start` is a fixed UTC instant.
    A schedule firing in the final local hour of Sunday lands in the Sunday column
    yet past a fixed 7*24h=168h window — dropped from the response. week_schedules
    over-fetches (8 days) so no local-day fire is ever missed.

    America/New_York, week of Mon Oct 26 (fall-back Sun Nov 1), daily
    23:30 local: all 7 fires must be returned, not 6 (the last one, Sun 23:30,
    is what a 168h window drops)."""
    ss.create_schedule(
        owner, "eva",
        _fields(name="Late daily", cron="30 23 * * *", timezone="America/New_York"),
    )
    # Local-Monday-midnight as the fixed UTC instant the client sends: in late
    # October NY is EDT (UTC-4), so Mon Oct 26 00:00 local = 04:00 UTC.
    start = dt.datetime(2026, 10, 26, 4, 0, tzinfo=dt.UTC)

    rows = ss.week_schedules({ws.slug}, start)

    row = next(r for r in rows if r["schedule"]["name"] == "Late daily")
    assert len(row["fires"]) == 7  # not 6 — the fall-back-Sunday fire is included


def test_week_schedules_scoped_to_given_workspaces(owner, agent, ws):
    # A schedule in a workspace NOT in the set must not appear.
    ss.create_schedule(owner, "eva", _fields(cron="0 9 * * *"))
    rows = ss.week_schedules({"some-other-ws"}, dt.datetime(2026, 7, 13, tzinfo=dt.UTC))
    assert rows == []


def test_week_schedules_never_matches_on_a_null_workspace(agent):
    """`workspace_ids` must not be allowed to contain `None`, meaning "also match
    legacy unhomed agents", which week_schedules turned into an OR'd
    `Q(agent__workspace_id__isnull=True)` — leaking every unhomed agent's
    schedule name, prompt, cron and timezone to any authenticated flat-route
    caller (`_visible_workspace_ids` unioned `{None}` in on the unpinned
    branch). Both the leg and the row it admitted are gone (agents/0013).

    A stray `None` in the set must therefore match NOTHING rather than
    everything — Django's `__in` silently drops it, which is now exactly the
    desired behaviour rather than the bug the isnull branch worked around."""
    AgentSchedule.objects.create(
        agent=agent, name="Homed sched", prompt="p", cron="0 9 * * *", timezone="UTC"
    )
    start = dt.datetime(2026, 7, 13, 0, 0, tzinfo=dt.UTC)

    assert ss.week_schedules({None}, start) == []
    assert ss.week_schedules(set(), start) == []
    rows = ss.week_schedules({agent.workspace_id}, start)
    assert [r["schedule"]["name"] for r in rows] == ["Homed sched"]


# ---- the pin covers the workspaces below it (gates.agent_for_read's rule) ----

@built_once
def child(ws, owner):
    return Workspace.objects.create(
        slug="connect", display_name="Connect", parent=ws, created_by=owner, access_request_domains=[]
    )


def test_pin_reaches_an_agent_in_a_workspace_below_it(owner, child):
    """Pinned to `dimagi`, the agent page resolves `connect`'s agent
    (`wsvc.member_scope`), so its Schedules tab must too — an owner of the
    parent is in the child by inheritance."""
    Agent.objects.create(slug="hal", name="Hal", workspace=child)
    assert ss._resolve_agent(owner, "hal", workspace_slug="dimagi").slug == "hal"
    assert ss._resolve_agent(owner, "hal", workspace_slug="connect").slug == "hal"


def test_pin_never_reaches_above_itself(owner, agent, child):
    """`connect` does not cover `dimagi`: an agent above the pin is not found."""
    with pytest.raises(ss.ScheduleNotFound):
        ss._resolve_agent(owner, "eva", workspace_slug="connect")


def test_pin_below_reaches_only_workspaces_the_caller_is_in(ws, child):
    """An editor of the parent does not inherit into the child (only owners and
    admins do), so the parent's pin does not reach the child's agent."""
    Agent.objects.create(slug="hal", name="Hal", workspace=child)
    editor = User.objects.create_user("ed", "ed@dimagi.com", "pw")
    wsvc.ensure_member(ws, editor, WorkspaceMembership.EDITOR)
    with pytest.raises(ss.ScheduleNotFound):
        ss._resolve_agent(editor, "hal", workspace_slug="dimagi")
    with pytest.raises(ss.ScheduleNotFound):
        ss._resolve_agent(editor, "hal")


def test_an_unvetted_pin_still_needs_membership(child):
    """A pin no middleware checked (a request-free caller) reaches nothing the
    caller is not in: the agent's workspace is checked directly too."""
    Agent.objects.create(slug="hal", name="Hal", workspace=child)
    stranger = User.objects.create_user("st", "st@evil.com", "pw")
    with pytest.raises(ss.ScheduleNotFound):
        ss._resolve_agent(stranger, "hal", workspace_slug="connect")
