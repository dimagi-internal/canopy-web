"""What a runner administrator switches on for one runner's box (`PUT …/box-features`), and what
root on the box reads of it with the egress answer (`POST …/box-egress`).

The rules that matter: an administrator may switch the shared toolchain and turn users on from
any client; agents' names are validated; every change is an audited setting; a sensitive-data box
takes none of it; and the box is told only its own runners', by a proof its runners cannot make.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.events.models import SettingChange
from apps.harness import aws_iam_proof
from apps.harness.models import Runner, RunnerAccountList, RunnerAdmin, RunnerFlag, RunnerFleet, RunnerFleetTree
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
ON = {"shared_env": True, "turn_users": True}
ROLE = "arn:aws:iam::858923557655:role/canopy-fleet-dimagi-fleet-1"


@built_once
def w():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    admin = User.objects.create_user("adm", "adm@dimagi.com", "pw")
    stranger = User.objects.create_user("str", "str@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    for u in (admin, stranger):
        WorkspaceMembership.objects.create(user=u, workspace=ws, role=WorkspaceMembership.EDITOR)
    machine = aws_iam_proof.canonical_role_arn(ROLE)
    box = Runner.objects.create(name="fleet-1-a", kind=Runner.CLOUD, owner=owner, workspace=ws, machine_id=machine)
    other = Runner.objects.create(name="fleet-1-a-marshellis", kind=Runner.CLOUD, owner=owner, workspace=ws,
                                  machine_id=machine)
    RunnerAdmin.objects.create(runner=box, user=admin, granted_by=owner)
    return {"owner": owner, "admin": admin, "stranger": stranger, "ws": ws, "box": box, "other": other}


def _client(user) -> Client:
    raw, _ = PersonalToken.create_for_user(user=user, label="mcp")
    return Client(HTTP_AUTHORIZATION=f"Bearer {raw}")


def _put(c, runner, **body):
    return c.put(f"/api/harness/runners/{runner.pk}/box-features", data=body, content_type="application/json")


def test_an_admin_sets_what_a_runners_box_does(w):
    r = _put(_client(w["admin"]), w["box"], shared_env=False, turn_users=True)
    assert r.status_code == 200, r.content
    assert r.json()["box_features"] == {"shared_env": False, "turn_users": True}


def test_every_change_is_an_audited_setting(w):
    _put(_client(w["owner"]), w["box"], shared_env=True)
    [row] = SettingChange.objects.filter(operation="set_runner_box_features")
    [change] = [c for c in row.changes if c.get("scope") == "runner-box-features:fleet-1-a"]
    assert change["before"] == {} and change["after"]["shared_env"] is True


def test_someone_who_does_not_administer_the_box_cannot(w):
    assert _put(_client(w["stranger"]), w["box"], shared_env=True).status_code == 404


def test_a_sensitive_box_takes_no_box_features(w):
    RunnerFlag.objects.create(runner=w["box"], flag="sensitive_data")
    r = _put(_client(w["owner"]), w["box"], shared_env=True)
    assert r.status_code == 422 and "sensitive-data" in r.content.decode()


def _box_read(monkeypatch, role=ROLE):
    monkeypatch.setattr(aws_iam_proof, "verify_caller", lambda proof, request: role)
    return Client().post("/api/harness/runners/box-egress", data={"proof": "p"}, content_type="application/json")


def test_a_runner_nobody_set_anything_for_has_both_on(w, monkeypatch):
    _put(_client(w["owner"]), w["box"], shared_env=True)
    rows = {x["name"]: x for x in _box_read(monkeypatch).json()["runners"]}
    assert rows["fleet-1-a"]["features"] == {"shared_env": True, "turn_users": False}
    assert rows["fleet-1-a-marshellis"]["features"] == ON


def test_switched_off_again_the_box_is_told_nothing(w, monkeypatch):
    _put(_client(w["owner"]), w["box"], shared_env=True)
    _put(_client(w["owner"]), w["box"], shared_env=False, turn_users=False)
    rows = {x["name"]: x for x in _box_read(monkeypatch).json()["runners"]}
    assert rows["fleet-1-a"]["features"] == {}


def test_a_sensitive_box_is_told_no_features_whatever_is_stored(w, monkeypatch):
    Runner.objects.filter(pk=w["box"].pk).update(box_features={"shared_env": True, "turn_users": True})
    RunnerFlag.objects.create(runner=w["box"], flag="sensitive_data")
    rows = {x["name"]: x for x in _box_read(monkeypatch).json()["runners"]}
    assert rows["fleet-1-a"]["features"] == {}


def test_the_box_is_told_when_a_refresh_was_last_asked(w, monkeypatch):
    at = timezone.now()
    Runner.objects.filter(pk=w["box"].pk).update(refresh_requested_at=at)
    rows = {x["name"]: x["refresh_requested_at"] for x in _box_read(monkeypatch).json()["runners"]}
    assert rows["fleet-1-a"][:19] == at.isoformat()[:19] and rows["fleet-1-a-marshellis"] is None


# ── a fleet's setting, for every machine of it ───────────────────────────────


@built_once
def fleet(w):
    alist = RunnerAccountList.objects.create(name="fleet accounts", workspace=w["ws"], owner=w["owner"])
    fleet = RunnerFleet.objects.create(name="f1", workspace=w["ws"], owner=w["owner"], role_arn=ROLE, role_jkt="j",
                                       region="us-east-1", group_name="g", account_list=alist,
                                       status=RunnerFleet.ACTIVE)
    Runner.objects.filter(pk=w["box"].pk).update(fleet=fleet, instance_id="i-1")
    return fleet


def _put_fleet(c, fleet, **body):
    return c.put(f"/api/harness/runner-fleets/{fleet.pk}/box-features", data=body, content_type="application/json")


MIXED = {"shared_env": False, "turn_users": True}


def test_a_machine_that_joins_later_is_told_its_fleets_features(w, fleet, monkeypatch):
    r = _put_fleet(_client(w["owner"]), fleet, **MIXED)
    assert r.status_code == 200 and r.json()["box_features"] == MIXED
    Runner.objects.create(name="fleet-1-new", kind=Runner.CLOUD, owner=w["owner"], workspace=w["ws"], fleet=fleet,
                          instance_id="i-2", machine_id=w["box"].machine_id)
    rows = {x["name"]: x["features"] for x in _box_read(monkeypatch).json()["runners"]}
    assert rows == {"fleet-1-a": MIXED, "fleet-1-new": MIXED, "fleet-1-a-marshellis": ON}


def test_a_runners_own_setting_counts_over_its_fleets_off_included(w, fleet, monkeypatch):
    _put_fleet(_client(w["owner"]), fleet, **MIXED)
    _put(_client(w["owner"]), w["box"], shared_env=False, turn_users=False)
    assert {x["name"]: x["features"] for x in _box_read(monkeypatch).json()["runners"]}["fleet-1-a"] == {}


def test_another_trees_runner_on_the_machine_does_not_take_the_fleets_features(w, fleet, monkeypatch):
    _put_fleet(_client(w["owner"]), fleet, **MIXED)
    tree = RunnerFleetTree.objects.create(fleet=fleet, requested_by=w["owner"], owner=w["owner"], workspace=Workspace.objects.create(
        slug="marshellis", display_name="M", created_by=w["owner"]))
    Runner.objects.filter(pk=w["other"].pk).update(fleet=fleet, fleet_tree=tree, instance_id="i-1")
    assert {x["name"]: x["features"] for x in _box_read(monkeypatch).json()["runners"]}["fleet-1-a-marshellis"] == ON


@built_once
def tree(w, fleet):
    root = Workspace.objects.create(slug="marshellis", display_name="M", created_by=w["owner"])
    WorkspaceMembership.objects.create(user=w["stranger"], workspace=root, role=WorkspaceMembership.EDITOR)
    WorkspaceMembership.objects.create(user=w["admin"], workspace=root, role=WorkspaceMembership.OWNER)
    owner = User.objects.create_user("mo", "mo@marshellis.com", "pw")
    WorkspaceMembership.objects.create(user=owner, workspace=root, role=WorkspaceMembership.EDITOR)
    tree = RunnerFleetTree.objects.create(fleet=fleet, requested_by=w["owner"], owner=owner, workspace=root,
                                          status=RunnerFleetTree.ACTIVE)
    Runner.objects.filter(pk=w["other"].pk).update(fleet=fleet, fleet_tree=tree, instance_id="i-1")
    return tree


def _put_tree(c, tree, **body):
    return c.put(f"/api/harness/runner-fleets/trees/{tree.pk}/box-features", data=body, content_type="application/json")


def test_a_trees_setting_reaches_its_runner_on_every_machine_and_no_other(w, fleet, tree, monkeypatch):
    r = _put_tree(_client(tree.owner), tree, **MIXED)
    assert r.status_code == 200 and r.json()["box_features"] == MIXED
    Runner.objects.create(name="fleet-1-new-marshellis", kind=Runner.CLOUD, owner=tree.owner, workspace=tree.workspace,
                          fleet=fleet, fleet_tree=tree, instance_id="i-2", machine_id=w["box"].machine_id)
    rows = {x["name"]: x["features"] for x in _box_read(monkeypatch).json()["runners"]}
    assert rows == {"fleet-1-a": ON, "fleet-1-a-marshellis": MIXED, "fleet-1-new-marshellis": MIXED}


def test_a_trees_runner_with_a_setting_of_its_own_keeps_it(w, tree, monkeypatch):
    _put_tree(_client(tree.owner), tree, **MIXED)
    _put(_client(w["owner"]), w["other"], shared_env=False, turn_users=False)
    assert {x["name"]: x["features"] for x in _box_read(monkeypatch).json()["runners"]}["fleet-1-a-marshellis"] == {}


def test_only_the_trees_owner_or_an_admin_of_its_root_sets_it(w, tree):
    assert _put_tree(_client(w["stranger"]), tree, **MIXED).status_code in (403, 404)
    assert _put_tree(_client(w["owner"]), tree, **MIXED).status_code == 403  # the fleet's owner, as such
    tree.refresh_from_db()
    assert tree.box_features == {}
    assert _put_tree(_client(w["admin"]), tree, **MIXED).status_code == 200
    assert SettingChange.objects.filter(operation="set_runner_fleet_tree_box_features").exists()


def test_only_the_fleets_owner_sets_them(w, fleet):
    assert _put_fleet(_client(w["admin"]), fleet, **MIXED).status_code == 404
    fleet.refresh_from_db()
    assert fleet.box_features == {}
