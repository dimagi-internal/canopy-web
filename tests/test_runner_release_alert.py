"""A runner release that is out without some platform reaches the agent that keeps canopy running."""
from __future__ import annotations

import io
import json
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from django.core import mail
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness import runner_releases as rel
from apps.harness.alerts import runner_release as src
from apps.harness.models import RepairAgent
from apps.products.models import Product
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.repair_agent import looks_into_failures

SHA = "a" * 40


@pytest.fixture
def release(settings, monkeypatch):
    """`out` is the platforms the manifest names; None is no manifest; an exception is what storage raises."""
    state = {"out": list(rel.PLATFORMS), "reads": 0}
    settings.CANOPY_RUNNER_RELEASES_BUCKET = "releases-bucket"
    settings.RUNNER_CODE_SHA = SHA
    settings.RUNNER_CODE_COMMITTED_AT = int((timezone.now() - timedelta(hours=2)).timestamp())

    class S3:
        def get_object(self, Bucket, Key):  # noqa: N803 — boto3's names
            state["reads"] += 1
            if isinstance(state["out"], Exception):
                raise state["out"]
            entry = {"installer": {"file": "x.dmg", "sha256": "0", "size": 1}}
            return {"Body": io.BytesIO(json.dumps({"sha": SHA, "artifacts": dict.fromkeys(state["out"], entry)}).encode())}

    monkeypatch.setattr(rel, "_client", S3)
    monkeypatch.setattr(alerts, "SOURCES", ["apps.harness.alerts.runner_release"])
    monkeypatch.setattr(alerts, "send_to_user", lambda *a, **k: pytest.fail("nobody is told"))
    return state


@pytest.fixture
def keeper(db, django_user_model):
    owner = django_user_model.objects.create_user(username="o", email="o@dimagi.com", password="x")
    own = django_user_model.objects.create_user(username="fixer", email="fixer@dimagi-ai.com", password="x")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=ws, user=own, role=WorkspaceMembership.EDITOR)
    Product.objects.create(slug="canopy", name="canopy", workspace=ws, built_in=True)
    return looks_into_failures(Agent.objects.create(slug="fixer", name="Fixer", email=own.email, workspace=ws, owner=owner, user=own))


def _s3_said(status):
    return ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject")


def test_a_release_without_a_mac_version_names_it_to_the_agent_and_closes_when_it_comes(release, keeper):
    release["out"] = ["windows-x86_64", "macos-x86_64"]
    alerts.tick()
    a = Alert.objects.get()
    assert a.handler_agent == keeper and a.handler_user is None
    assert a.title == "No Canopy update to install for macOS (Apple silicon)" and SHA in a.details
    assert mail.outbox == []

    release["out"] = list(rel.PLATFORMS)
    alerts.tick(timezone.now() + timedelta(minutes=1))
    a.refresh_from_db()
    assert a.status == Alert.RESOLVED


@pytest.mark.parametrize("status", [403, 404])
def test_no_release_at_all_is_every_platform(release, keeper, status):
    release["out"] = _s3_said(status)
    assert src.reconcile(timezone.now())[0].fingerprint == " ".join(rel.PLATFORMS)


@pytest.mark.parametrize("silence", [_s3_said(503), EndpointConnectionError(endpoint_url="s3")])
def test_storage_not_answering_neither_raises_nor_closes_it(release, keeper, silence):
    release["out"] = silence
    alerts.tick()
    assert not Alert.objects.exists()
    release["out"] = ["windows-x86_64"]
    alerts.tick()
    release["out"] = silence
    alerts.tick(timezone.now() + timedelta(minutes=1))
    assert Alert.objects.get().status == Alert.OPEN


def test_a_release_still_being_built_is_given_time(release, keeper, settings):
    release["out"] = _s3_said(404)
    settings.RUNNER_CODE_COMMITTED_AT = int((timezone.now() - timedelta(hours=1)).timestamp())
    assert src.reconcile(timezone.now()) == []


def _releases_every_80_minutes(settings, release, hours, *, building=30, lacking=("macos-arm64",)):
    """Tick every 5 minutes while a new version comes every 80, each `building` for a while and then out without
    `lacking`. The minutes after the first commit at which the alert was open, and what it named then."""
    start, seen = timezone.now(), {}
    for minute in range(0, hours * 60, 5):
        n, age = divmod(minute, 80)
        settings.RUNNER_CODE_SHA = f"{n:040x}"
        settings.RUNNER_CODE_COMMITTED_AT = int((start + timedelta(minutes=80 * n)).timestamp())
        release["out"] = _s3_said(404) if age < building else [p for p in rel.PLATFORMS if p not in lacking]
        alerts.tick(start + timedelta(minutes=minute, seconds=1))
        for a in Alert.objects.filter(status=Alert.OPEN):
            seen[minute] = a.fingerprint
    return seen


def test_a_platform_no_release_has_is_counted_from_the_first_that_lacked_it_and_stays_open(release, keeper, settings):
    seen = _releases_every_80_minutes(settings, release, 8)
    assert seen == dict.fromkeys(range(90, 480, 5), "macos-arm64")
    assert Alert.objects.get().occurrences == 1


def test_releases_that_all_come_out_whole_raise_nothing_however_often_they_come(release, keeper, settings):
    assert _releases_every_80_minutes(settings, release, 8, building=60, lacking=()) == {}


def test_a_new_release_still_being_built_does_not_close_it(release, keeper, settings):
    release["out"] = ["windows-x86_64", "macos-x86_64"]
    alerts.tick()
    settings.RUNNER_CODE_SHA = "b" * 40
    settings.RUNNER_CODE_COMMITTED_AT = int(timezone.now().timestamp())
    release["out"] = _s3_said(404)
    alerts.tick(timezone.now() + timedelta(minutes=1))
    a = Alert.objects.get()
    assert a.status == Alert.OPEN and a.fingerprint == "macos-arm64"
    release["out"] = list(rel.PLATFORMS)
    alerts.tick(timezone.now() + timedelta(minutes=2))
    a.refresh_from_db()
    assert a.status == Alert.RESOLVED


def test_a_deployment_without_releases_raises_nothing(release, keeper, settings):
    settings.CANOPY_RUNNER_RELEASES_BUCKET = ""
    assert src.reconcile(timezone.now()) == []


def test_with_nobody_to_give_it_to_storage_is_not_read(release, keeper):
    RepairAgent.objects.all().delete()
    assert src.reconcile(timezone.now()) == [] and release["reads"] == 0


def test_the_agent_and_the_admins_can_dismiss_it_and_others_cannot(release, keeper, django_user_model):
    release["out"] = ["windows-x86_64"]
    alerts.tick()
    a = Alert.objects.get()
    member = django_user_model.objects.create_user(username="m", email="m@dimagi.com", password="x")
    WorkspaceMembership.objects.create(workspace_id="dimagi", user=member, role=WorkspaceMembership.EDITOR)
    for who, offered in ((keeper.user, ["open", "dismiss"]), (keeper.owner, ["open", "dismiss"]), (member, [])):
        assert [x.id for x in src.actions(a, who)] == offered
