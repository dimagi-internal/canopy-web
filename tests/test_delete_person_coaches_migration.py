"""`canopy_sessions.0077_delete_person_coaches`: coaching is an agent's role, so every role a person held goes
(live or revoked) and every agent's role stays, before 0078/0079 require the agent and drop the person column.

A data migration's test: delete it in a later PR once a deploy has run the migration (CLAUDE.md)."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from apps.workspaces.models import Workspace

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.needs_migrations]

BEFORE = [("canopy_sessions", "0076_session_housekeeping")]
AFTER = [("canopy_sessions", "0079_drop_coaching_role_user")]


def _migrate(target):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(target)
    return executor.loader.project_state(target).apps


def test_only_the_agent_coaches_remain():
    old = _migrate(BEFORE)
    # canopy_sessions walks back (with whatever depends on it); users and workspaces stay current.
    owner = User.objects.create(username="jj", email="jj@example.com")
    director = User.objects.create(username="md", email="md@example.com")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    # The agent through the walked-back state's own model: walking canopy_sessions back also walks back
    # every agents migration after it, so the current Agent model can name columns that are not there.
    trellis = old.get_model("agents", "Agent").objects.create(slug="trellis-m", name="Trellis",
                                                               owner_id=owner.pk, workspace_id=ws.pk)
    roles = old.get_model("canopy_sessions", "CoachingRole")
    roles.objects.create(workspace_id=ws.slug, agent_id=trellis.pk, granted_by_id=owner.pk)
    roles.objects.create(workspace_id=ws.slug, user_id=director.pk, granted_by_id=owner.pk)
    roles.objects.create(workspace_id=ws.slug, user_id=owner.pk, revoked_at=timezone.now())     # revoked: goes too

    roles = _migrate(AFTER).get_model("canopy_sessions", "CoachingRole")
    assert list(roles.objects.values_list("agent__slug", flat=True)) == ["trellis-m"]
    assert "user" not in {f.name for f in roles._meta.get_fields()}
    _migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
