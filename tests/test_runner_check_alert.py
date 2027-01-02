"""A check on a machine that stays red is told to someone, once per problem.

A sensitive-data machine ran a Claude Code two months old and an agent's GitHub token had been
expired for a fortnight: both were red on a page nobody was looking at.
"""
from __future__ import annotations

import time
from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness import fleets
from apps.harness.alerts import runner_check as src
from apps.harness.models import Runner, RunnerAccountList, RunnerAssignment, RunnerDrill, RunnerFleet, RunnerFleetTree
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db
DISK = {"name": "disk", "status": "fail", "detail": "/ 97% used"}
SETUP = {"name": "packages", "status": "fail", "detail": "one is missing"}


@pytest.fixture
def box(django_user_model, monkeypatch):
    jj = django_user_model.objects.create_user(username="jj", email="jj@dimagi.com", password="x")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    r = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, owner=jj, workspace=ws,
                              status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    c = Client()
    c.force_login(jj)
    monkeypatch.setattr(alerts, "SOURCES", ["apps.harness.alerts.runner_check"])
    monkeypatch.setattr(alerts, "send_to_user", lambda *a, **k: True)
    return {"jj": jj, "ws": ws, "runner": r, "client": c}


def _beat(box, *checks, runner=None):
    runner = runner or box["runner"]
    resp = box["client"].post(
        f"/api/harness/runners/{runner.id}/heartbeat", content_type="application/json",
        data={"active_turn_ids": [],
              "health": {"checks": list(checks), "checked_at": time.time(), "bootstrapped_at": 1}})
    assert resp.status_code == 200, resp.content
    runner.refresh_from_db()


def _age(runner, name, **ago):
    """As if `name` had first been seen failing that long ago."""
    row = runner.checks_failing[name]
    runner.checks_failing = {**runner.checks_failing,
                             name: {**row, "since": (timezone.now() - timedelta(**ago)).isoformat()}}
    runner.save(update_fields=["checks_failing"])


def _raised():
    return src.reconcile(timezone.now())


def test_a_check_red_for_a_day_is_told_and_one_red_since_this_morning_is_not(box):
    _beat(box, SETUP)
    _age(box["runner"], "packages", hours=23)
    assert _raised() == []
    _age(box["runner"], "packages", hours=25)
    (r,) = _raised()
    assert r.title == "cloud-1: a problem with machine setup for 1 day"
    assert "one is missing" in r.details
    alerts.tick(timezone.now())
    a = Alert.objects.get(kind=src.KIND)
    assert [x.id for x in src.actions(a, box["jj"])] == ["open", "dismiss"]
    _beat(box, {**SETUP, "status": "ok"})
    alerts.tick(timezone.now())
    a.refresh_from_db()
    assert a.status != Alert.OPEN


def test_a_restart_that_has_not_reported_a_check_yet_does_not_start_its_count_again(box):
    _beat(box, SETUP)
    _age(box["runner"], "packages", days=3)
    _beat(box, {"name": "bootstrap", "status": "ok", "detail": ""})
    assert len(_raised()) == 1
    _beat(box, SETUP)
    (r,) = _raised()
    assert r.title.endswith("for 3 days")


def test_everything_wrong_with_one_machine_is_one_alert(box):
    _beat(box, SETUP, {"name": "claude.version", "status": "warn", "detail": "Claude Code 2.1.309: not updated"},
          {"name": "scratch", "status": "warn", "detail": "a note, not a fault"})
    assert set(box["runner"].checks_failing) == {"packages", "claude.version"}
    for name in ("packages", "claude.version"):
        _age(box["runner"], name, days=2)
    (r,) = _raised()
    assert r.title == "cloud-1: a problem with Claude Code updates and machine setup for 2 days"
    assert r.fingerprint == "claude.version|packages"


def test_an_adapter_that_is_not_the_one_it_should_run_is_told(box):
    """Its code can be current while the adapter its turns start is an older one."""
    _beat(box, {"name": "acp_adapter", "status": "warn", "detail": "runs adapter 0.109.1; its code pins 0.119.2"})
    _age(box["runner"], "acp_adapter", days=2)
    (r,) = _raised()
    assert r.title == "cloud-1: a problem with agent adapter updates for 2 days"
    assert "0.109.1" in r.details and "0.119.2" in r.details
    _beat(box, {"name": "acp_adapter", "status": "ok", "detail": "ACP adapter 0.119.2"})
    assert _raised() == []


def test_what_another_alert_tells_is_left_to_it(box):
    _beat(box, {"name": "refresh", "status": "fail", "detail": "x"},
          {"name": "claude.probe.token:1", "status": "fail",
           "detail": "not signed in — someone has to sign it in again"})
    for name in ("refresh", "claude.probe.token:1"):
        _age(box["runner"], name, days=2)
    assert _raised() == []


def test_a_laptop_gets_a_week_and_a_quiet_box_is_left_alone(box):
    Runner.objects.filter(pk=box["runner"].pk).update(kind=Runner.EMDASH)
    box["runner"].refresh_from_db()
    _beat(box, SETUP)
    _age(box["runner"], "packages", days=3)
    assert _raised() == []
    _age(box["runner"], "packages", days=8)
    assert len(_raised()) == 1
    Runner.objects.filter(pk=box["runner"].pk).update(last_heartbeat_at=timezone.now() - timedelta(hours=3))
    assert _raised() == []


def test_an_agents_github_token_is_one_alert_for_the_agent_whatever_the_machines(box, django_user_model):
    owner = django_user_model.objects.create_user(username="o", email="o@dimagi.com", password="x")
    WorkspaceMembership.objects.create(workspace=box["ws"], user=owner, role=WorkspaceMembership.EDITOR)
    agent = Agent.objects.create(slug="genie", name="Genie", workspace=box["ws"], owner=owner)
    other = Runner.objects.create(name="cloud-2", kind=Runner.CLOUD, owner=box["jj"], workspace=box["ws"],
                                  status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    for runner in (box["runner"], other):
        _beat(box, {"name": "github.genie", "status": "fail", "detail": "GitHub says the token expired"}, runner=runner)
        _age(runner, "github.genie", days=2)
    (r,) = _raised()
    assert r.title == "Genie has not been able to use GitHub for 2 days"
    assert r.url == "/w/dimagi/agents/genie/settings#cred-github"
    alerts.tick(timezone.now())
    a = Alert.objects.get(kind=src.KIND)
    assert src.actions(a, owner) and src.default_person(a) == owner
    stranger = django_user_model.objects.create_user(username="s", password="x")
    assert src.actions(a, stranger) == []
    assert agent.pk


def test_an_agents_github_alert_stays_with_its_person_when_the_machine_is_replaced(box):
    """A fleet replaces its machine every day, and the new one starts its own count."""
    agent = Agent.objects.create(slug="genie", name="Genie", workspace=box["ws"], owner=box["jj"])
    bad = {"name": "github.genie", "status": "fail", "detail": "GitHub says the token expired"}
    old = box["runner"]
    _beat(box, bad)
    _age(old, "github.genie", days=2)
    alerts.tick(timezone.now())
    a = Alert.objects.get(kind=src.KIND)
    Alert.objects.filter(pk=a.pk).update(handler_user=box["jj"], handler_agent=None)

    new = Runner.objects.create(name="cloud-2", kind=Runner.CLOUD, owner=box["jj"], workspace=box["ws"],
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    _beat(box, bad, runner=new)
    Runner.objects.filter(pk=old.pk).update(status=Runner.RETIRED)
    alerts.tick(timezone.now())
    a.refresh_from_db()
    assert (a.status, a.handler_user_id, a.occurrences) == (Alert.OPEN, box["jj"].pk, 1)
    assert a.title == "Genie has not been able to use GitHub for 1 day"
    assert not a.events.filter(kind__in=["resolved", "reopened"]).exists()

    _beat(box, {**bad, "status": "ok"}, runner=new)
    alerts.tick(timezone.now())
    a.refresh_from_db()
    assert a.status == Alert.RESOLVED
    _beat(box, bad, runner=new)                       # once closed, a new failure waits its day again
    assert _raised() == []
    assert agent.pk


def test_a_sensitive_machine_that_fails_its_check_after_an_update_is_told_at_once(box):
    runner = box["runner"]
    runner.capabilities = {"data_mode": "sensitive_data"}
    runner.health = {"checks": [{"name": "claude.version", "status": "ok", "detail": "Claude Code 2.1.400"}]}
    runner.save()
    agent = Agent.objects.create(slug="data", name="Data", workspace=box["ws"], owner=box["jj"],
                                 interface={"capabilities": {"data": {"sites": ["labs"], "data": "sensitive"}}})
    RunnerAssignment.objects.create(agent=agent, runner=runner, rank=0, enabled=True)
    drill = RunnerDrill.objects.create(runner=runner, agent=agent, outcome="fail", summary="it gave no answer",
                                       claude_version="2.1.400", finished_at=timezone.now())
    (r,) = _raised()
    assert r.title == "Data may not be able to answer on cloud-1" and "it gave no answer" in r.details
    RunnerDrill.objects.filter(pk=drill.pk).update(claude_version="2.1.399")   # an older version's: being checked again
    assert _raised() == []


def _fleet(box):
    logins = RunnerAccountList.objects.create(name="logins", workspace=box["ws"], owner=box["jj"])
    return RunnerFleet.objects.create(name="fleet-1", workspace=box["ws"], owner=box["jj"], role_arn="r", role_jkt="k",
                                      region="us-east-1", group_name="g", account_list=logins)


def _member(box, fleet, name, **kw):
    return Runner.objects.create(name=name, kind=Runner.CLOUD, owner=box["jj"], workspace=box["ws"], fleet=fleet,
                                 status=Runner.ONLINE, last_heartbeat_at=timezone.now(), **kw)


def test_a_fault_every_new_fleet_machine_has_again_is_told_after_a_day(box):
    """A fleet replaces its machine every day, so a count kept per machine never reached one."""
    fleet = _fleet(box)
    old, new = _member(box, fleet, "fleet-1-a"), _member(box, fleet, "fleet-1-b")
    _beat(box, SETUP, runner=old)
    _age(old, "packages", hours=23)
    _beat(box, SETUP, runner=new)
    Runner.objects.filter(pk=old.pk).update(status=Runner.RETIRED)
    assert _raised() == []
    _age(old, "packages", hours=25)
    newer = _member(box, fleet, "fleet-1-c")
    _beat(box, SETUP, runner=newer)
    (r,) = _raised()
    assert r.title == "fleet-1-c: a problem with machine setup for 1 day"


def test_a_spares_first_setup_counts_nothing(box):
    """Every new spare is red for the minutes of its setup, then stops: not one fault lasting days."""
    fleet = _fleet(box)
    spare = _member(box, fleet, "fleet-1-spare", power=Runner.POWER_STOPPED)
    _beat(box, SETUP, runner=spare)
    assert spare.checks_failing == {} and _raised() == []
    Runner.objects.filter(pk=spare.pk).update(power=Runner.POWER_ON)
    spare.refresh_from_db()
    _beat(box, SETUP, runner=spare)
    assert set(spare.checks_failing) == {"packages"}


def test_a_spare_switched_on_does_not_bring_the_count_it_was_stopped_with(box):
    """Its first report in service repeats the result saved before it was stopped."""
    fleet = _fleet(box)
    spare = _member(box, fleet, "fleet-1-spare")
    _beat(box, SETUP, runner=spare)
    _age(spare, "packages", hours=30)
    for power in (Runner.POWER_STOPPED, Runner.POWER_WAKING):
        fleets._set_power(spare, power)
        _beat(box, SETUP, runner=spare)
        assert _raised() == []
    fleets._set_power(spare, Runner.POWER_ON)
    _beat(box, SETUP, runner=spare)
    assert _raised() == []
    _age(spare, "packages", hours=25)                     # still red after a day in service: told
    assert len(_raised()) == 1


def test_a_new_failure_does_not_take_an_older_machines_count(box):
    """Only a machine of the same fleet that was still saying so a moment ago passes its count on."""
    fleet = _fleet(box)
    old, new = _member(box, fleet, "fleet-1-a"), _member(box, fleet, "fleet-1-b")
    _beat(box, SETUP, runner=old)
    _age(old, "packages", days=3)
    row = old.checks_failing["packages"]
    old.checks_failing = {"packages": {**row, "seen": (timezone.now() - timedelta(hours=20)).isoformat()}}
    old.status = Runner.RETIRED
    old.save(update_fields=["checks_failing", "status"])
    _beat(box, SETUP, runner=new)
    _beat(box, SETUP)                                  # a machine that is in no fleet
    assert _raised() == []


def test_a_full_disk_is_told_after_an_hour_because_a_fleet_machine_never_lasts_a_day(box):
    machine = _member(box, _fleet(box), "fleet-1-a")
    _beat(box, DISK, runner=machine)
    _age(machine, "disk", minutes=50)
    assert _raised() == []
    _age(machine, "disk", minutes=70)
    (r,) = _raised()
    assert r.title == "fleet-1-a: a problem with disk space for 1 hour"
    assert "Ask your agent to find out what fills it" in r.body and "/ 97% used" in r.details


def test_a_laptops_full_disk_still_gets_its_week(box):
    Runner.objects.filter(pk=box["runner"].pk).update(kind=Runner.EMDASH)
    box["runner"].refresh_from_db()
    _beat(box, DISK)
    _age(box["runner"], "disk", days=3)
    assert _raised() == []


def test_one_machines_disk_is_told_once_whoever_shares_it(box):
    """Each workspace tree on a machine has its own runner there, and they all report its one disk."""
    fleet = _fleet(box)
    tree = RunnerFleetTree.objects.create(fleet=fleet, workspace=box["ws"], owner=box["jj"], requested_by=box["jj"])
    for name, kw in (("fleet-1-a", {}), ("fleet-1-a-tree", {"fleet_tree": tree})):
        machine = _member(box, fleet, name, **kw)
        _beat(box, DISK, runner=machine)
        _age(machine, "disk", hours=2)
    assert [r.title.partition(":")[0] for r in _raised()] == ["fleet-1-a"]
