"""`account_menu.0004_copy_menus`: every person's menu, spread over three apps before, becomes one `AccountMenu` with
what was in it, in their order, and the agents they kept under an item.

A data migration's test: delete it in a later PR once a deploy has run the migration (CLAUDE.md)."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from apps.harness.models import Runner
from apps.workspaces.models import Workspace

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.needs_migrations]

BEFORE = [("account_menu", "0003_account_menu"), ("workspace_apps", "0008_app_menu_pins"),
          ("local_apps", "0006_menu_choice")]
AFTER = [("account_menu", "0004_copy_menus")]
MENU = [{"key": "voice-session", "label": "Voice assistant", "path": "/listen/voice", "pick": "agent",
         "shown_when": "voice_session", "links": []},
        {"key": "notes", "label": "Notes", "path": "/listen", "pick": "", "links": []}]


def _migrate(target):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(target)
    return executor.loader.project_state(target).apps


def test_each_persons_menu_is_copied_in_their_order_with_their_choices():
    old = _migrate(BEFORE)
    jj = User.objects.create(username="jj", email="jj@example.com")
    gina = User.objects.create(username="gina", email="gina@example.com")
    ws = Workspace.objects.create(slug="fam", display_name="Fam", created_by=jj)
    laptop = Runner.objects.create(name="mac", kind=Runner.EMDASH, owner=jj)
    template = old.get_model("workspace_apps", "AppTemplate").objects.create(key="meeting-assistant", name="Meeting")
    home = old.get_model("workspace_apps", "AppInstallation").objects.create(
        workspace_id=ws.slug, key="home", template=template, name="Home")
    sub = old.get_model("local_apps", "LocalAppSubmission").objects.create(
        key="meeting-assistant", version="1", sha256="x", size=1, workspace_id=ws.slug,
        manifest={"settings": {"voice_session": {"type": "bool", "default": False}}, "menu": MENU})
    installs = old.get_model("local_apps", "LocalAppInstallation")
    installs.objects.create(user_id=jj.pk, runner_id=laptop.pk, template=template, accepted=sub, accepted_digest="d",
                            settings={"voice_session": True})
    installs.objects.create(user_id=gina.pk, runner_id=laptop.pk, template=template, accepted=sub, accepted_digest="d",
                            settings={"voice_session": False})
    old.get_model("workspace_apps", "AppMenuPin").objects.create(user_id=jj.pk, installation=home)
    old.get_model("local_apps", "LocalAppMenuChoice").objects.create(
        user_id=jj.pk, app="meeting-assistant", item="voice-session", agents=[{"workspace": "fam", "slug": "bailey"}])
    # jj put Home first and took Notes (which has no switch) out.
    old.get_model("account_menu", "AccountMenuOrder").objects.create(
        user_id=jj.pk, ids=["workspace:fam:home"], hidden=["local:meeting-assistant:notes"])

    menus = _migrate(AFTER).get_model("account_menu", "AccountMenu")
    assert menus.objects.get(user_id=jj.pk).entries == [
        {"id": "workspace:fam:home", "show": None},
        {"id": "store:meeting-assistant:voice-session", "show": ["agent:fam/bailey"]},
    ]
    # Gina's switch was off, so only the item with no switch was in her menu.
    assert menus.objects.get(user_id=gina.pk).entries == [{"id": "store:meeting-assistant:notes", "show": None}]
    _migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
