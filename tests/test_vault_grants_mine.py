"""GET /api/vault-grants/mine: every vault I manage where someone or some machine waits.

The read behind the one-passkey "Grant every pending" page. Each row's `pending` is exactly
what the vault's own Grant pending wraps to (`GET …/vault/zk`'s `pending`), so the page can
never grant more than the per-vault button would.
"""
from __future__ import annotations

import os

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.test import Client

from apps.passkeys.testing import grant_step_up
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.vault_zk import ref
from tests import test_canopy_vault_zk as base
from tests.test_canopy_vault_zk import (
    ZK,
    _add_passkey,
    _editor_with_a_key,
    _enable,
    _make_keyset,
    _ws_vault,
    device_wrap,
    member_wrap,
    recovery_wrap,
)

pytestmark = pytest.mark.django_db

MINE = "/api/vault-grants/mine"

#: The vault tests' agent, machine and owner (a fixture).
fleet = base.fleet


def _rows(client) -> dict:
    res = client.get(MINE)
    assert res.status_code == 200, res.content
    return {r["name"]: r for r in res.json()["vaults"]}


def test_a_vault_whose_machine_waits_is_listed_with_exactly_its_pending(fleet):
    # The first key went to me alone: the machine that read the kv-0 values now waits.
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    row = _rows(fleet.client)["eva"]
    assert row["kind"] == "agent" and row["agent"] == "eva" and row["kv"] == 1
    assert row["can_grant"] is True and row["reason"] == "" and row["granters"] == ["jj@dimagi.com"]
    assert row["pending"] == fleet.client.get(ZK).json()["pending"]
    assert [(p["kind"], p["target"]) for p in row["pending"]] == [("device", str(fleet.device.pk))]


def test_nothing_is_listed_once_everyone_holds_a_copy(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    res = fleet.client.post(f"{ZK}/wraps", data={"kv": 1, "wraps": [device_wrap(fleet)]},
                            content_type="application/json")
    assert res.status_code == 200, res.content
    assert _rows(fleet.client) == {}


def test_a_vault_with_no_key_yet_is_not_listed(fleet):
    # kv 0: every value is sealed to every reader, so nobody waits.
    assert _rows(fleet.client) == {}


def test_a_manager_without_a_copy_is_told_why_and_who_can(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    other = get_user_model().objects.create_user(username="ow", email="ow@dimagi.com")
    WorkspaceMembership.objects.create(workspace=fleet.ws, user=other, role=WorkspaceMembership.OWNER)
    _make_keyset(other, _add_passkey(other, "ow-cred").credential_id)
    c = Client()
    c.force_login(other)
    grant_step_up(c)
    row = _rows(c)["eva"]
    assert row["can_grant"] is False and row["reason"] == "no_copy" and row["granters"] == ["jj@dimagi.com"]
    # The owner, holding a copy, sees the new owner waiting too.
    mine = _rows(fleet.client)["eva"]
    assert {(p["kind"], p["target"]) for p in mine["pending"]} == {
        ("device", str(fleet.device.pk)), ("member", str(other.pk))}


def test_a_member_who_does_not_manage_the_vault_sees_nothing(fleet):
    assert _enable(fleet, wraps=[member_wrap(fleet), recovery_wrap(fleet)]).status_code == 200
    ed, _ = _editor_with_a_key(fleet, name="edg")
    c = Client()
    c.force_login(ed)
    assert _rows(c) == {}


def test_a_workspace_vault_with_someone_waiting_is_listed(fleet):
    vid = _ws_vault(fleet)
    assert fleet.client.post(f"/api/vaults/{vid}/attachments", data={"agent": "eva"},
                             content_type="application/json").status_code == 200
    binding, vk = fleet.client.get(f"/api/vaults/{vid}/zk").json()["agent_id"], os.urandom(32)
    mem = {"kind": "member", "target": str(fleet.user.pk), "wrap": ref.wrap_ecdh_es(
        vk, fleet.member_priv.public_key(), ref.member_info(binding, 1, str(fleet.user.pk)),
        ec.generate_private_key(ec.SECP256R1()), os.urandom(12))}
    rec = {"kind": "recovery", "target": None,
           "wrap": ref.wrap_recovery(vk, binding, 1, os.urandom(32), os.urandom(16), os.urandom(12))}
    res = fleet.client.post(f"/api/vaults/{vid}/zk/enable", content_type="application/json",
                            data={"kv": 1, "wraps": [mem, rec], "values": []})
    assert res.status_code == 200, res.content
    row = _rows(fleet.client)["Shared"]
    assert row["kind"] == "workspace" and row["vault_id"] == vid and row["agent"] is None
    assert row["can_grant"] is True
    assert row["pending"] == fleet.client.get(f"/api/vaults/{vid}/zk").json()["pending"]
    assert [p["kind"] for p in row["pending"]] == ["device"]


def test_it_needs_a_signed_in_person():
    assert Client().get(MINE).status_code in (401, 403)


def test_the_page_address_is_personal_and_on_the_public_base_url(settings):
    from apps.agents.credentials import grant_waits

    settings.CANOPY_PUBLIC_BASE_URL = "https://labs.example.org/canopy/"
    assert grant_waits.grants_url() == "https://labs.example.org/canopy/settings/vault-grants"
