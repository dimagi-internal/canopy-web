"""The `agents_out_of_usage` alert source: a computer paused itself at its Claude usage cap and
no other computer its agents may use is up. One alert per computer, naming the agents and when
it starts again."""
from __future__ import annotations

import datetime as dt

import pytest
from django.core import mail
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts, plain
from apps.attention.models import Alert
from apps.harness import services
from apps.harness.models import FleetHold, Runner, RunnerAdmin, RunnerAssignment, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user

pytestmark = pytest.mark.django_db

KIND = "agents_out_of_usage"
BACK = dt.datetime(2030, 3, 4, 14, 0, tzinfo=dt.UTC)


@pytest.fixture
def fleet(monkeypatch):
    jj, helper, member = _user("jj"), _user("helper"), _user("member")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    for user, role in ((jj, "owner"), (helper, "editor"), (member, "admin")):
        WorkspaceMembership.objects.create(workspace=ws, user=user, role=role)
    path = "apps.harness.alerts.out_of_usage"
    assert path in alerts.SOURCES
    monkeypatch.setattr(alerts, "SOURCES", [path])
    monkeypatch.setattr(alerts, "send_to_user", lambda *a, **kw: False)
    f = {"jj": jj, "helper": helper, "member": member, "ws": ws}
    f["box"] = _runner(f, "cloud-1")
    RunnerAdmin.objects.create(runner=f["box"], user=helper)
    for slug in ("eva", "hal"):
        f[slug] = Agent.objects.create(slug=slug, name=slug.title(), workspace=ws, owner=jj)
        RunnerAssignment.objects.create(agent=f[slug], runner=f["box"], rank=0)
    return f


def _runner(f, name, kind=Runner.CLOUD, up=True):
    return Runner.objects.create(name=name, kind=kind, host=name, owner=f["jj"], workspace=f["ws"], status=Runner.ONLINE,
                                 last_heartbeat_at=timezone.now() - (dt.timedelta() if up else dt.timedelta(hours=3)),
                                 capabilities={"agents": [], "projects": []})


def _cap(runner, note="[box] Claude usage cap — resumes 2030-03-04T14:00:00Z: You've hit your limit", until=BACK):
    services.pause(runner, note=note, until=until)


def _tick(f):
    alerts.tick(timezone.now())
    return list(Alert.objects.filter(kind=KIND, status=Alert.OPEN))


def test_one_alert_names_the_agents_and_when_the_computer_starts_again(fleet, django_capture_on_commit_callbacks):
    assert _tick(fleet) == []
    Turn.objects.create(agent=fleet["eva"], origin=Turn.ORIGIN_API, idempotency_key="t", prompt="x")
    _cap(fleet["box"])
    with django_capture_on_commit_callbacks(execute=True):
        [alert] = _tick(fleet)
    assert "Eva" in alert.title and "Hal" in alert.title and "14:00 UTC" in alert.title
    assert "cloud-1" in alert.body and "1 request" in alert.body
    assert plain.jargon(alert.title + " " + alert.body) == []
    assert {"agent:eva", "agent:hal", f"runner:{fleet['box'].pk}"} <= set(alert.scopes)
    assert alerts.needs_you(alert, fleet["jj"], alerts.visible_actions(alert, fleet["jj"])) == "now"  # Supervisor's one line counts it

    # Only the people who run that computer: whoever its other alerts already reach.
    assert {m.to[0] for m in mail.outbox} == {fleet["jj"].email, fleet["helper"].email}
    assert alerts.visible_actions(alert, fleet["member"]) == []
    with django_capture_on_commit_callbacks(execute=True):
        assert len(_tick(fleet)) == 1
    assert len(mail.outbox) == 2                                    # told once

    services.unpause(fleet["box"])
    assert _tick(fleet) == []


def test_an_agent_with_another_computer_that_is_up_is_left_out(fleet):
    other = _runner(fleet, "laptop", kind=Runner.EMDASH)
    RunnerAssignment.objects.create(agent=fleet["hal"], runner=other, rank=1)
    _cap(fleet["box"])
    [alert] = _tick(fleet)
    assert "Eva" in alert.title and "Hal" not in alert.title

    Runner.objects.filter(pk=other.pk).update(last_heartbeat_at=timezone.now() - dt.timedelta(hours=3))
    [alert] = _tick(fleet)
    assert "Hal" in alert.title


def test_two_capped_computers_are_one_alert_on_the_first_to_return(fleet):
    later = _runner(fleet, "cloud-2")
    RunnerAssignment.objects.create(agent=fleet["eva"], runner=later, rank=1)
    _cap(fleet["box"])
    _cap(later, until=BACK + dt.timedelta(days=2))
    [alert] = _tick(fleet)
    assert "cloud-1" in alert.body and "14:00 UTC" in alert.title and "Eva" in alert.title


@pytest.mark.parametrize("note,until", [
    ("Moving house", None), ("Quiet until Monday", BACK),                       # a person's own pause
    ("[box] out of credit (token) — resumes 2030-03-04T14:00:00Z", BACK),       # its own alert says so
    ("[box] Claude usage cap — resumes 2030-03-04T14:00:00Z (reset unreadable; retrying then)", BACK),  # not a real time
])
def test_only_a_pause_at_the_cap_with_a_known_end_is_told(fleet, note, until):
    _cap(fleet["box"], note=note, until=until)
    assert _tick(fleet) == []


def test_an_agent_or_all_agents_on_hold_wait_on_somebodys_decision(fleet):
    _cap(fleet["box"])
    Agent.objects.filter(slug="hal").update(held=True)
    [alert] = _tick(fleet)
    assert "Hal" not in alert.title
    FleetHold.objects.update_or_create(pk=FleetHold.SINGLETON_PK, defaults={"held": True})
    assert _tick(fleet) == []
