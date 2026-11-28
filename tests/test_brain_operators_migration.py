"""`brain.0027_learner_operators` keeps every learner's one operator as the first of its operators.

A data migration's test: delete it in a later PR once a deploy has run the migration (CLAUDE.md)."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from apps.agents.models import Agent
from apps.workspaces.models import Workspace

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.needs_migrations]

BEFORE = [("brain", "0026_session_triage")]
AFTER = [("brain", "0027_learner_operators")]


def _migrate(target):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(target)
    return executor.loader.project_state(target).apps


def test_a_learner_s_operator_becomes_its_first_operator():
    old = _migrate(BEFORE)
    # Only brain walks back: the other apps' tables stay current, so their current models write them.
    owner = User.objects.create(username="jj", email="jj@example.com")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    ada = Agent.objects.create(slug="ada-m", name="Ada", owner=owner, workspace=ws)
    learners = old.get_model("brain", "BrainCapability")
    learners.objects.create(slug="with-one", name="With", purpose_class="system", operator_id=ada.pk)
    learners.objects.create(slug="with-none", name="None", purpose_class="system")

    learners = _migrate(AFTER).get_model("brain", "BrainCapability")
    assert list(learners.objects.get(slug="with-one").operators.values_list("slug", flat=True)) == ["ada-m"]
    assert not learners.objects.get(slug="with-none").operators.exists()
    _migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
