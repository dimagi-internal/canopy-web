"""What only a leaving machine can open (`apps/harness/sole_holdings.py`): a person who retires a
machine, a fleet or a fleet's tree is refused, with the agents and the names, until they accept
the loss; a machine that is already gone is never held up by it.

What broke without it: a cloud machine was destroyed while it alone could open the GitHub tokens
people had lent four agents. Nothing said so, and each settings page went on showing a valid token.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.credentials import workspace_vaults, zk_seal
from apps.agents.models import (
    Agent,
    AgentCredential,
    AgentVaultWrap,
    AwsSealedKey,
    Vault,
    VaultKeyWrap,
    VaultMember,
    VaultSecret,
)
from apps.capabilities.models import AgentCapability, CapabilitySlotData
from apps.events.models import Event
from apps.harness import fleets, sole_holdings
from apps.harness.models import (
    Runner,
    RunnerAccountList,
    RunnerAssignment,
    RunnerDeviceKey,
    RunnerFleet,
    RunnerFleetTree,
    RunnerLeave,
)
from apps.harness.testing import enrolled
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.machines import a_machine
from tests.fixtures.runner_fleets import GROUP, ROLE

pytestmark = pytest.mark.django_db

TOKEN = "github_pat_very_secret"
WRAP = {"alg": "ECDH-ES", "ct": "x"}


class World:
    """jj's workspace, his agent Echo, and `live`, a standalone cloud machine that runs it."""

    def __init__(self):
        self.jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
        self.ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=self.jj)
        WorkspaceMembership.objects.create(workspace=self.ws, user=self.jj, role=WorkspaceMembership.OWNER)
        self.echo = Agent.objects.create(slug="echo", name="Echo", workspace=self.ws, owner=self.jj)
        self.live, self.key = self.box("cloud-ec2-live")
        self.c = Client()
        self.c.force_login(self.jj)

    def box(self, name, *, up=True, **kw):
        now = timezone.now()
        r = enrolled(Runner.objects.create(
            name=name, workspace=kw.pop("workspace", self.ws), kind=Runner.CLOUD, owner=self.jj, host=name,
            status=Runner.ONLINE, last_heartbeat_at=now if up else now - dt.timedelta(days=2),
            capabilities={"sessions": True, "engines": ["claude"]}, **kw), self.ws)
        RunnerAssignment.objects.create(agent=self.echo, runner=r, rank=RunnerAssignment.objects.count())
        return r, a_machine(r, self.jj)[0]

    def seal(self, name, keys, people=()):
        to = [("device", k.ecdh_jkt, k.ecdh_public_jwk) for k in keys]
        to += [("member", str(u.pk), self.key.ecdh_public_jwk) for u in people]
        return zk_seal.seal_to(TOKEN, agent_id=str(self.echo.pk), name=name, kv=0, recipients=to)

    def lend(self, *keys, people=(), agent=None, by=None, name="github-token", **kw):
        return AgentCredential.objects.create(
            agent=agent or self.echo, name=name, account="delegated", delegated_by=by or self.jj, provider="github",
            value_zk=self.seal(name, keys, people), **kw)

    def under_vault_key(self, name="API_KEY"):
        Agent.objects.filter(pk=self.echo.pk).update(zk_kv=1)
        self.echo.refresh_from_db()
        return AgentCredential.objects.create(agent=self.echo, name=name, value_zk="zk1:AAAA", kv=1)

    def copy(self, key=None, **kw):
        kind = AgentVaultWrap.DEVICE if key else kw.pop("kind")
        return AgentVaultWrap.objects.create(agent=self.echo, kv=1, kind=kind, device_key=key, wrap=WRAP, **kw)

    def retire(self, runner=None, code=200, query=""):
        r = self.c.post(f"/api/harness/runners/{(runner or self.live).pk}/retire{query}")
        assert r.status_code == code, r.content
        return r.json()

    def only_here(self, runner=None, query=""):
        r = self.c.get(f"/api/harness/runners/{(runner or self.live).pk}/sole-holdings{query}")
        assert r.status_code == 200, r.content
        return r.json()

    def names(self, **kw):
        return sorted(h["name"] for h in self.only_here(**kw)["holdings"])


@built_once
def w():
    return World()


# ---- a person retires a machine ----------------------------------------------------------

def test_a_machine_that_alone_holds_a_lent_token_is_not_retired_until_the_loss_is_accepted(w):
    w.lend(w.key)
    said = w.retire(code=409)
    assert said["error"] == "sole_holder"
    assert said["holdings"] == [{"agents": ["echo"], "vault": "", "name": "github-token", "lent": True,
                                 "lent_by": "jj@dimagi.com"}]
    assert "echo: github-token" in said["detail"] and "cloud-ec2-live" in said["detail"]
    assert "zks1" not in str(said) and TOKEN not in str(said)
    w.live.refresh_from_db()
    assert w.live.status != Runner.RETIRED
    assert RunnerAssignment.objects.filter(runner=w.live).exists(), "refused means nothing changed"

    w.retire(query="?accept_loss=true")
    w.live.refresh_from_db()
    assert w.live.status == Runner.RETIRED
    e = Event.objects.get(kind="runner.secrets_lost")
    assert e.workspace_id == "dimagi" and e.payload["names"] == ["github-token"] and "jj@dimagi.com" in e.summary


def test_a_machine_that_holds_nothing_alone_retires_as_before(w):
    _, other = w.box("cloud-ec2-2")
    w.lend(w.key, other)
    w.retire()
    assert not Event.objects.filter(kind="runner.secrets_lost").exists()


def test_a_machine_that_no_longer_answers_does_not_count_as_another_holder(w):
    _, dead = w.box("cloud-ec2-dead", up=False)
    w.lend(w.key, dead)
    assert w.names() == ["github-token"]


def test_a_machine_that_does_not_run_the_agent_does_not_count(w):
    other, key = w.box("cloud-ec2-2")
    w.lend(w.key, key)
    RunnerAssignment.objects.filter(runner=other).delete()
    assert w.names() == ["github-token"]


def test_a_token_still_counts_after_the_agents_work_was_routed_elsewhere(w):
    """The order a careful person works in: move the work off, then retire."""
    w.lend(w.key)
    RunnerAssignment.objects.filter(runner=w.live).delete()
    assert w.names() == ["github-token"]


def test_a_lent_token_its_person_could_open_is_still_lost(w):
    """No page opens a lent token for a person, so none could seal it to another machine."""
    w.lend(w.key, people=[w.jj])
    assert w.names() == ["github-token"]


def test_a_token_that_no_longer_works_is_no_loss(w):
    w.lend(w.key, provider_expires_at=timezone.now() - dt.timedelta(days=1))
    assert w.names() == []


# ---- the agent's own vault ----------------------------------------------------------------

def test_a_value_under_the_vault_key_is_lost_only_when_nobody_else_has_the_key(w):
    w.under_vault_key()
    w.copy(w.key)
    assert w.names() == ["API_KEY"]
    person = w.copy(kind=AgentVaultWrap.MEMBER, user=w.jj)
    assert w.names() == []
    person.delete()
    code = w.copy(kind=AgentVaultWrap.RECOVERY)
    assert w.names() == []
    code.delete()
    w.copy(w.box("cloud-ec2-2")[1])
    assert w.names() == []


def test_a_person_who_left_the_vault_is_not_a_holder(w):
    gone = User.objects.create_user("gone", "gone@dimagi.com", "pw")
    w.under_vault_key()
    w.copy(w.key)
    w.copy(kind=AgentVaultWrap.MEMBER, user=gone)
    assert w.names() == ["API_KEY"]


def test_a_value_sealed_to_its_readers_before_there_was_a_key(w):
    AgentCredential.objects.create(agent=w.echo, name="API_KEY", value_zk=w.seal("API_KEY", [w.key]))
    AgentCredential.objects.create(agent=w.echo, name="OTHER", value_zk=w.seal("OTHER", [w.key], [w.jj]))
    assert w.names() == ["API_KEY"]


def test_a_pool_slots_secret_and_an_aws_key_count(w):
    cap = AgentCapability.objects.create(agent=w.echo, name="workers", kind="pool", manifest={}, published_at=timezone.now())
    CapabilitySlotData.objects.create(capability=cap, slot="one", secret_zk={"pin": w.seal("x", [w.key])})
    AwsSealedKey.objects.create(role="labs-read", agent=w.echo, access_key_id="AKIA", value_zk=w.seal("k", [w.key]))
    assert w.names() == ["AWS key for labs-read", "workers/one/pin"]


def test_a_workspace_vaults_values_name_the_vault_and_who_it_serves(w):
    v = Vault.objects.create(workspace=w.ws, kind=Vault.WORKSPACE, name="Shared", kv=1)
    workspace_vaults.attach(v, agent=w.echo, by=w.jj)
    VaultSecret.objects.create(vault=v, name="SMTP", value_zk="zk1:AAAA", kv=1)
    VaultKeyWrap.objects.create(vault=v, kv=1, kind=VaultKeyWrap.DEVICE, device_key=w.key, wrap=WRAP)
    # jj owns the workspace, but the vault says who its people are.
    assert w.only_here() == {"holdings": [], "hidden": 1}
    VaultMember.objects.create(vault=v, user=w.jj, role="member", added_by=w.jj)  # and holds no copy
    assert w.only_here()["holdings"] == [
        {"agents": ["echo"], "vault": "Shared", "name": "SMTP", "lent": False, "lent_by": ""}]
    VaultKeyWrap.objects.create(vault=v, kv=1, kind=VaultKeyWrap.RECOVERY, wrap=WRAP)
    assert w.names() == []


# ---- what goes together, and who may read it ------------------------------------------------

def test_two_runners_on_one_machine_do_not_save_each_other(w):
    Runner.objects.filter(pk=w.live.pk).update(machine_id="arn:one")
    second, key = w.box("cloud-ec2-live-b", machine_id="arn:one")
    w.lend(w.key, key)
    assert w.names() == []                                    # only one of the two runners goes
    assert w.names(query="?machine=true") == ["github-token"]  # the machine goes
    assert w.names(query=f"?also={second.pk}") == ["github-token"]


def test_an_agent_the_caller_cannot_see_is_counted_and_not_named(w):
    ann = User.objects.create_user("ann", "ann@else.org", "pw")
    other = Workspace.objects.create(slug="else", display_name="Else", created_by=ann)
    WorkspaceMembership.objects.create(workspace=other, user=ann, role=WorkspaceMembership.OWNER)
    quiet = Agent.objects.create(slug="quiet", name="Quiet", workspace=other, owner=ann)
    w.lend(w.key, agent=quiet, by=ann, name="SECRET_NAME")
    said = w.retire(code=409)
    assert said["holdings"] == [] and said["hidden"] == 1
    assert "quiet" not in str(said) and "SECRET_NAME" not in str(said)


def test_only_who_administers_the_machine_reads_the_list(w):
    ed = User.objects.create_user("ed", "ed@dimagi.com", "pw")
    WorkspaceMembership.objects.create(workspace=w.ws, user=ed, role=WorkspaceMembership.EDITOR)
    c = Client()
    c.force_login(ed)
    got = c.get(f"/api/harness/runners/{w.live.pk}/sole-holdings")
    # Their list shows the machine: they are told who may, and nothing it holds.
    assert got.status_code == 403 and "holdings" not in got.json() and "SECRET_NAME" not in str(got.json())
    c.force_login(User.objects.create_user("stranger", "stranger@example.org", "pw"))
    assert c.get(f"/api/harness/runners/{w.live.pk}/sole-holdings").status_code == 404


# ---- fleets -------------------------------------------------------------------------------

@pytest.fixture
def fleet(w):
    """An active fleet with one member that runs Echo; its key is the fleet's one key."""
    f = RunnerFleet.objects.create(name="dimagi-fleet-1", workspace=w.ws, owner=w.jj, role_arn=ROLE, role_jkt="r",
                                   region="us-east-1", group_name=GROUP, status=RunnerFleet.ACTIVE,
                                   account_list=RunnerAccountList.objects.create(name="s", workspace=w.ws,
                                                                                 owner=w.jj))
    w.member, w.member_key = w.box("dimagi-fleet-1-a", fleet=f, instance_id="i-0aaaaaaaaaaaaaaa0")
    RunnerFleet.objects.filter(pk=f.pk).update(ecdh_public_jwk=w.member_key.ecdh_public_jwk)
    f.refresh_from_db()
    return f


def test_the_fleets_only_machine_may_go_while_the_fleet_stays(w, fleet):
    """The machine that replaces it holds the same key."""
    w.lend(w.member_key)
    assert w.names(runner=w.member) == []


def test_a_fleet_keeps_a_vault_key_only_once_it_has_its_own_copy(w, fleet):
    w.under_vault_key()
    w.copy(w.member_key)
    assert w.names(runner=w.member) == ["API_KEY"]
    fleets.refresh_wraps(fleet)
    assert w.names(runner=w.member) == []


def test_retiring_the_fleet_is_refused_and_leaves_it_active(w, fleet):
    w.lend(w.member_key)
    url = f"/api/harness/runner-fleets/{fleet.pk}/retire"
    r = w.c.post(url)
    assert r.status_code == 409 and r.json()["holdings"][0]["agents"] == ["echo"], r.content
    fleet.refresh_from_db()
    assert fleet.status == RunnerFleet.ACTIVE
    assert w.c.post(f"{url}?accept_loss=true").status_code == 200
    fleet.refresh_from_db()
    assert fleet.status == RunnerFleet.RETIRED


def test_retiring_a_fleet_counts_the_machines_of_its_trees_as_going(w, fleet):
    tree = RunnerFleetTree.objects.create(fleet=fleet, workspace=w.ws, owner=w.jj, requested_by=w.jj,
                                          status=RunnerFleetTree.ACTIVE)
    r, key = w.box("dimagi-fleet-1-tree-a", fleet=fleet, fleet_tree=tree, instance_id="i-0aaaaaaaaaaaaaaa0")
    RunnerFleetTree.objects.filter(pk=tree.pk).update(ecdh_public_jwk=key.ecdh_public_jwk)
    w.lend(w.member_key, key)
    assert w.c.post(f"/api/harness/runner-fleets/{fleet.pk}/retire").status_code == 409
    # The tree alone: the fleet's own tree still opens it.
    assert w.c.post(f"/api/harness/runner-fleets/trees/{tree.pk}/retire").status_code == 200


def test_retiring_a_tree_is_refused_and_leaves_its_runners(w, fleet):
    tree = RunnerFleetTree.objects.create(fleet=fleet, workspace=w.ws, owner=w.jj, requested_by=w.jj,
                                          status=RunnerFleetTree.ACTIVE)
    r, key = w.box("dimagi-fleet-1-tree-a", fleet=fleet, fleet_tree=tree, instance_id="i-0aaaaaaaaaaaaaaa0")
    RunnerFleetTree.objects.filter(pk=tree.pk).update(ecdh_public_jwk=key.ecdh_public_jwk)
    w.lend(key)
    url = f"/api/harness/runner-fleets/trees/{tree.pk}"
    assert w.c.get(f"{url}/sole-holdings").json()["holdings"][0]["name"] == "github-token"
    assert w.c.post(f"{url}/retire").status_code == 409
    r.refresh_from_db()
    assert r.status != Runner.RETIRED
    assert w.c.post(f"{url}/retire?accept_loss=true").status_code == 200
    r.refresh_from_db()
    assert r.status == Runner.RETIRED
    assert Event.objects.filter(kind="runner.secrets_lost").count() == 1, "said once"


def test_moving_a_machine_into_a_fleet_shows_and_then_refuses_the_loss(w, fleet):
    w.lend(w.key)
    url = f"/api/harness/runners/{w.live.pk}/retire-into-fleet"

    def ask(**body):
        return w.c.post(url, data={"fleet_id": str(fleet.pk), **body}, content_type="application/json")

    dry = ask(dry_run=True)
    assert dry.status_code == 200 and dry.json()["sole_holdings"]["holdings"][0]["name"] == "github-token"
    assert ask().status_code == 409
    assert RunnerAssignment.objects.filter(runner=w.live).exists(), "refused means nothing moved"
    assert ask(accept_loss=True).status_code == 200


# ---- a machine that is already gone ----------------------------------------------------------

def test_a_machine_already_gone_is_retired_whatever_it_held_and_the_loss_is_recorded(w, fleet):
    w.lend(w.member_key)
    RunnerFleet.objects.filter(pk=fleet.pk).update(status=RunnerFleet.RETIRED)
    w.member.refresh_from_db()
    fleets._retire_gone(w.member, timezone.now())
    w.member.refresh_from_db()
    assert w.member.status == Runner.RETIRED
    assert Event.objects.get(kind="runner.secrets_lost").payload["names"] == ["github-token"]


def test_a_check_that_breaks_never_keeps_a_gone_machine(w, fleet, monkeypatch):
    RunnerFleet.objects.filter(pk=fleet.pk).update(status=RunnerFleet.RETIRED)
    w.member.refresh_from_db()
    monkeypatch.setattr(sole_holdings, "of", lambda *a, **k: 1 / 0)
    fleets._retire_gone(w.member, timezone.now())
    w.member.refresh_from_db()
    assert w.member.status == Runner.RETIRED


def test_machines_on_their_way_out_do_not_save_each_other(w):
    other, key = w.box("cloud-ec2-other")
    w.lend(w.key, key)
    assert w.names() == []
    RunnerLeave.objects.create(runner=other, started_by=w.jj)
    assert w.names() == ["github-token"]


def test_a_retired_fleets_machines_do_not_count_while_they_still_answer(w, fleet):
    w.lend(w.key, w.member_key)
    assert w.names() == []
    RunnerFleet.objects.filter(pk=fleet.pk).update(status=RunnerFleet.RETIRED)
    assert w.names() == ["github-token"]


def test_a_machine_being_emptied_is_not_done_while_it_alone_can_open_something(w):
    """The answer that said "the box can be terminated" is the one a person acts on."""
    entry = w.lend(w.key)
    url = f"/api/harness/runners/{w.live.pk}/leave"
    said = w.c.post(url, {}, content_type="application/json").json()
    assert said["done"] is False and "echo: github-token" in said["summary"] and "can be terminated" not in said["summary"]
    assert [h["name"] for h in w.c.get(url).json()["sole_holdings"]["holdings"]] == ["github-token"]
    entry.delete()
    assert w.c.get(url).json()["done"] is True


def test_the_other_runner_of_a_box_being_emptied_saves_nothing(w):
    """They go together: `done` means the box can be terminated."""
    Runner.objects.filter(pk=w.live.pk).update(machine_id="arn:one")
    w.lend(w.key, w.box("cloud-ec2-live-b", machine_id="arn:one")[1])
    said = w.c.post(f"/api/harness/runners/{w.live.pk}/leave", {}, content_type="application/json").json()
    assert said["done"] is False and "echo: github-token" in said["summary"]


def test_two_boxes_emptied_in_turn_do_not_save_each_other(w):
    """Whichever runner of a box is emptied, the box goes."""
    Runner.objects.filter(pk=w.live.pk).update(machine_id="arn:one")
    w.box("cloud-ec2-live-b", machine_id="arn:one")
    other, key = w.box("cloud-ec2-other", machine_id="arn:two")
    beside = Runner.objects.get(name="cloud-ec2-live-b")
    w.lend(w.key, key)
    said = [w.c.post(f"/api/harness/runners/{r.pk}/leave", {}, content_type="application/json").json()
            for r in (beside, other)]
    assert [s["done"] for s in said] == [True, False]


def test_a_runner_that_never_named_its_machine_is_known_by_its_host(w):
    second, key = w.box("cloud-ec2-live-b")
    Runner.objects.filter(pk=second.pk).update(host=w.live.host)
    w.lend(w.key, key)
    said = w.c.post(f"/api/harness/runners/{w.live.pk}/leave", {}, content_type="application/json").json()
    assert said["done"] is False


def test_revoking_a_key_goes_ahead_and_says_what_was_lost(w):
    w.lend(w.key)
    r = w.c.delete(f"/api/runner-device-keys/{w.key.pk}")
    assert r.status_code == 200, r.content
    (event,) = Event.objects.filter(kind="runner.secrets_lost")
    assert event.payload["names"] == ["github-token"] and "revoked the key of cloud-ec2-live" in event.summary


def test_a_revoked_key_holds_nothing(w):
    w.lend(w.key)
    RunnerDeviceKey.objects.filter(pk=w.key.pk).update(status=RunnerDeviceKey.REVOKED)
    assert w.names() == []
