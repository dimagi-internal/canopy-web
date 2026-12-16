"""`connections.0021_app_audience` gives each Google app its audience: the one marked for AI agents (the retired
`agent_client` option) becomes the agents app, any other the people app; other providers keep none.

A data migration's test: delete it in a later PR once a deploy has run the migration (CLAUDE.md)."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from apps.workspaces.models import Workspace

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.needs_migrations]

BEFORE = [("connections", "0020_grant_tool_classes")]
AFTER = [("connections", "0021_app_audience")]


def _migrate(target):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(target)
    return executor.loader.project_state(target).apps


def test_the_marked_google_app_is_for_agents_and_any_other_for_people():
    old = _migrate(BEFORE)
    owner = User.objects.create(username="jj", email="jj@example.com")
    for slug in ("marked", "plain"):
        Workspace.objects.create(slug=slug, display_name=slug, created_by=owner)
    apps = old.get_model("connections", "ConnectionApp")
    apps.objects.create(workspace_id="marked", provider="google", client_id="g1",
                        options={"agent_client": True, "allowed_domains": "dimagi.com"})
    apps.objects.create(workspace_id="plain", provider="google", client_id="g2", options={})
    apps.objects.create(workspace_id="plain", provider="salesforce", client_id="s", options={"login_url": "x"})

    apps = _migrate(AFTER).get_model("connections", "ConnectionApp")
    got = {(a.workspace_id, a.provider): (a.audience, a.options) for a in apps.objects.all()}
    assert got == {("marked", "google"): ("agents", {"allowed_domains": "dimagi.com"}),
                   ("plain", "google"): ("people", {}),
                   ("plain", "salesforce"): ("", {"login_url": "x"})}
    _migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
