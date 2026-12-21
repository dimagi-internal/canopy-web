"""A new `gog-token` rings the runners (cloud boxes and laptops) that may run the agent, so each copies it into
gog now instead of at its 30-minute credentials pass (the timer stays the backstop).

Before this, a reconnected Google mailbox reached a cloud box only at that timer: the box
kept the revoked token, and the agent's turns there failed on `invalid_grant` meanwhile."""
from __future__ import annotations

from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent, AgentCredential
from apps.harness.models import Runner
from apps.realtime import groups
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db

FRAME = {"type": "runner.credentials_changed", "agent": "eva"}


@pytest.fixture
def fleet():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=owner)

    def runner(name, kind=Runner.CLOUD, *, by=owner, fresh=True):
        return Runner.objects.create(
            name=name, kind=kind, owner=by, workspace=ws, status=Runner.ONLINE,
            last_heartbeat_at=timezone.now() if fresh else timezone.now() - timezone.timedelta(days=1))

    return agent, owner, runner


def _store(agent, name="gog-token"):
    AgentCredential.objects.update_or_create(agent=agent, name=name,
                                             defaults={"value_zk": "zk1:x", "kv": 1})


def _frames(pub):
    return [(c.args[0], c.args[1]) for c in pub.call_args_list
            if c.args[1].get("type") == "runner.credentials_changed"]


def test_a_new_google_token_rings_each_online_cloud_box_that_may_run_the_agent(
        fleet, django_capture_on_commit_callbacks):
    agent, _owner, runner = fleet
    box = runner("cloud-1")
    with mock.patch("apps.realtime.groups.publish") as pub, \
            django_capture_on_commit_callbacks(execute=True):
        _store(agent)
    assert _frames(pub) == [(groups.runner_group(box.pk), FRAME)]


def test_a_laptop_runner_is_rung_too(fleet, django_capture_on_commit_callbacks):
    """A laptop's copy of the token used to be a sign-in made on it by hand; once that
    expired, the agent's email turns failed there while the cloud boxes kept working.
    It now takes canopy's token when rung (canopy_runner/cred_sync.py)."""
    agent, _owner, runner = fleet
    laptop = runner("laptop", Runner.EMDASH)
    with mock.patch("apps.realtime.groups.publish") as pub, \
            django_capture_on_commit_callbacks(execute=True):
        _store(agent)
    assert _frames(pub) == [(groups.runner_group(laptop.pk), FRAME)]


def test_computers_offline_boxes_and_boxes_that_may_not_run_it_are_left_alone(
        fleet, django_capture_on_commit_callbacks):
    agent, _owner, runner = fleet
    runner("computer", Runner.COMPUTER)   # no runner program to hear it
    runner("cloud-gone", fresh=False)     # the timer catches it when it is back
    stranger = User.objects.create_user("x", "x@example.com", "pw")
    runner("cloud-other", by=stranger)    # its owner is no admin of eva
    with mock.patch("apps.realtime.groups.publish") as pub, \
            django_capture_on_commit_callbacks(execute=True):
        _store(agent)
    assert _frames(pub) == []


def test_other_credentials_ring_nobody(fleet, django_capture_on_commit_callbacks):
    agent, _owner, runner = fleet
    runner("cloud-1")
    with mock.patch("apps.realtime.groups.publish") as pub, \
            django_capture_on_commit_callbacks(execute=True):
        _store(agent, name="SALESFORCE_TOKEN")
    assert _frames(pub) == []
