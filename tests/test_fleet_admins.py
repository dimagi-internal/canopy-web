"""A fleet's admins (`apps/harness/fleet_admins.py`): who its owner lets look after it.

- the grant is on the fleet, so it outlasts its machines, which are replaced daily;
- an admin reads it, replaces a machine and sets its rotation; size, keys, names, retirement
  and the admins themselves are its owner's;
- it opens no session, and names no account list or vault;
- it ends with membership of the fleet's workspace.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.agents.models import AgentAdmin
from apps.canopy_sessions import runner_leave
from apps.canopy_sessions.models import SessionHandoff
from apps.events.models import SettingChange
from apps.harness.models import Runner, RunnerFleetAdmin, RunnerFleetTree
from apps.workspaces import departure
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.runner_fleets import FLEETS
from tests.test_fleet_replacements import NEW, OLD, Row, World, aws  # noqa: F401 — a fixture

pytestmark = pytest.mark.django_db
JSON = "application/json"


@pytest.fixture
def w(aws):  # noqa: F811
    world = World(aws)
    world.ada = User.objects.create_user("ada", "ada@dimagi-ai.com", "pw")
    WorkspaceMembership.objects.create(user=world.ada, workspace=world.ws, role=WorkspaceMembership.EDITOR)
    world.a = Client()
    world.a.force_login(world.ada)
    world.base = f"{FLEETS}{world.fleet.pk}"
    return world


def _grant(w, email="Ada@dimagi-ai.com", client=None):
    return (client or w.c).post(f"{w.base}/admins", data={"email": email}, content_type=JSON)


def test_before_the_grant_the_fleet_is_not_theirs_to_read(w):
    """They can see its machines in the runner list, so they are told who may rather than "not found"."""
    assert w.a.get(FLEETS).json() == []
    for path in ("", "/machines", "/report", "/replacements", "/admins"):
        assert w.a.get(w.base + path).status_code == 403, path
    assert w.a.post(f"{w.base}/machines/{OLD}/replace").status_code == 403


def test_an_admin_reads_the_fleet_and_replaces_a_machine(w):
    assert _grant(w).status_code == 200 and _grant(w).status_code == 200
    [row] = w.a.get(f"{w.base}/admins").json()
    assert (row["email"], row["granted_by_email"]) == ("ada@dimagi-ai.com", "jj@dimagi.com")
    assert [f["name"] for f in w.a.get(FLEETS).json()] == ["dimagi"]
    assert w.a.get(f"{w.base}/machines").json()[0]["instance_id"] == OLD
    assert w.a.get(f"{w.base}/report?hours=1").status_code == 200

    asked = w.a.post(f"{w.base}/machines/{OLD}/replace")
    assert asked.status_code == 200 and asked.json()["asked_by_email"] == "ada@dimagi-ai.com"
    stopped = w.a.post(f"{w.base}/replacements/{asked.json()['id']}/cancel")
    assert stopped.json()["status"] == "cancelled"
    assert SettingChange.objects.filter(operation="grant_runner_fleet_admin").exists()


def test_an_admin_sets_when_machines_are_replaced_and_nothing_else_of_it(w):
    body = {"rotate_after_hours": 4, "drain_minutes": 45}
    assert w.a.put(f"{w.base}/rotation", data=body, content_type=JSON).status_code == 403
    w.fleet.refresh_from_db()
    assert (w.fleet.rotate_after_hours, w.fleet.drain_minutes) != (4, 45)

    _grant(w)
    got = w.a.put(f"{w.base}/rotation", data={**body, "max_members": 9}, content_type=JSON)
    assert got.status_code == 200, got.content
    w.fleet.refresh_from_db()
    assert (w.fleet.rotate_after_hours, w.fleet.drain_minutes, w.fleet.max_members) == (4, 45, 3)
    # The answer is an admin's view of it: whose secrets it uses stays untold.
    assert not got.json()["can_manage"] and got.json()["account_list_id"] is None
    assert SettingChange.objects.get(operation="set_runner_fleet_rotation").actor == w.ada

    # The grant counts only while they are in the fleet's workspace.
    WorkspaceMembership.objects.filter(user=w.ada, workspace=w.ws).delete()
    assert w.a.put(f"{w.base}/rotation", data={"rotate_after_hours": 1}, content_type=JSON).status_code in (403, 404)
    w.fleet.refresh_from_db()
    assert w.fleet.rotate_after_hours == 4


def test_the_grant_outlasts_the_machines(w):
    _grant(w)
    Runner.objects.filter(instance_id=OLD).update(status=Runner.RETIRED)
    w.machine(NEW)
    assert [m["instance_id"] for m in w.a.get(f"{w.base}/machines").json()] == [NEW]


def test_what_costs_money_opens_secrets_or_widens_the_list_stays_the_owners(w):
    _grant(w)
    for method, path, body in (
        ("put", "/size", {"min_members": 1, "max_members": 9}),
        ("put", "/box-features", {"shared_env": True}), ("post", "/retire", None), ("get", "/agents", None),
        ("post", "/rsa-key/approve", None), ("post", "/trees", {"workspace": "marshellis"}),
        ("post", "/admins", {"email": "jj@dimagi.com"}), ("delete", f"/admins/{w.ada.pk}", None),
    ):
        got = getattr(w.a, method)(w.base + path, data=body, content_type=JSON).status_code
        # 422: a body refused before the fleet is looked up says nothing about it.
        assert got in (403, 422), (method, path, got)
    w.fleet.refresh_from_db()
    assert (w.fleet.max_members, w.fleet.status) == (3, "active")
    assert RunnerFleetAdmin.objects.get().user == w.ada


def test_an_admin_is_not_told_which_account_list_or_vault(w):
    _grant(w)
    mine, theirs = w.c.get(w.base).json(), w.a.get(w.base).json()
    assert mine["can_manage"] and mine["account_list_id"]
    assert not theirs["can_manage"]
    for x in (theirs, *theirs["trees"]):
        assert x["account_list_id"] is None and x["credential_vault_id"] is None


def _emptied_but_for_kept_work(w, runner, key):
    """OLD is being emptied onto NEW, and still holds work of a session that moved."""
    w.starting()
    s, _ = w.session(w.machine(NEW)[0], key)
    Runner.objects.filter(instance_id=NEW, fleet_tree=w.tree).update(owner=RunnerFleetTree.objects.get().owner)
    SessionHandoff.objects.create(
        session=s, source_runner=runner, source_session_key=f"old-{key}", close_status=SessionHandoff.KEPT,
        close_error="its restore failed", capture_status=SessionHandoff.CAPTURED, restore_status="failed",
        manifest={"local_commits": 2, "untracked_files": ["secret-plan.md"], "bytes": 512})
    w.tick()
    assert w.row().status == Row.DRAINING
    return s


def test_an_admin_sees_every_session_that_keeps_a_machine_and_opens_none(w):
    _grant(w)
    s = _emptied_but_for_kept_work(w, w.old[0], "k1")
    res = w.a.get(f"{w.base}/replacements")
    [r] = [x for x in res.json()[0]["runners"] if x["workspace"] == "dimagi"]
    assert r["work_left"] == [{"session_id": str(s.pk), "why": "its restore failed", "commits": 2, "files": 1,
                               "snapshot_bytes": 512}]
    assert not r["mine"] and "secret-plan" not in res.content.decode()
    assert w.a.get(f"/api/canopy-sessions/{s.pk}").status_code in (403, 404)
    assert w.a.get(f"/api/harness/runners/{w.old[0].pk}/leave").status_code == 403


def test_another_owners_leftovers_stay_a_count(w):
    mo = User.objects.create_user("mo", "mo@marshellis.com", "pw")
    WorkspaceMembership.objects.create(user=mo, workspace=w.m, role=WorkspaceMembership.OWNER)
    RunnerFleetTree.objects.update(owner=mo)
    Runner.objects.filter(fleet_tree=w.tree).update(owner=mo)
    _emptied_but_for_kept_work(w, w.old[1], "k2")
    [r] = [x for x in w.c.get(f"{w.base}/replacements").json()[0]["runners"] if x["workspace"] == "marshellis"]
    assert runner_leave.owes(w.old[1])[1] and r["work_left"] == []


@pytest.mark.parametrize(("email", "code"), [("nobody@x.org", 404), ("out@x.org", 422), ("jj@dimagi.com", 422)])
def test_who_cannot_be_made_one(w, email, code):
    User.objects.create_user("out", "out@x.org", "pw")
    assert _grant(w, email).status_code == code
    assert not RunnerFleetAdmin.objects.exists()


def test_it_ends_when_the_owner_says_or_when_they_leave_the_workspace(w):
    _grant(w)
    assert w.c.delete(f"{w.base}/admins/{w.ada.pk}").status_code == 204
    assert w.a.get(w.base).status_code == 403
    assert w.c.delete(f"{w.base}/admins/{w.ada.pk}").status_code == 404

    _grant(w)
    WorkspaceMembership.objects.filter(user=w.ada).delete()
    assert w.a.get(w.base).status_code == 404 and w.a.get(FLEETS).json() == []
    assert departure.sweep(w.ada, "dimagi")["runner_fleet_admins"] == 1


def test_an_admin_checks_the_agents_they_administer_on_the_fleets_machines_and_no_more(w):
    ours, theirs = w.old
    url = f"/api/harness/runners/{ours.pk}"
    start = lambda r=ours, **body: w.a.post(f"/api/harness/runners/{r.pk}/drill", data=body, content_type=JSON)  # noqa: E731
    assert start().status_code == 403

    _grant(w)
    # The fleet's admin is not thereby the agent's.
    assert start().status_code == 422 and start(agents=["echo"]).status_code == 403
    AgentAdmin.objects.create(agent=w.echo, user=w.ada)
    assert [d["agent_slug"] for d in start().json()] == ["echo"]
    assert len(w.a.get(f"{url}/drills").json()) == 1

    row = w.a.get(url + "/").json()
    assert row["can_check"] and not row["can_administer"] and not row["can_manage"]
    assert w.a.get(f"{url}/admins").status_code == 403
    assert w.a.put(f"{url}/flags", data={"flags": []}, content_type=JSON).status_code == 403
    # The other organisation's runner on the same machine is that organisation's, even to one of its members.
    WorkspaceMembership.objects.create(user=w.ada, workspace=w.m, role=WorkspaceMembership.EDITOR)
    assert start(theirs).status_code == 403

    w.c.delete(f"{w.base}/admins/{w.ada.pk}")
    assert start().status_code == 403 and not w.a.get(url + "/").json()["can_check"]
