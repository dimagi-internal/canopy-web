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

from apps.events.models import SettingChange
from apps.harness import aws_iam_proof
from apps.harness.models import Runner, RunnerAdmin, RunnerFlag
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db
ROLE = "arn:aws:iam::858923557655:role/canopy-fleet-dimagi-fleet-1"


@pytest.fixture()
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


def test_an_admin_switches_turn_users_on_for_one_agent(w):
    r = _put(_client(w["admin"]), w["box"], shared_env=True, turn_users=True, turn_users_agents=["Hal", "hal", " "])
    assert r.status_code == 200, r.content
    assert r.json()["box_features"] == {"shared_env": True, "turn_users": True, "turn_users_agents": ["hal"]}
    w["box"].refresh_from_db()
    assert w["box"].box_features["turn_users_agents"] == ["hal"]


def test_every_change_is_an_audited_setting(w):
    _put(_client(w["owner"]), w["box"], shared_env=True)
    [row] = SettingChange.objects.filter(operation="set_runner_box_features")
    [change] = [c for c in row.changes if c.get("scope") == "runner-box-features:fleet-1-a"]
    assert change["before"] == {} and change["after"]["shared_env"] is True


@pytest.mark.parametrize("bad", ["../etc", "a b", "Ünïcode", "x" * 70])
def test_an_agent_that_is_not_a_slug_is_refused(w, bad):
    assert _put(_client(w["owner"]), w["box"], turn_users=True, turn_users_agents=[bad]).status_code == 422


def test_someone_who_does_not_administer_the_box_cannot(w):
    assert _put(_client(w["stranger"]), w["box"], shared_env=True).status_code == 404


def test_a_sensitive_box_takes_no_box_features(w):
    RunnerFlag.objects.create(runner=w["box"], flag="sensitive_data")
    r = _put(_client(w["owner"]), w["box"], shared_env=True)
    assert r.status_code == 422 and "sensitive-data" in r.content.decode()


def _box_read(monkeypatch, role=ROLE):
    monkeypatch.setattr(aws_iam_proof, "verify_caller", lambda proof, request: role)
    return Client().post("/api/harness/runners/box-egress", data={"proof": "p"}, content_type="application/json")


def test_the_box_is_told_each_runners_features_and_nothing_for_the_others(w, monkeypatch):
    _put(_client(w["owner"]), w["box"], shared_env=True, turn_users=True, turn_users_agents=["hal"])
    rows = {x["name"]: x for x in _box_read(monkeypatch).json()["runners"]}
    assert rows["fleet-1-a"]["features"] == {"shared_env": True, "turn_users": True, "turn_users_agents": ["hal"]}
    assert rows["fleet-1-a-marshellis"]["features"] == {}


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
