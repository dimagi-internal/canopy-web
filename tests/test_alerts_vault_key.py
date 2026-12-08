"""The `vault_key_missing` alert source: an approved machine refused an agent's secrets
because it never got that agent's vault key. One alert per machine, an action that
goes straight to the fix, and it closes itself once the key arrives.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.agents import alerts_vault_key as src
from apps.agents.credentials import vault_alerts
from apps.agents.models import Agent, AgentCredentialAlert, AgentVaultWrap
from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness.models import Runner, RunnerDeviceKey
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


def _user(name):
    return get_user_model().objects.create_user(username=name, email=f"{name}@dimagi.com")


@pytest.fixture
def box(monkeypatch):
    jj, other = _user("jj"), _user("other")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=ws, user=other, role=WorkspaceMembership.EDITOR)
    runner = Runner.objects.create(name="dimagi-fleet-1", kind=Runner.CLOUD, owner=jj, status=Runner.ONLINE,
                                   workspace=ws, last_heartbeat_at=timezone.now(), capabilities={})
    key = RunnerDeviceKey.objects.create(runner=runner, kind=RunnerDeviceKey.SOFTWARE, jkt="j1",
                                         ecdh_jkt="e1", status=RunnerDeviceKey.ACTIVE, label="fleet runner key")
    agents = [Agent.objects.create(slug=s, name=s.title(), workspace=ws, owner=jj, zk_kv=1)
              for s in ("ada", "hal")]
    route = {"value": "person"}
    monkeypatch.setattr(src, "_route", lambda agent, k: route["value"])
    monkeypatch.setattr(alerts, "SOURCES", ["apps.agents.alerts_vault_key"])
    monkeypatch.setattr(alerts, "send_to_user", lambda *a, **k: False)
    return {"jj": jj, "other": other, "ws": ws, "runner": runner, "key": key, "agents": agents, "route": route}


def _refuse(box, agent, *, key=None, turn="t-1"):
    return vault_alerts.raise_alert(agent, "zk-wrap-missing", detail="refused", runner=box["runner"],
                                    turn_id=turn, route=box["route"]["value"],
                                    device_key=(key or box["key"]).pk)


def test_one_alert_per_machine_names_every_waiting_agent(box, mailoutbox):
    for a in box["agents"]:
        _refuse(box, a)
    assert not mailoutbox  # the vault path no longer mails this kind itself
    (r,) = src.reconcile(timezone.now())
    assert r.subject_key == f"vault_key:{box['key'].pk}"
    # jj owns both agents, so his row grants directly: Give access, not Confirm access.
    assert r.title == "Give dimagi-fleet-1 access so it can run Ada and Hal"
    assert r.url == f"/settings?device_key={box['key'].pk}#your-runners"
    assert "agent:ada" in r.scopes and "agent:hal" in r.scopes
    assert "turn t-1" in r.body
    alerts.tick(timezone.now())
    a = Alert.objects.get(kind=src.KIND)
    assert a.severity == "blocking"
    (msg,) = mailoutbox  # one machine, one email, however many agents wait on it
    assert msg.to == ["jj@dimagi.com"] and "Give access" in msg.body


def test_only_the_machines_person_is_offered_confirm(box):
    _refuse(box, box["agents"][0])
    alerts.tick(timezone.now())
    a = Alert.objects.get(kind=src.KIND)
    mine = src.actions(a, box["jj"])
    assert [x.id for x in mine] == ["confirm", "dismiss"]
    assert mine[0].label == "Give access"  # he manages ada's vault: his row grants, it does not vouch
    assert mine[0].closes and mine[0].href == f"/settings?device_key={box['key'].pk}#your-runners"
    assert src.actions(a, box["other"]) == []


def test_an_admin_route_offers_give_access_on_the_agents_machines(box):
    box["route"]["value"] = "admin"
    _refuse(box, box["agents"][0])
    (r,) = src.reconcile(timezone.now())
    assert r.title == "Give dimagi-fleet-1 access so it can run Ada"
    assert r.url == "/w/dimagi/agents/ada/settings/security#cred-device-keys"
    alerts.tick(timezone.now())
    a = Alert.objects.get(kind=src.KIND)
    assert [x.id for x in src.actions(a, box["jj"])] == ["give", "dismiss"]


def test_the_key_arriving_resolves_it(box):
    ada, hal = box["agents"]
    _refuse(box, ada)
    _refuse(box, hal)
    t0 = timezone.now()
    alerts.tick(t0)
    for agent in (ada, hal):
        AgentVaultWrap.objects.create(agent=agent, kv=1, kind=AgentVaultWrap.DEVICE, device_key=box["key"],
                                      wrap={})
    alerts.tick(t0 + dt.timedelta(minutes=1))
    a = Alert.objects.get(kind=src.KIND)
    assert a.status == Alert.RESOLVED and a.resolved_reason == Alert.REASON_SOURCE


def test_a_keeper_route_and_old_or_revoked_waits_raise_nothing(box):
    _refuse(box, box["agents"][0])
    box["route"]["value"] = "keeper"
    assert src.reconcile(timezone.now()) == []
    box["route"]["value"] = "person"
    AgentCredentialAlert.objects.update(last_seen_at=timezone.now() - src.RECENT - dt.timedelta(hours=1))
    assert src.reconcile(timezone.now()) == []
    AgentCredentialAlert.objects.update(last_seen_at=timezone.now())
    box["key"].status = RunnerDeviceKey.REVOKED
    box["key"].save(update_fields=["status"])
    assert src.reconcile(timezone.now()) == []


def test_a_second_machine_inside_the_hour_is_still_recorded(box):
    """The vault debounce is per agent AND runner for this kind, so another machine
    refused for the same agent within the hour is not swallowed."""
    ada = box["agents"][0]
    other_runner = Runner.objects.create(name="dimagi-fleet-2", kind=Runner.CLOUD, owner=box["jj"],
                                         status=Runner.ONLINE, workspace=box["ws"],
                                         last_heartbeat_at=timezone.now(), capabilities={})
    other_key = RunnerDeviceKey.objects.create(runner=other_runner, kind=RunnerDeviceKey.SOFTWARE, jkt="j2",
                                               ecdh_jkt="e2", status=RunnerDeviceKey.ACTIVE)
    _refuse(box, ada)
    assert vault_alerts.raise_alert(ada, "zk-wrap-missing", detail="refused", runner=other_runner,
                                    route="person", device_key=other_key.pk) is not None
    assert {r.subject_key for r in src.reconcile(timezone.now())} == {
        f"vault_key:{box['key'].pk}", f"vault_key:{other_key.pk}"}


# ---- a fleet member gets its sibling's copy (`zk.fleet_copy`) --------------------------------

def _fleet_member(box, fleet, name, jkt, *, tree=None):
    runner = Runner.objects.create(name=name, kind=Runner.CLOUD, owner=box["jj"], status=Runner.ONLINE,
                                   workspace=box["ws"], last_heartbeat_at=timezone.now(), capabilities={},
                                   fleet=fleet, fleet_tree=tree)
    return RunnerDeviceKey.objects.create(runner=runner, kind=RunnerDeviceKey.SOFTWARE, jkt=f"s-{name}",
                                          ecdh_jkt=jkt, status=RunnerDeviceKey.ACTIVE)


def _fleet(box):
    import uuid

    from apps.harness.models import RunnerCredentialSet, RunnerFleet

    n = uuid.uuid4().hex[:8]
    cset = RunnerCredentialSet.objects.create(name=f"s-{n}", workspace=box["ws"], owner=box["jj"])
    return RunnerFleet.objects.create(name=f"fleet-{n}", workspace=box["ws"], owner=box["jj"],
                                      credential_set=cset, role_arn=f"arn:{n}", role_jkt=f"j-{n}",
                                      group_name=f"g-{n}", region="us-east-1", status=RunnerFleet.ACTIVE)


def test_a_new_fleet_member_gets_the_agents_key_its_sibling_holds(box):
    from apps.agents.credentials import zk

    ada = box["agents"][0]
    fleet = _fleet(box)
    first = _fleet_member(box, fleet, "dimagi-fleet-1-a", "fleet-ecdh")
    AgentVaultWrap.objects.create(agent=ada, kv=1, kind=AgentVaultWrap.DEVICE, device_key=first,
                                  wrap={"ct": "x"}, created_by=box["jj"])
    second = _fleet_member(box, fleet, "dimagi-fleet-1-b", "fleet-ecdh")
    _, wrap = zk.resolve_payload(ada, second, None)
    assert wrap == {"ct": "x"}  # the same ciphertext: it opens on the fleet's one ECDH key
    assert AgentVaultWrap.objects.filter(agent=ada, device_key=second).exists()


def test_no_copy_across_a_different_ecdh_key_fleet_or_a_revoked_sibling(box):
    from apps.agents.credentials import zk

    ada = box["agents"][0]
    fleet, other_fleet = _fleet(box), _fleet(box)
    first = _fleet_member(box, fleet, "dimagi-fleet-1-a", "fleet-ecdh")
    AgentVaultWrap.objects.create(agent=ada, kv=1, kind=AgentVaultWrap.DEVICE, device_key=first, wrap={"ct": "x"})
    assert zk.fleet_copy(ada, _fleet_member(box, fleet, "b", "another-ecdh")) is None
    assert zk.fleet_copy(ada, _fleet_member(box, other_fleet, "c", "fleet-ecdh")) is None
    assert zk.fleet_copy(ada, box["key"]) is None  # not a fleet member at all
    first.status = RunnerDeviceKey.REVOKED
    first.save(update_fields=["status"])
    assert zk.fleet_copy(ada, _fleet_member(box, fleet, "d", "fleet-ecdh")) is None


def test_a_member_who_does_not_manage_the_agent_is_told_confirm_access(box):
    member = _user("member")
    WorkspaceMembership.objects.create(workspace=box["ws"], user=member, role=WorkspaceMembership.EDITOR)
    box["runner"].owner = member
    box["runner"].save(update_fields=["owner"])
    _refuse(box, box["agents"][0])
    (r,) = src.reconcile(timezone.now())
    assert r.title == "Confirm dimagi-fleet-1 so it can run Ada"
    alerts.tick(timezone.now())
    a = Alert.objects.get(kind=src.KIND)
    assert src.actions(a, member)[0].label == "Confirm access"
