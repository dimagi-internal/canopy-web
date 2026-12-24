"""The `vault_read_anomaly` alert source: a read of an agent's secrets Canopy watches for
(outside a turn, a burst, a refused device proof). One alert per (agent, anomaly kind)
that counts repeats instead of re-mailing, handed to the agent's owner, and closed by
the fix the old email asked for: pause the box, or hold the agent.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.agents import alerts_vault_read as src
from apps.agents.credentials import vault_alerts
from apps.agents.models import Agent, AgentCredentialAlert
from apps.attention import alerts
from apps.attention.models import Alert, AlertEvent
from apps.harness.models import Runner
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user

pytestmark = pytest.mark.django_db


@pytest.fixture
def box(monkeypatch):
    jj, other = _user("jj"), _user("other")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=ws, user=other, role=WorkspaceMembership.EDITOR)
    runner = Runner.objects.create(name="dimagi-fleet-1", kind=Runner.CLOUD, owner=jj, status=Runner.ONLINE,
                                   workspace=ws, last_heartbeat_at=timezone.now(), capabilities={})
    agent = Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=jj)
    monkeypatch.setattr(alerts, "SOURCES", ["apps.agents.alerts_vault_read"])
    monkeypatch.setattr(alerts, "send_to_user", lambda *a, **k: False)
    return {"jj": jj, "other": other, "ws": ws, "runner": runner, "agent": agent}


def _read(box, kind="no-turn", *, runner=None, agent=None):
    return vault_alerts.raise_alert(agent or box["agent"], kind, detail=f"a box read ada's secrets ({kind})",
                                    runner=runner or box["runner"], refs=["CANOPY_WEB_PAT"])


def _alert(kind="no-turn"):
    return Alert.objects.get(kind=src.KIND, subject_key__endswith=f":{kind}")


def test_a_flagged_read_raises_one_alert_handed_to_the_owner(box, mailoutbox, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        _read(box)
    a = _alert()
    assert a.status == Alert.OPEN and a.severity == "blocking"
    assert a.title == "Ada's saved logins were opened while it was not working"
    assert a.url == "/w/dimagi/agents/ada/settings/security#cred-alerts"
    assert "dimagi-fleet-1 opened Ada's saved logins" in a.body
    assert "stolen or misused runner token" in a.details and "Seen 1 time" in a.details
    assert "agent:ada" in a.scopes and f"runner:{box['runner'].pk}" in a.scopes
    assert a.handler_user_id == box["jj"].pk
    (msg,) = mailoutbox  # the hand-off is the one notice, to the owner
    assert msg.to == ["jj@dimagi.com"] and "while it was not working" in msg.subject and "runner token" not in msg.body


def test_repeats_update_the_same_alert_and_tell_no_one_again(box, mailoutbox, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        _read(box)
        _read(box)  # debounced inside the hour
        AgentCredentialAlert.objects.update(created_at=timezone.now() - dt.timedelta(hours=2))
        _read(box)  # a new row, the same alert
        alerts.tick(timezone.now())
    assert Alert.objects.filter(kind=src.KIND).count() == 1
    a = _alert()
    assert "Seen 3 times" in a.details
    assert a.events.filter(kind=AlertEvent.RAISED).count() == 1
    assert len(mailoutbox) == 1


def test_one_alert_per_agent_and_kind(box):
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=box["ws"], owner=box["jj"])
    _read(box)
    _read(box, "burst")
    _read(box, agent=hal)
    keys = {r.subject_key for r in src.reconcile(timezone.now())}
    assert keys == {src.subject_key(box["agent"].pk, "no-turn"), src.subject_key(box["agent"].pk, "burst"),
                    src.subject_key(hal.pk, "no-turn")}


def test_actions_per_viewer(box):
    _read(box)
    a = _alert()
    mine = src.actions(a, box["jj"])
    assert [x.id for x in mine] == ["pause_runner", "hold_agent", "dismiss"]
    assert mine[0].label == "Pause dimagi-fleet-1" and mine[0].closes and not mine[0].href
    assert mine[1].label == "Put Ada on hold" and mine[1].closes
    assert src.actions(a, box["other"]) == []  # neither the box's nor the agent's admin


def test_pause_is_never_offered_for_a_box_the_newest_read_did_not_name(box):
    _read(box, "device-proof")  # an earlier refusal that named a box
    vault_alerts.raise_alert(box["agent"], "device-proof", detail="refused, no box named")
    assert [x.id for x in src.actions(_alert("device-proof"), box["jj"])] == ["hold_agent", "dismiss"]


def test_pausing_the_box_closes_it(box):
    _read(box)
    a = alerts.act(_alert(), box["jj"], "pause_runner")
    assert a.status == Alert.RESOLVED and a.resolved_reason == Alert.REASON_ACTION
    box["runner"].refresh_from_db()
    assert box["runner"].paused and box["runner"].paused_by_id == box["jj"].pk
    alerts.tick(timezone.now())  # the reads it was raised for do not bring it back
    assert _alert().status == Alert.RESOLVED


def test_holding_the_agent_closes_it(box):
    _read(box, "burst")
    a = alerts.act(_alert("burst"), box["jj"], "hold_agent")
    assert a.status == Alert.RESOLVED
    box["agent"].refresh_from_db()
    assert box["agent"].held and box["agent"].held_by_id == box["jj"].pk
    assert alerts.visible_actions(_alert("burst"), box["jj"]) == []  # closed: nothing offered
    assert "hold_agent" not in [x.id for x in src.actions(_alert("burst"), box["jj"])]  # already held


def test_a_read_after_the_close_reopens_it(box, mailoutbox, django_capture_on_commit_callbacks):
    _read(box)
    alerts.act(_alert(), box["jj"], "hold_agent")
    AgentCredentialAlert.objects.update(created_at=timezone.now() - dt.timedelta(hours=2))
    with django_capture_on_commit_callbacks(execute=True):
        _read(box)  # a new incident after the fix
    a = _alert()
    assert a.status == Alert.OPEN and a.occurrences == 2
    assert [m.to for m in mailoutbox] == [["jj@dimagi.com"]]  # the owner is told again


def test_dismiss_sticks_for_the_same_box_and_reopens_for_a_new_one(box):
    _read(box)
    alerts.act(_alert(), box["jj"], "dismiss")
    _read(box)  # the same box again
    alerts.tick(timezone.now())
    assert _alert().status == Alert.DISMISSED
    other = Runner.objects.create(name="other-box", kind=Runner.CLOUD, owner=box["jj"], status=Runner.ONLINE,
                                  workspace=box["ws"], last_heartbeat_at=timezone.now(), capabilities={})
    _read(box, runner=other)
    alerts.tick(timezone.now())
    assert _alert().status == Alert.OPEN


def test_old_reads_age_out_and_emailed_rows_never_raise(box):
    _read(box)
    alerts.tick(timezone.now())
    AgentCredentialAlert.objects.update(last_seen_at=timezone.now() - src.RECENT - dt.timedelta(hours=1))
    alerts.tick(timezone.now())
    a = _alert()
    assert a.status == Alert.RESOLVED and a.resolved_reason == Alert.REASON_SOURCE
    # A row the vault path emailed itself, before this source: never told a second time.
    AgentCredentialAlert.objects.create(agent=box["agent"], kind="burst", detail="old", runner=box["runner"],
                                        notified={"emailed": ["jj@dimagi.com"]})
    assert src.reconcile(timezone.now()) == []


def test_an_ownerless_agent_is_a_blocking_fan_out_to_its_admins(box, mailoutbox):
    box["agent"].owner = None
    box["agent"].save(update_fields=["owner"])
    _read(box, "device-proof")
    a = _alert("device-proof")
    assert a.handler_user_id is None
    alerts.tick(timezone.now())
    assert [m.to for m in mailoutbox] == [["jj@dimagi.com"]]  # the workspace owner administers it
