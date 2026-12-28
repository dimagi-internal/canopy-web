"""A runner learns which agents were DELETED, so their plugins leave its machine, and never
mistakes one it merely cannot see for one that is gone."""
from __future__ import annotations

import importlib
import types

import pytest
from django.apps import apps as django_apps
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, DeletedAgent
from apps.events.models import SettingChange
from apps.harness.models import Runner
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def world():
    olive, stranger = _user("olive"), _user("stranger")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=olive)
    other = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=stranger)
    WorkspaceMembership.objects.create(workspace=ws, user=olive, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=other, user=stranger, role=WorkspaceMembership.OWNER)
    box = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, owner=olive, workspace=ws,
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    return types.SimpleNamespace(olive=olive, stranger=stranger, ws=ws, other=other, box=box)


def _client(user) -> Client:
    c = Client()
    c.force_login(user)
    return c


def _agent(slug, ws, owner):
    return Agent.objects.create(slug=slug, name=slug, workspace=ws, owner=owner)


def _delete(slug, by):
    assert _client(by).delete(f"/api/agents/{slug}/").status_code == 204


def _gone(world, *slugs, by=None):
    r = _client(by or world.olive).get(f"/api/harness/runners/{world.box.pk}/deleted-agents", {"slug": slugs})
    assert r.status_code == 200, r.content
    return r.json()


def test_only_a_deleted_agent_is_named(world):
    _agent("gone", world.ws, world.olive)
    _agent("here", world.ws, world.olive)
    _delete("gone", world.olive)
    # `canopy` was never an agent: not an agent is not deleted.
    assert _gone(world, "gone", "here", "canopy") == ["gone"]
    assert _gone(world, "here") == []     # one the box did not name is not told


def test_an_agent_of_a_workspace_the_runner_does_not_serve_is_not_named(world):
    _agent("theirs", world.other, world.stranger)
    _agent("theirs-too", world.other, world.stranger)
    _delete("theirs", world.stranger)
    assert _gone(world, "theirs", "theirs-too") == []


def test_a_moved_agent_or_one_made_again_is_not_deleted(world):
    moved = _agent("moved", world.ws, world.olive)
    Agent.objects.filter(pk=moved.pk).update(workspace=world.other)
    _agent("again", world.ws, world.olive)
    _delete("again", world.olive)
    assert _gone(world, "moved", "again") == ["again"]
    again = _agent("again", world.ws, world.olive)
    assert _gone(world, "again") == []
    # Even when it is made again where this runner cannot see it.
    Agent.objects.filter(pk=again.pk).update(workspace=world.other)
    assert _gone(world, "again") == []


def test_an_agent_deleted_twice_is_deleted(world):
    for _ in range(2):
        _agent("twice", world.ws, world.olive)
        _delete("twice", world.olive)
    assert _gone(world, "twice") == ["twice"]
    assert DeletedAgent.objects.filter(slug="twice").count() == 1


def test_only_the_runners_own_login_asks(world):
    r = _client(world.stranger).get(f"/api/harness/runners/{world.box.pk}/deleted-agents", {"slug": ["x"]})
    assert r.status_code == 404


def test_agents_deleted_before_the_record_was_kept_are_read_from_the_settings_log(world):
    """Migration 0182. Delete with it once it has deployed."""
    for slug in ("old", "back"):
        _agent(slug, world.ws, world.olive)
        _delete(slug, world.olive)
    _agent("back", world.ws, world.olive)
    DeletedAgent.objects.all().delete()
    SettingChange.objects.create(operation="delete_agent", method="DELETE", target="unknown", summary="x",
                                 changes=[{"scope": "more", "before": None, "after": "9 more rows"}])
    importlib.import_module("apps.agents.migrations.0182_backfill_deleted_agents").backfill(django_apps, None)
    assert list(DeletedAgent.objects.values_list("slug", "workspace_id")) == [("old", "connect")]
