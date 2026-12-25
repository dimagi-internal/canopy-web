"""The cloud machines' history: what a box reports each minute, and who sees it drawn."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.harness import machine_samples
from apps.harness.models import MachineSample, Runner, RunnerAccountList, RunnerFleet, Turn
from tests.fixtures.built_once import built_once
from tests.fixtures.midturn import midturn_ctx, running_turn

pytestmark = pytest.mark.django_db(transaction=True)


@built_once
def cloud():
    user, ws, agent, session, runner = midturn_ctx()
    Runner.objects.filter(pk=runner.pk).update(kind=Runner.CLOUD)
    runner.refresh_from_db()
    client = Client()
    client.force_login(user)
    return user, ws, agent, session, runner, client


def _post(client, runner, samples):
    return client.post(f"/api/harness/runners/{runner.pk}/machine-samples", {"samples": samples},
                       content_type="application/json")


def _sample(ago_min=1, **extra):
    at = (timezone.now() - dt.timedelta(minutes=ago_min)).timestamp()
    return {"at": at, "mem_total_mb": 15000, "mem_available_mb": 9000, "mem_available_min_mb": 8000,
            "cpus": 4, "cpu_pct": 50, "turns": 1, "turn_cap": 10, "turns_mb": 2000, "oom_kills": 0, **extra}


def test_a_sample_is_kept_once_and_only_from_a_cloud_box_with_a_sane_clock(cloud):
    *_, runner, client = cloud
    one = _sample()
    got = _post(client, runner, [one, one, _sample(ago_min=60 * 24 * 5), _sample(ago_min=-60)])
    assert got.status_code == 200, got.content
    _post(client, runner, [one])
    assert MachineSample.objects.count() == 1
    Runner.objects.filter(pk=runner.pk).update(kind=Runner.EMDASH)
    assert _post(client, runner, [_sample(ago_min=3)]).json() == {"kept": 0}


def test_the_list_draws_each_machine_and_says_how_complete_the_record_is(cloud):
    _u, _ws, agent, session, runner, client = cloud
    turn = running_turn(session, runner)
    Turn.objects.filter(pk=turn.pk).update(started_at=timezone.now() - dt.timedelta(minutes=9),
                                           memory_use={"peak_mb": 1800})
    # Ten minutes, of which five were recorded.
    _post(client, runner, [_sample(ago_min=m, oom_kills=int(m == 10)) for m in (10, 9, 3, 2)]
          + [_sample(ago_min=1, not_claiming="memory", mem_available_min_mb=300)])
    got = client.get("/api/harness/machines/?hours=1").json()
    (m,) = got["machines"]
    assert m["key"] == str(runner.pk)
    assert got["step_seconds"] == 60 and len(m["points"]) == 5
    assert (m["recorded_minutes"], m["expected_minutes"]) == (5, 10)
    assert m["oom_kills"] == 1 and m["lowest_available_mb"] == 300 and m["turns"] == 1
    assert m["now"]["mem_used_mb"] == 6000 and m["not_claiming"] == ["memory"]
    assert m["points"][-1]["blocked_minutes"] == 1
    assert got["agents"] == [{"agent": agent.slug, "turns": 1, "measured": 1, "median_peak_mb": 1800,
                              "p90_peak_mb": 1800, "max_peak_mb": 1800}]


def test_what_plugins_start_is_counted_over_the_turns_that_said(cloud):
    _u, _ws, _a, session, runner, client = cloud
    server = lambda mb, calls: {"plugin": "ace", "name": "ace-gdrive", "mb": mb, "calls": calls}  # noqa: E731
    uses = [{"peak_mb": 900, "servers": [server(170, 0)]}, {"peak_mb": 900, "servers": [server(200, 3)]},
            {"peak_mb": 900, "servers": []}, {"peak_mb": 900}]
    now = timezone.now()
    for i, use in enumerate(uses):
        Turn.objects.create(chat_session=session, claimed_by=runner, status=Turn.DONE, idempotency_key=f"k{i}",
                            started_at=now - dt.timedelta(minutes=9), finished_at=now, memory_use=use)
    assert client.get("/api/harness/machines/?hours=1").json()["servers"] == {
        "turns": 3, "median_unused_mb": 0,
        "servers": [{"plugin": "ace", "name": "ace-gdrive", "started": 2, "used": 1, "median_mb": 170}]}


def test_two_runners_on_one_box_are_one_machine(cloud):
    _u, ws, _a, _s, runner, client = cloud
    other = Runner.objects.create(name="second", kind=Runner.CLOUD, owner=runner.owner, workspace=ws,
                                  instance_id="i-0abc")
    Runner.objects.filter(pk=runner.pk).update(instance_id="i-0abc")
    s = _sample(oom_kills=1)
    _post(client, runner, [s])
    _post(client, other, [{**s, "turns": 2, "turns_mb": 500}])
    (m,) = client.get("/api/harness/machines/?hours=1").json()["machines"]
    (p,) = m["points"]
    assert m["key"] == "i-0abc" and len(m["runners"]) == 2
    # The box's own facts are read by both and not added; the turns are each one's, and are.
    assert (p["mem_used_mb"], p["oom_kills"], p["turns"], p["turns_mb"]) == (6000, 1, 3, 2500)


def test_a_machine_shows_its_turns_with_their_memory_and_session(cloud):
    _u, ws, agent, session, runner, client = cloud
    turn = running_turn(session, runner)
    Turn.objects.filter(pk=turn.pk).update(started_at=timezone.now() - dt.timedelta(minutes=5))
    _post(client, runner, [_sample(ago_min=m, turn_memory=[{"turn": str(turn.pk), "mb": 100 * m}],
                                   outside_turns=[{"name": "node", "mb": 700}]) for m in (3, 2)])
    got = client.get(f"/api/harness/machines/{runner.pk}/?hours=1").json()
    (row,) = got["turns"]
    assert row["agent"] == agent.slug and row["session_id"] == str(session.pk)
    assert row["session_workspace"] == ws.slug and [mb for _, mb in row["memory"]] == [300, 200]
    assert got["outside_turns"] == [{"name": "node", "mb": 700}] and not got["turns_cut"]


def test_a_member_who_may_not_read_the_chat_sees_no_name_or_link_and_a_stranger_no_machine(cloud):
    from apps.workspaces.models import WorkspaceMembership

    _u, ws, _a, session, runner, client = cloud
    turn = running_turn(session, runner)
    Turn.objects.filter(pk=turn.pk).update(started_at=timezone.now() - dt.timedelta(minutes=5))
    _post(client, runner, [_sample()])
    users = get_user_model().objects
    member = users.create_user("m@example.com", "m@example.com", "x")
    WorkspaceMembership.objects.create(workspace=ws, user=member, role="viewer")
    seen, stranger = Client(), Client()
    seen.force_login(member)
    stranger.force_login(users.create_user("s@example.com", "s@example.com", "x"))

    got = seen.get(f"/api/harness/machines/{runner.pk}/?hours=1")
    assert got.status_code == 200
    assert all(not t["title"] and not t["session_id"] for t in got.json()["turns"])
    assert stranger.get("/api/harness/machines/").json()["machines"] == []
    assert stranger.get(f"/api/harness/machines/{runner.pk}/").status_code == 404
    assert _post(seen, runner, [_sample(ago_min=9)]).status_code == 404, "only the box speaks for itself"


def test_a_machine_that_is_gone_keeps_its_history_while_there_is_any(cloud):
    *_, runner, client = cloud
    _post(client, runner, [_sample(ago_min=30)])
    Runner.objects.filter(pk=runner.pk).update(status=Runner.RETIRED)
    (m,) = client.get("/api/harness/machines/?hours=1").json()["machines"]
    assert m["runners"][0]["status"] == "retired" and m["expected_minutes"] == 0
    assert client.get("/api/harness/machines/?hours=0.2").json()["machines"] == []


def test_the_range_is_bounded_and_old_rows_go(cloud):
    *_, runner, client = cloud
    assert client.get("/api/harness/machines/?hours=0").status_code == 422
    assert client.get("/api/harness/machines/?hours=721").status_code == 422
    MachineSample.objects.create(runner=runner, at=timezone.now() - dt.timedelta(days=31))
    MachineSample.objects.create(runner=runner, at=timezone.now())
    assert machine_samples.prune() == 1 and MachineSample.objects.count() == 1
    span = dt.timedelta(days=30)
    assert machine_samples.step_for(timezone.now() - span, timezone.now()) == 10800


def test_a_fleets_stopped_spare_is_a_spare_not_a_silent_machine(cloud):
    user, ws, *_, runner, client = cloud
    accounts = RunnerAccountList.objects.create(name="aws", workspace=ws, owner=user)
    fleet = RunnerFleet.objects.create(name="dimagi-fleet-1", workspace=ws, owner=user, region="us-east-1",
                                       group_name="g", account_list=accounts, status=RunnerFleet.ACTIVE)
    Runner.objects.filter(pk=runner.pk).update(
        fleet=fleet, instance_id="i-1", power=Runner.POWER_STOPPED,
        last_heartbeat_at=timezone.now() - dt.timedelta(days=1))
    (m,) = client.get("/api/harness/machines/").json()["machines"]
    assert m["state"] == "spare"
    assert client.get("/api/harness/machines/i-1/").json()["machine"]["state"] == "spare"
    Runner.objects.filter(pk=runner.pk).update(power=Runner.POWER_ON)
    (m,) = client.get("/api/harness/machines/").json()["machines"]
    assert m["state"] == "silent"


def test_what_a_box_warned_of_is_in_canopys_own_log(cloud, caplog):
    """The box's journal dies with the box. Not from a person's computer, nor a box for sensitive data."""
    *_, runner, client = cloud
    warned = [{"where": "cloud_runner.py:7", "said": "warn: could not stage hal's login", "error": "OSError", "count": 3}]

    def send():
        caplog.clear()
        resp = client.post(f"/api/harness/runners/{runner.pk}/machine-samples", {"samples": [], "warnings": warned},
                           content_type="application/json")
        assert resp.status_code == 200, resp.content
        return [(r.getMessage(), r.runner, r.where, r.error, r.count) for r in caplog.records if r.name == "canopy.runner"]

    assert send() == [("warn: could not stage hal's login", runner.name, "cloud_runner.py:7", "OSError", 3)]
    Runner.objects.filter(pk=runner.pk).update(capabilities={"data_mode": "sensitive_data"})
    assert send() == []
    Runner.objects.filter(pk=runner.pk).update(capabilities={}, kind=Runner.EMDASH)
    assert send() == []
