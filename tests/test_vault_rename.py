"""A workspace vault is renamed in place (`PATCH /api/vaults/{id}`, `workspace_vaults.rename`).

Its values and key copies are bound to its id, so a new name re-seals nothing; the one
record keyed by its name, an agent's read (`<vault name>/<secret>`), moves with it.
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from apps.agents.credentials import vault_members, workspace_vaults
from apps.agents.models import Agent, AgentCredentialRead, Vault
from apps.events.models import SettingChange
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = [pytest.mark.django_db]


@built_once
def setup():
    User = get_user_model()
    owner = User.objects.create_user(username="own", email="own@example.com", password="x")
    member = User.objects.create_user(username="mem", email="mem@example.com", password="x")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=ws, user=member, role=WorkspaceMembership.EDITOR)
    vault = workspace_vaults.create(ws, "ec2 Claude credentials", by=owner)
    vault_members.add_member(vault, member, role=vault_members.MEMBER, by=owner)
    workspace_vaults.create(ws, "Other", by=owner)
    clients = {}
    for name, user in (("owner", owner), ("member", member)):
        c = Client()
        c.force_login(user)
        clients[name] = c
    return {"ws": ws, "vault": vault, "user": owner, **clients}


def _rename(client, vault, name):
    return client.patch(f"/api/vaults/{vault.pk}", data={"name": name}, content_type="application/json")


def test_a_manager_renames_it_and_the_change_is_audited(setup):
    res = _rename(setup["owner"], setup["vault"], "  dimagi credentials ")
    assert res.status_code == 200, res.content
    assert res.json()["name"] == "dimagi credentials"
    setup["vault"].refresh_from_db()
    assert setup["vault"].name == "dimagi credentials"
    assert SettingChange.objects.filter(path=f"/api/vaults/{setup['vault'].pk}").exists()


def test_a_member_who_does_not_manage_it_cannot(setup):
    assert _rename(setup["member"], setup["vault"], "mine").status_code == 403
    setup["vault"].refresh_from_db()
    assert setup["vault"].name == "ec2 Claude credentials"


def test_a_name_another_vault_in_the_workspace_has_is_refused(setup):
    res = _rename(setup["owner"], setup["vault"], "Other")
    assert res.status_code == 409 and "already has a vault called Other" in res.json()["detail"]
    assert _rename(setup["owner"], setup["vault"], "   ").status_code == 422


def test_its_log_keeps_the_agent_reads_made_under_the_old_name(setup):
    agent = Agent.objects.create(slug="vault-rename-bot", name="Bot", workspace=setup["ws"], owner=setup["user"])
    AgentCredentialRead.objects.create(agent=agent, name="ec2 Claude credentials/gog-token")
    elsewhere = Workspace.objects.create(slug="other-org", display_name="Other org", created_by=setup["user"])
    stranger = Agent.objects.create(slug="vault-rename-stranger", name="S", workspace=elsewhere, owner=setup["user"])
    # Another organisation's vault of the same name is not this one: its reads stay.
    AgentCredentialRead.objects.create(agent=stranger, name="ec2 Claude credentials/gog-token")
    workspace_vaults.rename(setup["vault"], "dimagi credentials")
    assert AgentCredentialRead.objects.get(agent=agent).name == "dimagi credentials/gog-token"
    assert AgentCredentialRead.objects.get(agent=stranger).name == "ec2 Claude credentials/gog-token"
    assert Vault.objects.get(pk=setup["vault"].pk).name == "dimagi credentials"
