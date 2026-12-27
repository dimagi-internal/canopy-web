"""Where a cloud machine's disk goes, by agent and session: kept, compared, and who is named."""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.harness.models import MachineSample, Runner
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.midturn import midturn_ctx

pytestmark = pytest.mark.django_db(transaction=True)
GB = 1024


@built_once
def cloud():
    user, ws, agent, session, runner = midturn_ctx()
    Runner.objects.filter(pk=runner.pk).update(kind=Runner.CLOUD)
    client = Client()
    client.force_login(user)
    return ws, agent, session, runner, client


def _use(agent, session, gb, **extra):
    return {"took_s": 90, "agents": [
        {"agent": agent.slug, "sessions_mb": gb * GB, "caches_mb": 2 * GB, "other_mb": GB},
        {"agent": "of-another-workspace", "sessions_mb": GB, "caches_mb": 0, "other_mb": 0}],
        "sessions": [{"session": str(session.pk), "agent": agent.slug, "mb": gb * GB},
                     {"session": str(uuid.UUID(int=7)), "agent": "of-another-workspace", "mb": GB}],
        "session_count": 40, "shared_mb": 3 * GB, "folders": [{"name": "/tmp", "mb": GB}], **extra}


def _send(client, runner, ago_min, use=None, used_gb=30):
    at = (timezone.now() - dt.timedelta(minutes=ago_min)).timestamp()
    sample = {"at": at, "disk_total_mb": 100 * GB, "disk_free_mb": (100 - used_gb) * GB}
    got = client.post(f"/api/harness/runners/{runner.pk}/machine-samples",
                      {"samples": [{**sample, **({"disk_use": use} if use else {})}]}, content_type="application/json")
    assert got.json() == {"kept": 1}, got.content


def _disk(client, runner, hours=6):
    return client.get(f"/api/harness/machines/{runner.pk}/?hours={hours}").json()["disk"]


def test_a_machine_says_what_fills_its_disk_and_what_grew(cloud):
    ws, agent, session, runner, client = cloud
    _send(client, runner, 200, _use(agent, session, 5))
    _send(client, runner, 5, _use(agent, session, 12))
    _send(client, runner, 1)                                       # most samples carry no measurement
    assert MachineSample.objects.filter(disk_use__isnull=True).count() == 1
    disk = _disk(client, runner)
    assert disk["agents"] == [
        {"agent": agent.slug, "mb": 15 * GB, "sessions_mb": 12 * GB, "caches_mb": 2 * GB, "temp_mb": 0, "other_mb": GB,
         "change_mb": 7 * GB},
        {"agent": "", "mb": GB, "sessions_mb": GB, "caches_mb": 0, "temp_mb": 0, "other_mb": 0, "change_mb": 0}]
    mine, theirs = disk["sessions"]
    assert (mine["session_id"], mine["workspace"], mine["title"]) == (str(session.pk), ws.slug, session.title)
    assert (mine["agent"], mine["mb"], mine["change_mb"]) == (agent.slug, 12 * GB, 7 * GB)
    assert theirs == {"session_id": None, "workspace": "", "title": "", "agent": "", "mb": GB, "change_mb": 0}
    # The parts add up to what is used: 16 agents' + 3 shared + 1 /tmp + 10 the rest.
    assert (disk["used_mb"], disk["shared_mb"], disk["rest_mb"]) == (30 * GB, 3 * GB, 10 * GB)
    assert disk["lines"] == [agent.slug] and [p["mb"] for p in disk["points"]] == [[8 * GB], [15 * GB]]
    (m,) = client.get("/api/harness/machines/").json()["machines"]
    assert m["disk_largest"] == [{"name": agent.slug, "mb": 15 * GB}]


def test_temporary_files_and_the_machines_other_runners_are_named(cloud):
    _ws, agent, session, runner, client = cloud
    use = _use(agent, session, 5, other_runners_mb=4 * GB)
    use["agents"][0]["temp_mb"] = 6 * GB
    _send(client, runner, 5, use)
    disk = _disk(client, runner)
    assert disk["agents"][0]["temp_mb"] == 6 * GB and disk["agents"][0]["mb"] == 14 * GB
    # 14 + 1 agents', 3 shared, 1 /tmp, 4 another runner's: 7 of 30 left unnamed.
    assert (disk["other_runners_mb"], disk["rest_mb"]) == (4 * GB, 7 * GB)


def test_a_runner_the_caller_sees_is_not_counted_among_the_others_too():
    from apps.harness import machine_disk
    mine, theirs = ({"shared_mb": n, "agents": [{"agent": "a", "sessions_mb": 0, "caches_mb": 0, "other_mb": 0}]}
                    for n in (30, 12))
    assert machine_disk.unseen_mb([{**mine, "other_runners_mb": 12}]) == 12
    assert machine_disk.unseen_mb([{**mine, "other_runners_mb": 12}, {**theirs, "other_runners_mb": 30}]) == 0
    assert machine_disk.unseen_mb([mine]) == 0          # a runner that does not say yet


def test_nothing_measured_is_said_so_and_one_measurement_compares_with_nothing(cloud):
    _ws, agent, session, runner, client = cloud
    _send(client, runner, 30)
    assert _disk(client, runner) is None
    _send(client, runner, 5, _use(agent, session, 5, partial=True))
    disk = _disk(client, runner)
    assert disk["partial"] and disk["compared_to"] is None and disk["agents"][0]["change_mb"] is None


def test_a_session_the_reader_may_not_open_is_counted_and_not_named(cloud):
    ws, agent, session, runner, client = cloud
    _send(client, runner, 5, _use(agent, session, 5))
    member = get_user_model().objects.create_user("m@example.com", "m@example.com", "x")
    WorkspaceMembership.objects.create(workspace=ws, user=member, role="viewer")
    theirs = Client()
    theirs.force_login(member)
    disk = _disk(theirs, runner)
    assert disk["agents"][0]["agent"] == agent.slug
    assert disk["sessions"][0] == {"session_id": None, "workspace": "", "title": "", "agent": agent.slug,
                                   "mb": 5 * GB, "change_mb": None}
