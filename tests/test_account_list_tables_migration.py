"""`harness.0169_account_list_tables` + `0170_drop_credential_set`: every list is copied under
its own id into the account list's own table, with its vaults, and the runners and entries
that read it read the copy (fleets and fleet trees take the same `update`).

A data migration's test: delete it in a later PR once a deploy has run the migration (CLAUDE.md)."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.needs_migrations]

BEFORE = [("harness", "0168_runner_account_list")]
AFTER = [("harness", "0170_drop_credential_set")]


def _migrate(target):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(target)
    return executor.loader.project_state(target).apps


def test_each_list_its_vaults_and_everything_that_read_it_carry_over():
    old = _migrate(BEFORE)
    jj = User.objects.create(username="jj", email="jj@example.com")
    ws = old.get_model("workspaces", "Workspace").objects.create(slug="fam", display_name="Fam", created_by_id=jj.pk)
    vault = old.get_model("agents", "Vault").objects.create(workspace_id=ws.slug, kind="workspace", name="v")
    lst = old.get_model("harness", "RunnerAccountList").objects.create(name="jj accounts", workspace_id=ws.slug,
                                                                      owner_id=jj.pk)
    lst.vaults.add(vault)
    runner = old.get_model("harness", "Runner").objects.create(name="box", kind="cloud", owner_id=jj.pk,
                                                               workspace_id=ws.slug, credential_set_id=lst.pk)
    old.get_model("harness", "RunnerLogin").objects.create(credential_set_id=lst.pk, kind="token", key="k1",
                                                           name="ace")

    new = _migrate(AFTER)
    copy = new.get_model("harness", "RunnerAccountList").objects.get(pk=lst.pk)
    assert copy.name == "jj accounts" and copy.owner_id == jj.pk
    assert list(copy.vaults.values_list("pk", flat=True)) == [vault.pk]
    assert new.get_model("harness", "Runner").objects.get(pk=runner.pk).account_list_id == lst.pk
    [entry] = new.get_model("harness", "RunnerLogin").objects.all()
    assert (entry.account_list_id, entry.runner_id, entry.name) == (lst.pk, None, "ace")
    tables = connection.introspection.table_names()
    assert "harness_runnercredentialset" not in tables and "harness_runneraccountlist" in tables
