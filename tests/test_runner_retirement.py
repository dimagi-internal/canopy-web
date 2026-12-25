"""Retiring a runner (`apps/harness/retirement.py`): one retirement every path uses, one list of
what it does to every table pointing at a runner or its device key, and a sweep that removes
whatever any retired runner still holds.

What broke without it: each path removed its own subset, so destroyed fleet machines stayed
attached to the credential vault (31 of 36 "machines" on its page) with their copies listed as
keepers. And `GET …/vault-diagnosis` says why a box cannot open its credentials, which the box
itself can only report as "no copy".
"""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from django.apps import apps as django_apps
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.credentials import workspace_vaults
from apps.agents.models import Vault, VaultAttachment, VaultKeyWrap
from apps.canopy_sessions.models import Session, TransferRequest
from apps.harness import fleets, retirement
from apps.harness.models import (
    Runner,
    RunnerAccessToken,
    RunnerAssignment,
    RunnerDeviceKey,
    Turn,
    WorkspaceRunnerOrder,
)
from apps.harness.runner_vault_diagnosis import diagnose
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


# ── every table is decided ───────────────────────────────────────────────────

@pytest.mark.guard
def test_every_table_pointing_at_a_runner_or_its_key_has_a_rule():
    """A table added later that points at a runner or a device key must say what retiring the
    runner does to it (`retirement.RULES`): forgetting is how retired machines stayed in vaults."""
    targets = {django_apps.get_model("harness", "Runner"), django_apps.get_model("harness", "RunnerDeviceKey")}
    found = set()
    for model in django_apps.get_models():
        for f in model._meta.get_fields():
            if f.concrete and (f.many_to_one or f.one_to_one) and f.related_model in targets:
                found.add(f"{model._meta.label}.{f.name}")
    missing = sorted(found - set(retirement.RULES))
    assert not missing, f"say what retiring a runner does to these (retirement.RULES): {missing}"
    assert not sorted(set(retirement.RULES) - found), "RULES names a field that is gone"
    assert set(retirement.RULES.values()) <= {retirement.DELETE, retirement.WORK, retirement.KEEP}


# ── fixtures ─────────────────────────────────────────────────────────────────

@built_once
def w():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role=WorkspaceMembership.OWNER)
    box = Runner.objects.create(name="fleet-1-a", kind=Runner.CLOUD, owner=owner, workspace=ws,
                                capabilities={"serves": {"kind": "tree", "root": "dimagi"}})
    vault = workspace_vaults.create_for_runner(box, by=owner)
    Vault.objects.filter(pk=vault.pk).update(kv=1)
    vault.refresh_from_db()
    return {"owner": owner, "ws": ws, "box": box, "vault": vault}


def _key(runner, *, used=None, kind=RunnerDeviceKey.SOFTWARE, jkt=None) -> RunnerDeviceKey:
    return RunnerDeviceKey.objects.create(runner=runner, kind=kind, jkt=jkt or uuid.uuid4().hex,
                                          status=RunnerDeviceKey.ACTIVE, last_used_at=used)


def _copy(vault, key, kv=1, wrap=None):
    return VaultKeyWrap.objects.create(vault=vault, kv=kv, kind=VaultKeyWrap.DEVICE, device_key=key,
                                       wrap=wrap or {"alg": "ecdh-es", "ct": "x"})


def _member(w, name: str) -> Runner:
    m = Runner.objects.create(name=name, kind=Runner.CLOUD, owner=w["owner"], workspace=w["ws"],
                              capabilities={"serves": {"kind": "tree", "root": "dimagi"}})
    VaultAttachment.objects.create(vault=w["vault"], runner=m)
    return m


# ── retiring ─────────────────────────────────────────────────────────────────

def test_retire_removes_what_it_could_reach_and_keeps_who_it_is(w):
    box = w["box"]
    key = _key(box, used=timezone.now())
    _copy(w["vault"], key)
    RunnerAccessToken.objects.create(token_hash="h", runner=box, device_key=key,
                                     expires_at=timezone.now() + dt.timedelta(hours=1))
    WorkspaceRunnerOrder.objects.create(workspace=w["ws"], runner=box, rank=0)
    done = retirement.retire(box)
    box.refresh_from_db()
    assert box.status == Runner.RETIRED
    assert not VaultAttachment.objects.filter(runner=box).exists()
    assert not VaultKeyWrap.objects.filter(device_key=key).exists()
    assert not RunnerAccessToken.objects.filter(runner=box).exists()
    assert not WorkspaceRunnerOrder.objects.filter(runner=box).exists()
    assert RunnerDeviceKey.objects.filter(pk=key.pk, status=RunnerDeviceKey.ACTIVE).exists()   # identity kept
    assert done["vault_attachments"] == 1 and done["vault_copies"] == 1
    assert retirement.retire(box) == {}                                                       # idempotent


def test_retire_cancels_work_waiting_on_it(w):
    box, other = w["box"], _member(w, "fleet-1-b")
    session = Session.objects.create(workspace=w["ws"], title="t", created_by=w["owner"])
    turn = Turn.objects.create(prompt="x", status=Turn.QUEUED, pinned_runner=box, chat_session=session,
                               idempotency_key="k1")
    waiting = TransferRequest.objects.create(session=session, to_runner=box, requested_by=w["owner"])
    second = Session.objects.create(workspace=w["ws"], title="t2", created_by=w["owner"])
    elsewhere = TransferRequest.objects.create(session=second, to_runner=other, requested_by=w["owner"])
    done = retirement.retire(box)
    turn.refresh_from_db()
    waiting.refresh_from_db()
    elsewhere.refresh_from_db()
    assert turn.status == Turn.CANCELLED and done["pinned_turns_cancelled"] == 1
    assert waiting.status == TransferRequest.CANCELLED          # kept, as the record of the request
    assert elsewhere.status == TransferRequest.PENDING


def test_a_fleet_member_whose_machine_left_is_retired_the_same_way(w):
    m = _member(w, "fleet-1-gone")
    _copy(w["vault"], _key(m))
    fleets._retire_gone(m, timezone.now())
    m.refresh_from_db()
    assert m.status == Runner.RETIRED and m.power == Runner.POWER_STOPPED
    assert not VaultAttachment.objects.filter(runner=m).exists()
    assert not VaultKeyWrap.objects.filter(device_key__runner=m).exists()


def test_the_retire_route_goes_through_it(w):
    c = Client()
    c.force_login(w["owner"])
    RunnerAssignment.objects.filter(runner=w["box"]).delete()
    assert c.post(f"/api/harness/runners/{w['box'].pk}/retire").status_code == 200
    assert not VaultAttachment.objects.filter(runner=w["box"]).exists()


def test_the_sweep_clears_what_retired_runners_still_hold(w):
    """The 31 destroyed machines still attached to the credential vault, and their copies."""
    live = _member(w, "fleet-1-live")
    _copy(w["vault"], _key(live))
    gone = []
    for i in range(3):
        m = _member(w, f"fleet-1-old{i}")
        _copy(w["vault"], _key(m))
        Runner.objects.filter(pk=m.pk).update(status=Runner.RETIRED)   # retired by a path before this one
        gone.append(m)
    done = retirement.sweep()
    assert done["vault_attachments"] == 3 and done["vault_copies"] == 3
    assert not VaultAttachment.objects.filter(runner__in=gone).exists()
    assert VaultAttachment.objects.filter(runner=live).exists() and VaultKeyWrap.objects.filter(
        device_key__runner=live).exists()
    assert retirement.sweep() == {}


# ── why a box cannot open its credentials ─────────────────────────────────────

def test_the_diagnosis_finds_the_copy_on_another_key_than_the_one_the_box_signs_in_with(w):
    now = timezone.now()
    old = _key(w["box"], used=now - dt.timedelta(days=1), kind=RunnerDeviceKey.SOFTWARE)
    _key(w["box"], used=now, kind=RunnerDeviceKey.AWS_IAM, jkt="aws-now")
    _copy(w["vault"], old)
    [v] = diagnose(w["box"])
    assert v["serves_this_runner"] is True
    assert "holds no copy" in v["verdict"] and old.kind in v["verdict"]
    assert [k["proves_now"] for k in v["keys"]] == [False, True]


def test_the_diagnosis_says_ok_when_the_signing_key_holds_a_current_copy(w):
    k = _key(w["box"], used=timezone.now())
    _copy(w["vault"], k)
    assert diagnose(w["box"])[0]["verdict"].startswith("ok")


def test_the_diagnosis_names_a_stale_key_version(w):
    k = _key(w["box"], used=timezone.now())
    _copy(w["vault"], k, kv=0)
    assert "no key of this runner holds a copy at key version 1" in diagnose(w["box"])[0]["verdict"]


def test_the_diagnosis_names_an_rsa_copy_the_key_cannot_open(w):
    k = _key(w["box"], used=timezone.now())
    RunnerDeviceKey.objects.filter(pk=k.pk).update(rsa_kid="mine")
    _copy(w["vault"], k, wrap={"alg": "rsa-oaep-4096", "kid": "someone-elses", "ct": "x"})
    assert "wrapped to RSA key someone-elses" in diagnose(w["box"])[0]["verdict"]


def test_the_diagnosis_route_is_the_owners(w):
    _key(w["box"], used=timezone.now())
    stranger = User.objects.create_user("s", "s@dimagi.com", "pw")
    c = Client()
    c.force_login(stranger)
    assert c.get(f"/api/harness/runners/{w['box'].pk}/vault-diagnosis").status_code == 404
    c.force_login(w["owner"])
    r = c.get(f"/api/harness/runners/{w['box'].pk}/vault-diagnosis")
    assert r.status_code == 200 and r.json()["vaults"][0]["name"] == w["vault"].name
