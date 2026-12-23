"""Runner fleets (`apps/harness/fleets.py`): interchangeable cloud runners that join
on AWS's word under a fleet a person approved once, read one account list, and
that canopy-web grows, shrinks and fails over.

The rules these hold:
- a fleet's approval is a passkey touch by its creator in a browser; a token
  cannot give it, and nothing joins before it;
- an instance joins only when STS says it is `assumed-role/<the fleet's role>/<i-…>`
  AND EC2 says that instance is pending/running in the fleet's group; each member
  is its own runner with its own key, and no member can sign in as another;
- a fleet's role is never one box's identity, and the reverse;
- every member reads the fleet's one credential list; a full login is refused;
- the scaler grows for turns that wait on capacity only, shrinks one idle member
  at a time through a drain, never below `min_members`, and never lets AWS pick a
  busy member; a member that is gone has its running turn queued again and its
  chats moved to a live member.
"""
from __future__ import annotations

import datetime as dt
import json

import pytest
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.events.models import Activity
from apps.harness import aws_iam_proof, claim, device_keys, fleets
from apps.harness import runners as harness_runners
from apps.harness.models import (
    Runner,
    RunnerAssignment,
    RunnerCredential,
    RunnerDeviceKey,
    RunnerFleet,
    RunnerInvitation,
    RunnerLeave,
    RunnerLogin,
    Turn,
    WorkspaceRunnerOrder,
)
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.runner_fleets import ECDH, FLEETS, GROUP, ROLE, FakeAws, assumed
from tests.fixtures.runner_invitations import PAIR, PAIR_HTU, _pat_client, _proof, make_org

pytestmark = [pytest.mark.django_db]


@pytest.fixture
def aws(monkeypatch):
    fake = FakeAws()
    monkeypatch.setattr(fleets, "get", lambda region: fake)
    return fake


I1, I2 = "i-0123456789abcdef0", "i-0fedcba9876543210"
SESSIONS = "/api/runner-sessions/"


@pytest.fixture
def org():
    return make_org()


def _ask(org, **extra):
    body = {"name": "dimagi", "workspace": "connect", "role_arn": ROLE, "group_name": GROUP,
            "ecdh_public_jwk": ECDH, "min_members": 1, "max_members": 3, "member_turns": 2, **extra}
    return _pat_client(org["pat"]).post(FLEETS, data=body, content_type="application/json")


def _approved_fleet(org) -> RunnerFleet:
    res = _ask(org)
    assert res.status_code == 201, res.content
    assert org["browser"].post(f"/api/harness/runner-invitations/{res.json()['id']}/approve").status_code == 200
    return RunnerFleet.objects.get(name="dimagi")


def _join(sts, instance, *, name=None, role="canopy-fleet-dimagi"):
    sts.arn = assumed(instance, role)
    body = {"name": name or f"dimagi-{instance.removeprefix('i-')}", "kind": "cloud", "host": "ubuntu@ip",
            "capabilities": {"sessions": True}, "proof": _proof(PAIR_HTU)}
    return Client().post(PAIR, data=body, content_type="application/json")


# ---- asking for and approving a fleet ------------------------------------------------

def test_asking_for_a_fleet_makes_it_pending_with_an_invitation_to_approve(org):
    res = _ask(org)
    assert res.status_code == 201, res.content
    body = res.json()
    fleet = RunnerFleet.objects.get(name="dimagi")
    assert fleet.status == RunnerFleet.PENDING and fleet.owner == org["user"]
    assert fleet.account_list.name == "dimagi credentials"
    assert body["fleet"]["name"] == "dimagi" and body["fleet"]["status"] == "pending"
    assert body["approve_url"].endswith(f"/w/connect/runner-invitations/{body['id']}")


def test_no_token_can_approve_a_fleet(org):
    inv = _ask(org).json()
    res = _pat_client(org["pat"]).post(f"/api/harness/runner-invitations/{inv['id']}/approve")
    assert res.status_code == 403
    assert RunnerFleet.objects.get(name="dimagi").status == RunnerFleet.PENDING


def test_the_creators_passkey_approval_activates_the_fleet_and_uses_the_invitation_up(org):
    fleet = _approved_fleet(org)
    assert fleet.status == RunnerFleet.ACTIVE and fleet.approved_by == org["user"]
    assert RunnerInvitation.objects.get(fleet=fleet).consumed_at is not None
    # Approving again is a no-op, not a 409.
    inv = RunnerInvitation.objects.get(fleet=fleet)
    assert org["browser"].post(f"/api/harness/runner-invitations/{inv.pk}/approve").status_code == 200


def test_a_role_that_is_one_boxs_cannot_be_a_fleets(org):
    box = Runner.objects.create(name="cloud-ec2-2", kind=Runner.CLOUD, owner=org["user"], workspace=org["ws"])
    RunnerDeviceKey.objects.create(runner=box, kind=RunnerDeviceKey.AWS_IAM, role_arn=ROLE,
                                   jkt=aws_iam_proof.role_jkt(ROLE), status=RunnerDeviceKey.ACTIVE)
    assert _ask(org).status_code == 422


def test_a_fleets_role_cannot_be_invited_as_one_box(org):
    _ask(org)
    res = _pat_client(org["pat"]).post("/api/harness/runner-invitations/", data={
        "name": "cloud-ec2-9", "workspace": "connect", "role_arn": ROLE}, content_type="application/json")
    assert res.status_code == 422


def test_min_members_is_at_least_one_and_not_above_max(org):
    assert _ask(org, min_members=0).status_code == 422
    assert _ask(org, min_members=4, max_members=2).status_code == 422


# ---- joining --------------------------------------------------------------------------

def test_an_instance_of_the_group_joins_as_its_own_runner(org, sts, aws):
    fleet = _approved_fleet(org)
    aws.add(I1)
    res = _join(sts, I1)
    assert res.status_code == 201, res.content
    member = Runner.objects.get(pk=res.json()["runner_id"])
    assert member.name == "dimagi-0123456789abcdef0" and member.fleet == fleet
    assert member.instance_id == I1 and member.owner == org["user"] and member.workspace_id == "connect"
    assert member.account_list == fleet.account_list and member.power == Runner.POWER_ON
    assert member.machine_id == f"{ROLE}/{I1}"
    key = member.device_keys.get()
    assert key.jkt == aws_iam_proof.member_jkt(ROLE, I1) and key.status == RunnerDeviceKey.ACTIVE
    assert key.ecdh_approved_at is not None and key.approved_by == org["user"]
    assert Activity.objects.filter(kind="runner.paired", ref=str(member.pk)).exists()


def test_the_same_instance_again_reattaches(org, sts, aws):
    _approved_fleet(org)
    aws.add(I1)
    first = _join(sts, I1).json()["runner_id"]
    cache.clear()
    again = _join(sts, I1)
    assert again.status_code == 200 and again.json() == {**again.json(), "status": "reattached",
                                                           "runner_id": first}
    assert Runner.objects.filter(fleet__name="dimagi").count() == 1


def test_nothing_joins_a_fleet_before_its_approval(org, sts, aws):
    _ask(org)
    aws.add(I1)
    res = _join(sts, I1)
    assert res.status_code == 202 and res.json()["status"] == "waiting"
    assert not Runner.objects.exists()


@pytest.mark.parametrize("case", ["not-in-group", "stopped", "no-instance", "other-group", "wrong-name",
                                  "not-an-instance"])
def test_an_instance_aws_does_not_vouch_for_is_refused(org, sts, aws, case):
    _approved_fleet(org)
    name = None
    if case == "not-in-group":
        aws.add(I1, group="")
    elif case == "stopped":
        aws.add(I1, state="stopped")
    elif case == "other-group":
        aws.add(I1, group="someone-elses-group")
    elif case == "wrong-name":
        aws.add(I1)
        name = "dimagi-0fedcba9876543210"
    elif case == "not-an-instance":
        aws.add(I1)
    instance = "botocore-session-1" if case == "not-an-instance" else I1
    res = _join(sts, instance, name=name or f"dimagi-{I1.removeprefix('i-')}")
    assert res.status_code == 401
    assert res.json()["detail"] == "no approved pairing invitation matches this box's instance role and name"
    assert not Runner.objects.exists()


def test_a_retired_fleet_takes_no_one(org, sts, aws):
    fleet = _approved_fleet(org)
    fleets.retire(fleet)
    aws.add(I1)
    assert _join(sts, I1).status_code == 401


def test_an_owner_who_lost_the_workspace_loses_new_members(org, sts, aws):
    _approved_fleet(org)
    WorkspaceMembership.objects.filter(user=org["user"]).update(role=WorkspaceMembership.VIEWER)
    aws.add(I1)
    assert _join(sts, I1).status_code == 401


def test_each_member_signs_in_as_itself_and_only_itself(org, sts, aws):
    _approved_fleet(org)
    aws.add(I1)
    aws.add(I2)
    one = Runner.objects.get(pk=_join(sts, I1).json()["runner_id"])
    two = Runner.objects.get(pk=_join(sts, I2).json()["runner_id"])
    htu = f"http://testserver{SESSIONS}"

    def sign_in(instance, runner):
        sts.arn = assumed(instance)
        return Client().post(SESSIONS, data={"runner": str(runner.pk)}, content_type="application/json",
                             HTTP_X_CANOPY_AWS_PROOF=_proof(htu))

    assert sign_in(I1, one).status_code == 201
    assert sign_in(I2, two).status_code == 201
    assert sign_in(I1, two).status_code == 401  # one member is never another
    # The role on its own is nobody.
    sts.arn = ROLE.replace(":iam::", ":sts::").replace(":role/", ":assumed-role/") + "/not-an-instance"
    res = Client().post(SESSIONS, data={"runner": str(one.pk)}, content_type="application/json",
                        HTTP_X_CANOPY_AWS_PROOF=_proof(htu))
    assert res.status_code == 401


def test_a_fleets_role_cannot_enroll_a_device_key(org, sts, aws, monkeypatch):
    _approved_fleet(org)
    box = Runner.objects.create(name="cloud-ec2-2", kind=Runner.CLOUD, owner=org["user"], workspace=org["ws"])
    monkeypatch.setattr(aws_iam_proof, "verify", lambda proof, request: ROLE)
    res = _pat_client(org["pat"]).post("/api/runner-device-keys/", data={
        "runner": str(box.pk), "kind": "aws-iam", "role_arn": ROLE, "proof": "p"},
        content_type="application/json")
    assert res.status_code == 422


# ---- the account list ---------------------------------------------------------------

def _member(fleet, instance, *, power=Runner.POWER_ON, online=True, **kw):
    now = timezone.now()
    return Runner.objects.create(
        name=fleets.member_name(fleet, instance), kind=Runner.CLOUD, owner=fleet.owner,
        workspace=fleet.workspace, fleet=fleet, instance_id=instance, account_list=fleet.account_list,
        power=power, power_changed_at=now - dt.timedelta(hours=2),
        status=Runner.ONLINE if online else Runner.DISCONNECTED,
        last_heartbeat_at=now if online else now - dt.timedelta(hours=1),
        capabilities={"sessions": True}, **kw)


def test_every_member_reads_the_fleets_one_list(org):
    fleet = _approved_fleet(org)
    one, two = _member(fleet, I1), _member(fleet, I2)
    RunnerLogin.objects.create(account_list=fleet.account_list, key="aaaa1111", kind=RunnerLogin.TOKEN,
                               name="jj@dimagi.com")
    assert [e.key for e in harness_runners._entries(one)] == ["aaaa1111"]
    assert [e.key for e in harness_runners._entries(two)] == ["aaaa1111"]
    harness_runners._touch(one)
    # A change seen from one member moves every member's stamp: each re-reads.
    assert set(RunnerCredential.objects.values_list("runner_id", flat=True)) == {one.pk, two.pk}


def test_a_member_cannot_hold_a_full_login(org):
    fleet = _approved_fleet(org)
    one = _member(fleet, I1)
    res = org["browser"].post(f"/api/harness/runners/{one.pk}/logins")
    assert res.status_code == 409, res.content
    assert not RunnerLogin.objects.exists()
    # Nor does a login found on its disk join the shared list.
    harness_runners.report_runner_logins(one, [], adopt_default=True)
    assert not RunnerLogin.objects.exists()


def test_the_first_members_owner_is_told_the_key_is_theirs_to_give(org, sts, aws, mailoutbox,
                                                                   django_capture_on_commit_callbacks):
    """Its vault serves runners only, so no keeper can ever pass a machine the key: the
    notice must not blame a keeper for being offline."""
    from django.utils import timezone

    from apps.agents.credentials import zk_notify
    from apps.agents.models import VaultKeyWrap

    fleet = _approved_fleet(org)
    aws.add(I1)
    one = Runner.objects.get(pk=_join(sts, I1).json()["runner_id"])
    fleet.refresh_from_db()
    vault = fleet.account_list.vaults.get()
    type(vault).objects.filter(pk=vault.pk).update(kv=1)
    VaultKeyWrap.objects.create(vault=vault, kv=1, kind=VaultKeyWrap.MEMBER, user=fleet.owner, wrap={"ct": "x"})
    from apps.attention import alerts

    mailoutbox.clear()
    t0 = timezone.now()
    zk_notify.sweep(t0)
    with django_capture_on_commit_callbacks(execute=True):
        assert zk_notify.sweep(t0 + zk_notify.GRACE) == 1
    alerts.notify_new_blocking(t0 + zk_notify.GRACE)
    [msg] = mailoutbox  # the unified alert's notice, handed to the owner alone
    assert msg.to == [fleet.owner.email]
    assert msg.subject == f"Canopy: your runner {one.name} needs the key to its Claude credentials"
    assert "keeper" not in msg.body and "you need to" in msg.body
    assert "once for the dimagi fleet" in msg.body


def test_a_fleets_waiting_machines_are_one_question_not_one_each(org, sts, aws):
    """Every member holds the tree's one key, so a grant to any of them reaches all: the
    owner is asked once, and asked again only if that machine stops waiting first."""
    from django.utils import timezone

    from apps.agents.credentials import zk_notify
    from apps.agents.models import VaultKeyWrap, ZkGrantNotice

    fleet = _approved_fleet(org)
    aws.add(I1)
    _join(sts, I1)
    aws.add(I2)
    cache.clear()
    _join(sts, I2)
    fleet.refresh_from_db()
    vault = fleet.account_list.vaults.get()
    type(vault).objects.filter(pk=vault.pk).update(kv=1)
    VaultKeyWrap.objects.create(vault=vault, kv=1, kind=VaultKeyWrap.MEMBER, user=fleet.owner, wrap={"ct": "x"})

    t0 = timezone.now()
    zk_notify.sweep(t0)
    assert zk_notify.sweep(t0 + zk_notify.GRACE) == 1
    notices = ZkGrantNotice.objects.filter(vault=vault, kind="device")
    assert sorted(bool((n.notified or {}).get("folded_into_fleet")) for n in notices) == [False, True]
    assert zk_notify.sweep(t0 + 2 * zk_notify.GRACE) == 0  # still one question

    # The machine it asked about leaves; the other still waits, so it is asked about now.
    asked = next(n for n in notices if not (n.notified or {}).get("folded_into_fleet"))
    Runner.objects.filter(device_keys__pk=asked.target).update(status=Runner.RETIRED)
    assert zk_notify.sweep(t0 + 3 * zk_notify.GRACE) == 1
    asked.refresh_from_db()
    assert asked.cleared_at is not None


def test_a_new_member_is_given_the_fleets_copy_of_the_vault_key(org, sts, aws):
    from apps.agents.credentials import workspace_vaults
    from apps.agents.models import VaultKeyWrap

    fleet = _approved_fleet(org)
    aws.add(I1)
    one = Runner.objects.get(pk=_join(sts, I1).json()["runner_id"])
    fleet.refresh_from_db()
    vault = fleet.account_list.vaults.get()
    # The set's vault is made with the first member, and serves it.
    assert vault is not None and [r.pk for r in workspace_vaults.serving_runners(vault)] == [one.pk]
    # The owner's browser grants the first member (a person, once per fleet)…
    type(vault).objects.filter(pk=vault.pk).update(kv=1)
    VaultKeyWrap.objects.create(vault=vault, kv=1, kind=VaultKeyWrap.DEVICE,
                                device_key=one.device_keys.get(), wrap={"alg": "ecdh-es", "ct": "x"})
    fleets.refresh_wraps(fleet)
    fleet.refresh_from_db()
    assert fleet.vault_wraps == {str(vault.pk): {"kv": 1, "wrap": {"alg": "ecdh-es", "ct": "x"}}}
    # …and every member after it gets the same ciphertext, with no one.
    aws.add(I2)
    cache.clear()
    two = Runner.objects.get(pk=_join(sts, I2).json()["runner_id"])
    w = VaultKeyWrap.objects.get(vault=vault, device_key__runner=two)
    assert w.kv == 1 and w.wrap == {"alg": "ecdh-es", "ct": "x"}


# ---- the scaler -----------------------------------------------------------------------

@pytest.fixture
def world(org, aws):
    fleet = _approved_fleet(org)
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=org["ws"], owner=org["user"])
    aws.add(I1)
    one = _member(fleet, I1)
    RunnerAssignment.objects.create(agent=agent, runner=one, rank=0)
    return {"fleet": fleet, "agent": agent, "one": one, "org": org}


def _turn(agent, key, *, age_seconds=0, **kw):
    turn = Turn.objects.create(agent=agent, origin=Turn.ORIGIN_API, idempotency_key=key,
                               routing=Turn.ANY, **kw)
    if age_seconds:
        Turn.objects.filter(pk=turn.pk).update(created_at=timezone.now() - dt.timedelta(seconds=age_seconds))
        turn.refresh_from_db()
    return turn


def test_turns_waiting_on_capacity_grow_the_fleet(world, aws):
    other = Agent.objects.create(slug="eva", name="Eva", workspace=world["org"]["ws"])
    third = Agent.objects.create(slug="ada", name="Ada", workspace=world["org"]["ws"])
    for a in (other, third):
        RunnerAssignment.objects.create(agent=a, runner=world["one"], rank=0)
    _turn(other, "k1", age_seconds=120)
    _turn(third, "k2", age_seconds=120)
    _turn(world["agent"], "k3", age_seconds=120)

    fleets.tick()
    assert aws.calls == [("desired", 3)]  # ceil(3 / 2 turns) = 2 more members
    assert Activity.objects.filter(kind="runner.fleet.scaled").exists()


def test_growth_stops_at_max_members(world, aws):
    RunnerFleet.objects.filter(pk=world["fleet"].pk).update(max_members=2)
    for i in range(6):
        a = Agent.objects.create(slug=f"a{i}", name=f"A{i}", workspace=world["org"]["ws"])
        RunnerAssignment.objects.create(agent=a, runner=world["one"], rank=0)
        _turn(a, f"k{i}", age_seconds=120)
    fleets.tick()
    assert aws.calls == [("desired", 2)]


def test_a_fresh_turn_grows_nothing(world, aws):
    _turn(world["agent"], "running", status=Turn.RUNNING, claimed_by=world["one"], claimed_at=timezone.now())
    other = Agent.objects.create(slug="eva", name="Eva", workspace=world["org"]["ws"])
    RunnerAssignment.objects.create(agent=other, runner=world["one"], rank=0)
    _turn(other, "fresh", age_seconds=5)
    fleets.tick()
    assert aws.calls == []


def test_members_coming_up_absorb_waiting_turns_before_more_are_asked_for(world, aws):
    aws.add(I2, lifecycle="Pending")
    aws.desired = 2
    other = Agent.objects.create(slug="eva", name="Eva", workspace=world["org"]["ws"])
    RunnerAssignment.objects.create(agent=other, runner=world["one"], rank=0)
    _turn(other, "k1", age_seconds=120)
    fleets.tick()
    assert aws.calls == []


def test_a_member_in_the_warm_pool_reads_stopped_and_on_its_way(world, aws):
    aws.instances[I1]["lifecycle"] = "Warmed:Stopped"
    fleets.tick()
    one = Runner.objects.get(pk=world["one"].pk)
    assert one.power == Runner.POWER_STOPPED and one.wakeable
    # The claim gives it nothing; the reach readers count it as on its way.
    turn = _turn(world["agent"], "k1")
    assert claim.claim_next_turn(one) is None
    assert claim.turn_reach(turn).kind == claim.LIVE


def test_an_idle_member_is_emptied_then_deleted(world, aws):
    aws.add(I2)
    aws.desired = 2
    _member(world["fleet"], I2)
    fleets.tick()
    (leave,) = RunnerLeave.objects.select_related("runner")
    assert aws.calls == [] and claim.claim_next_turn(leave.runner) is None
    fleets.tick()
    m = Runner.objects.get(pk=leave.runner_id)
    assert m.power == Runner.POWER_STOPPED
    assert aws.calls == [("protect", m.instance_id, False), ("desired", 1)]
    assert aws.settle() == [m.instance_id]
    fleets.tick()
    m.refresh_from_db()
    assert m.status == Runner.RETIRED and aws.calls[2:] == []


def test_work_waiting_while_a_member_is_emptied_keeps_it_rather_than_starting_another(world, aws):
    aws.add(I2)
    aws.desired = 2
    _member(world["fleet"], I2)
    fleets.tick()
    assert RunnerLeave.objects.count() == 1
    _turn(world["agent"], "k1", age_seconds=120)
    fleets.tick()
    assert not RunnerLeave.objects.exists() and aws.calls == []


def test_a_member_from_the_warm_pool_is_protected(world, aws):
    aws.instances[I1]["protected"] = False
    fleets.tick()
    assert aws.calls == [("protect", I1, True)]


def test_the_fleet_never_shrinks_below_min_members(world, aws):
    fleets.tick()
    fleets.tick()
    assert not RunnerLeave.objects.exists() and aws.calls == []


def test_a_busy_member_is_never_emptied(world, aws):
    aws.add(I2)
    aws.desired = 2
    two = _member(world["fleet"], I2)
    Runner.objects.filter(pk=world["one"].pk).update(power_changed_at=timezone.now())
    _turn(world["agent"], "running", status=Turn.RUNNING, claimed_by=two, claimed_at=timezone.now())
    fleets.tick()
    assert not RunnerLeave.objects.filter(runner=two).exists()


def test_a_member_whose_instance_left_the_group_is_retired_and_its_turn_queued_again(world, aws):
    running = _turn(world["agent"], "running", status=Turn.RUNNING, claimed_by=world["one"],
                    claimed_at=timezone.now())
    del aws.instances[I1]
    fleets.tick()
    one = Runner.objects.get(pk=world["one"].pk)
    assert one.status == Runner.RETIRED
    running.refresh_from_db()
    assert running.status == Turn.QUEUED and running.claimed_by_id is None and running.attempts == 1


def test_a_retired_fleets_members_are_retired_once_its_group_is_deleted(world, aws):
    fleets.retire(world["fleet"])
    aws.deleted = True
    fleets.tick()
    assert Runner.objects.get(pk=world["one"].pk).status == Runner.RETIRED
    # Nothing is left to read: the fleet drops out of the tick.
    assert fleets.tick() == {}


def test_a_retired_fleet_whose_group_can_no_longer_be_read_retires_its_members(world, aws):
    fleets.retire(world["fleet"])
    aws.refused = True
    fleets.tick()
    assert Runner.objects.get(pk=world["one"].pk).status == Runner.RETIRED


def test_an_active_fleets_unreadable_group_retires_no_one(world, aws):
    aws.refused = True
    fleets.tick()  # logged as a failed tick, never raised
    assert Runner.objects.get(pk=world["one"].pk).status != Runner.RETIRED


def test_an_active_fleets_missing_group_retires_no_one(world, aws):
    aws.deleted = True
    fleets.tick()
    assert Runner.objects.get(pk=world["one"].pk).status != Runner.RETIRED


def test_a_chat_on_a_gone_member_moves_to_a_live_one(world, aws):
    aws.add(I2)
    aws.desired = 2
    two = _member(world["fleet"], I2)
    RunnerAssignment.objects.create(agent=world["agent"], runner=two, rank=1)
    org = world["org"]
    session = Session.objects.create(workspace=org["ws"], created_by=org["user"], agent=world["agent"])
    RunnerBinding.objects.create(session=session, runner=world["one"], session_key="abc", host="h")
    queued = Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_API,
                                 idempotency_key="chat-1", prompt="hello", enqueued_by=org["user"])
    aws.instances[I1]["lifecycle"] = "Warmed:Stopped"
    # Stopped: it has stopped heartbeating, so it cannot hand anything over.
    Runner.objects.filter(pk=world["one"].pk).update(
        status=Runner.DISCONNECTED, last_heartbeat_at=timezone.now() - dt.timedelta(minutes=5))
    fleets.tick()
    session.runner_binding.refresh_from_db()
    assert session.runner_binding.runner_id == two.pk
    queued.refresh_from_db()
    assert queued.pinned_runner_id == two.pk and queued.status == Turn.QUEUED
    # The transfer turn (NO SNAPSHOT: the old member was asleep) runs first: the
    # claim holds the waiting message behind it (`routing.transfer_held_q`).
    from apps.harness import routing

    transfer = session.handoffs.get().turn
    assert transfer is not None and transfer.pk != queued.pk and transfer.pinned_runner_id == two.pk
    assert routing.blocking_turn(queued).pk == transfer.pk


def _idle_chat(world, key="abc", **kw):
    org = world["org"]
    session = Session.objects.create(workspace=org["ws"], created_by=org["user"], agent=world["agent"], **kw)
    RunnerBinding.objects.create(session=session, runner=world["one"], session_key=key, host="h")
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                        idempotency_key=f"done-{key}", prompt="hello", enqueued_by=org["user"],
                        turn_mode="manual", status=Turn.DONE, claimed_by=world["one"],
                        claimed_at=timezone.now(), finished_at=timezone.now())
    return session


def _vanish(world, aws):
    """AWS terminated the machine itself (a failed status check): no leave emptied it."""
    del aws.instances[I1]
    Runner.objects.filter(pk=world["one"].pk).update(
        status=Runner.DISCONNECTED, last_heartbeat_at=timezone.now() - dt.timedelta(minutes=10))


def test_an_idle_open_chat_on_a_machine_that_vanished_moves_to_a_live_one(world, aws):
    aws.add(I2)
    aws.desired = 2
    two = _member(world["fleet"], I2)
    RunnerAssignment.objects.create(agent=world["agent"], runner=two, rank=1)
    chat, closed = _idle_chat(world), _idle_chat(world, "closed", status=Session.ARCHIVED)
    _vanish(world, aws)
    fleets.tick()
    chat.runner_binding.refresh_from_db()
    closed.runner_binding.refresh_from_db()
    assert chat.runner_binding.runner_id == two.pk
    assert closed.runner_binding.runner_id == world["one"].pk
    handoff = chat.handoffs.get()
    assert handoff.capture_status == "unreachable" and handoff.turn.pinned_runner_id == two.pk
    fleets.tick()
    assert chat.handoffs.count() == 1  # moved once


def test_an_idle_chat_waits_for_a_machine_when_none_is_in_service_yet(world, aws):
    chat = _idle_chat(world)
    _vanish(world, aws)
    fleets.tick()
    chat.runner_binding.refresh_from_db()
    assert chat.runner_binding.runner_id == world["one"].pk
    aws.add(I2)
    two = _member(world["fleet"], I2)
    RunnerAssignment.objects.create(agent=world["agent"], runner=two, rank=1)
    fleets.tick()
    chat.runner_binding.refresh_from_db()
    assert chat.runner_binding.runner_id == two.pk


def test_fail_over_never_picks_a_leaving_member(world, aws):
    aws.add(I2)
    aws.add(I3)
    aws.desired = 3
    two, three = _member(world["fleet"], I2), _member(world["fleet"], I3)
    RunnerLeave.objects.create(runner=three, to_runner=two, started_by=world["org"]["user"])
    # `three` would be the least loaded, and placement refuses it.
    Turn.objects.create(agent=world["agent"], origin=Turn.ORIGIN_API, idempotency_key="busy",
                        status=Turn.RUNNING, claimed_by=two)
    org = world["org"]
    session = Session.objects.create(workspace=org["ws"], created_by=org["user"], agent=world["agent"])
    RunnerBinding.objects.create(session=session, runner=world["one"], session_key="abc", host="h")
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_API, idempotency_key="chat-1",
                        prompt="hello", enqueued_by=org["user"])
    aws.instances[I1]["lifecycle"] = "Warmed:Stopped"
    Runner.objects.filter(pk=world["one"].pk).update(
        status=Runner.DISCONNECTED, last_heartbeat_at=timezone.now() - dt.timedelta(minutes=5))
    fleets.tick()
    session.runner_binding.refresh_from_db()
    assert session.runner_binding.runner_id == two.pk


def test_a_leaving_member_that_still_holds_work_is_not_deleted(world, aws):
    from apps.canopy_sessions.models import SessionHandoff
    aws.add(I2)
    aws.desired = 2
    two = _member(world["fleet"], I2)
    Runner.objects.filter(pk=two.pk).update(power_changed_at=timezone.now() - dt.timedelta(hours=5))
    RunnerLeave.objects.create(runner=two, to_runner=world["one"], started_by=world["org"]["user"])
    org = world["org"]
    s = Session.objects.create(workspace=org["ws"], created_by=org["user"])
    SessionHandoff.objects.create(session=s, source_runner=two, target_runner=world["one"],
                                  source_session_key="k", close_status=SessionHandoff.KEPT,
                                  settled_at=timezone.now())
    fleets.tick()
    fleets.tick()
    assert Runner.objects.get(pk=two.pk).power == Runner.POWER_ON and ("desired", 1) not in aws.calls


def test_a_chat_on_a_member_that_still_answers_is_left_where_it_is(world, aws):
    aws.add(I2)
    aws.desired = 2
    _member(world["fleet"], I2)
    org = world["org"]
    session = Session.objects.create(workspace=org["ws"], created_by=org["user"], agent=world["agent"])
    RunnerBinding.objects.create(session=session, runner=world["one"], session_key="abc", host="h")
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_API, idempotency_key="chat-1",
                        prompt="hello", enqueued_by=org["user"])
    aws.instances[I1]["lifecycle"] = "Warmed:Stopped"  # heartbeating still: its chats wait
    fleets.tick()
    session.runner_binding.refresh_from_db()
    assert session.runner_binding.runner_id == world["one"].pk


def test_one_fleets_aws_error_does_not_stop_another(world, monkeypatch):
    def boom(region):
        raise fleets.AwsError("throttled")
    monkeypatch.setattr(fleets, "get", boom)
    assert fleets.tick() == {}


# ---- a member is routed as its fleet ---------------------------------------------------

I3 = "i-0aaaabbbbccccdddd"


def _routes(runner):
    return (sorted(RunnerAssignment.objects.filter(runner=runner).values_list("agent__slug", "source", "enabled")),
            sorted(WorkspaceRunnerOrder.objects.filter(runner=runner).values_list("workspace_id", "enabled")))


def test_a_member_the_scaler_adds_joins_routed_as_the_fleet(world, sts, aws):
    WorkspaceRunnerOrder.objects.create(workspace=world["org"]["ws"], runner=world["one"], rank=0)
    fleets.tick()  # the fleet keeps its routing
    aws.add(I2)
    res = _join(sts, I2)
    assert res.status_code == 201, res.content
    new = Runner.objects.get(pk=res.json()["runner_id"])
    assert _routes(new) == _routes(world["one"]) == ([("echo", "", True)], [(world["org"]["ws"].slug, True)])
    # So the work it was added for reaches it.
    turn = _turn(world["agent"], "k1")
    assert turn.pk in fleets._covered([new], [turn])[new.pk]


def test_a_change_to_one_members_routing_reaches_every_member(world, aws):
    aws.add(I2)
    two = _member(world["fleet"], I2)
    fleets.tick()
    assert _routes(two) == _routes(world["one"])
    eva = Agent.objects.create(slug="eva", name="Eva", workspace=world["org"]["ws"], owner=world["org"]["user"])
    RunnerAssignment.objects.create(agent=eva, runner=two, rank=1)                    # added on one
    RunnerAssignment.objects.filter(runner=world["one"], agent=world["agent"]).update(enabled=False)  # switched off on one
    fleets.tick()
    assert _routes(world["one"]) == _routes(two) == ([("echo", "", False), ("eva", "", True)], [])
    RunnerAssignment.objects.filter(runner=world["one"], agent=eva).delete()          # taken off one
    fleets.tick()
    assert _routes(world["one"]) == _routes(two) == ([("echo", "", False)], [])


def test_the_fleets_routing_outlives_every_member(world, sts, aws):
    fleets.tick()
    del aws.instances[I1]
    fleets.tick()
    # Retired as the retire route retires: its rows go, so no Runners tab lists it.
    assert _routes(world["one"]) == ([], [])
    aws.add(I3)
    res = _join(sts, I3)
    new = Runner.objects.get(pk=res.json()["runner_id"])
    assert _routes(new) == ([("echo", "", True)], [])


def test_a_copy_saved_while_routing_carried_a_mode_still_routes_a_new_member(world, sts, aws):
    # A fleet copy written before turn mode left routing rows (now `TurnModeRule`)
    # holds `turn_mode` in each agent row; a member joining from it is routed all
    # the same, and the copy stops carrying the old field.
    fleets.tick()
    del aws.instances[I1]
    fleets.tick()
    fleet = RunnerFleet.objects.get(name="dimagi")
    fleet.routing = {k: ({**v, "turn_mode": "auto"} if json.loads(k)[0] == "a" else v)
                     for k, v in fleet.routing.items()}
    fleet.save(update_fields=["routing"])
    aws.add(I3)
    res = _join(sts, I3)
    new = Runner.objects.get(pk=res.json()["runner_id"])
    assert _routes(new) == ([("echo", "", True)], [])
    fleets.tick()
    fleet.refresh_from_db()
    assert not any("turn_mode" in v for v in fleet.routing.values())


# ---- a member built as a machine of several runners --------------------------------------

def _runner_jwk() -> dict:
    from canopy_sdk.keys import header_jwk
    from cryptography.hazmat.primitives.asymmetric import ec

    return device_keys.normalize_public_jwk(header_jwk(ec.generate_private_key(ec.SECP256R1())))


def _join_as_member(sts, instance, jwk, *, runners=None):
    sts.arn = assumed(instance)
    name = f"dimagi-{instance.removeprefix('i-')}"
    one = {"name": name, "public_jwk": jwk, "ecdh_public_jwk": ECDH, "ecdh_store": "kms-broker",
           "host": name, "capabilities": {"sessions": True}}
    body = {"name": name, "kind": "cloud", "proof": _proof(PAIR_HTU), "runners": runners or [one]}
    return Client().post(PAIR, data=body, content_type="application/json")


def test_a_member_built_as_one_runner_joins_and_signs_in_with_its_own_key(org, sts, aws):
    fleet = _approved_fleet(org)
    aws.add(I1)
    jwk = _runner_jwk()
    res = _join_as_member(sts, I1, jwk)
    assert res.status_code == 201, res.content
    body = res.json()
    member = Runner.objects.get(pk=body["runner_id"])
    assert body["runners"] == {member.name: str(member.pk)} and member.fleet == fleet
    assert member.capabilities["serves"] == {"kind": "tree", "root": "connect"}
    key = RunnerDeviceKey.objects.get(pk=body["device_keys"][member.name])
    assert key.kind == RunnerDeviceKey.SOFTWARE and key.status == RunnerDeviceKey.ACTIVE
    assert key.jkt == device_keys.thumbprint(jwk)
    # It holds the fleet's ECDH key, approved with the fleet, so the fleet's vault copies go to it.
    assert key.ecdh_jkt == device_keys.thumbprint(ECDH) and key.ecdh_approved_at is not None
    # The same instance again re-attaches: one runner, the same runner key.
    cache.clear()
    again = _join_as_member(sts, I1, jwk)
    assert again.status_code == 200 and again.json()["device_keys"] == body["device_keys"]
    assert Runner.objects.filter(fleet=fleet).count() == 1


def test_a_member_brings_no_runner_that_is_no_tree_of_its_fleet(org, sts, aws):
    # One runner per tree the fleet serves (tests/test_runner_fleet_trees.py); a name
    # that is none of its trees' refuses the whole member.
    _approved_fleet(org)
    aws.add(I1)
    two = [{"name": f"dimagi-{I1.removeprefix('i-')}", "public_jwk": _runner_jwk()},
           {"name": "dimagi-other", "public_jwk": _runner_jwk()}]
    assert _join_as_member(sts, I1, None, runners=two).status_code == 401


def test_a_key_rotated_onto_a_member_that_then_left_is_kept_for_the_next(org, sts, aws):
    """A vault's keeper wraps its new key to member one only; one leaves before the next
    tick. The tick gathers the fleet's copy BEFORE it retires one (and deletes one's
    copies), so the next member still gets the new key."""
    from apps.agents.models import VaultKeyWrap

    fleet = _approved_fleet(org)
    aws.add(I1)
    one = Runner.objects.get(pk=_join(sts, I1).json()["runner_id"])
    vault = RunnerFleet.objects.get(pk=fleet.pk).account_list.vaults.get()
    type(vault).objects.filter(pk=vault.pk).update(kv=2)
    VaultKeyWrap.objects.create(vault=vault, kv=2, kind=VaultKeyWrap.DEVICE,
                                device_key=one.device_keys.get(), wrap={"ct": "v2"})
    del aws.instances[I1]                       # one leaves before the tick
    fleets.tick()
    assert Runner.objects.get(pk=one.pk).status == Runner.RETIRED
    assert not VaultKeyWrap.objects.filter(device_key__runner=one).exists()
    assert RunnerFleet.objects.get(pk=fleet.pk).vault_wraps == {str(vault.pk): {"kv": 2, "wrap": {"ct": "v2"}}}
    aws.add(I2)
    cache.clear()
    two = Runner.objects.get(pk=_join(sts, I2).json()["runner_id"])
    assert VaultKeyWrap.objects.get(vault=vault, device_key__runner=two).wrap == {"ct": "v2"}


# ---- a member behind the deployed code leaves routed work to a current one -----------

CURRENT_SHA, STALE_SHA = "27f42ba53" + "0" * 31, "2ac4a0018" + "0" * 31


@pytest.fixture
def two_members(world, settings):
    """`one` behind the deployed runner code, `two` on it; both in the agent's order."""
    settings.RUNNER_CLOUD_CODE_SHA = CURRENT_SHA
    Runner.objects.filter(pk=world["one"].pk).update(code_sha=STALE_SHA)
    two = _member(world["fleet"], I2, code_sha=CURRENT_SHA)
    RunnerAssignment.objects.create(agent=world["agent"], runner=two, rank=0)
    return Runner.objects.get(pk=world["one"].pk), two


def test_a_behind_member_leaves_a_routed_turn_to_a_current_one_of_its_tree(world, two_members):
    behind, current = two_members
    turn = _turn(world["agent"], "routed")
    assert claim.claim_next_turn(behind) is None
    turn.refresh_from_db()
    assert turn.status == Turn.QUEUED
    # And the current one takes it at once: the behind one, though better ranked, does not
    # block it for the cascade's grace.
    assert claim.claim_next_turn(current).pk == turn.pk


def test_a_behind_member_still_claims_when_no_current_one_is_in_service(world, two_members):
    behind, current = two_members
    for change in ({"power": Runner.POWER_STOPPED}, {"code_sha": STALE_SHA}):
        Runner.objects.filter(pk=current.pk).update(**{"power": Runner.POWER_ON, "code_sha": CURRENT_SHA, **change})
        turn = _turn(world["agent"], f"k-{len(change)}-{next(iter(change))}")
        claimed = claim.claim_next_turn(behind)
        assert claimed is not None and claimed.pk == turn.pk
        Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)


def test_a_current_runner_of_another_tree_or_owner_does_not_make_it_yield(world, two_members, org):
    behind, current = two_members
    from django.contrib.auth import get_user_model  # noqa: PLC0415
    Runner.objects.filter(pk=current.pk).update(owner=get_user_model().objects.create(username="someone-else"))
    turn = _turn(world["agent"], "other-owner")
    assert claim.claim_next_turn(behind).pk == turn.pk
    # Another tree's runner on the same machines is not this tree's to yield to either.
    from apps.harness.models import RunnerFleetTree  # noqa: PLC0415
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    tree = RunnerFleetTree.objects.create(fleet=world["fleet"], workspace=org["ws"], requested_by=org["user"],
                                          status=RunnerFleetTree.ACTIVE, owner=org["user"])
    Runner.objects.filter(pk=current.pk).update(owner=org["user"], fleet_tree=tree)
    turn = _turn(world["agent"], "other-tree")
    assert claim.claim_next_turn(behind).pk == turn.pk


def test_a_behind_member_keeps_running_its_own_sessions_and_pins(world, two_members):
    behind, _current = two_members
    pinned = _turn(world["agent"], "pinned", pinned_runner=behind)
    assert claim.claim_next_turn(behind).pk == pinned.pk


def test_a_laptop_or_standalone_box_behind_its_code_is_unchanged(world, settings, org):
    settings.RUNNER_CODE_SHA = CURRENT_SHA
    laptop = Runner.objects.create(name="jj-mbp", kind=Runner.EMDASH, owner=org["user"], workspace=org["ws"],
                                   status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
                                   code_sha=STALE_SHA, capabilities={"sessions": True})
    assert not fleets.yields_to_current(laptop)
    assert not fleets.yields_to_current(Runner.objects.get(pk=world["one"].pk))


# ---- a chat waiting on a full member ---------------------------------------------------

def _sample(runner, *, cap=10, why="", at=None):
    from apps.harness.models import MachineSample
    MachineSample.objects.create(runner=runner, at=at or timezone.now(), turn_cap=cap, not_claiming=why)


@pytest.fixture
def full_one(world, aws):
    """`one` has no memory left; `two` is up and says it has room."""
    aws.add(I2)
    aws.desired = 2
    two = _member(world["fleet"], I2)
    RunnerAssignment.objects.create(agent=world["agent"], runner=two, rank=1)
    _sample(world["one"], why="memory")
    _sample(two)
    return {**world, "two": two}


def _waiting_chat(world, key="c1", *, age=200, bound=True, metadata=None, **turn):
    org = world["org"]
    session = Session.objects.create(workspace=org["ws"], created_by=org["user"], agent=world["agent"],
                                     metadata=metadata or {})
    if bound:
        RunnerBinding.objects.create(session=session, runner=world["one"], session_key=key, host="h")
    t = Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key=key,
                            prompt="hello", enqueued_by=org["user"], turn_mode="manual", **turn)
    Turn.objects.filter(pk=t.pk).update(created_at=timezone.now() - dt.timedelta(seconds=age))
    return session, t


def _on(session):
    return RunnerBinding.objects.get(session=session).runner_id


def test_a_chat_waiting_on_a_full_member_moves_with_its_work_to_one_with_room(full_one):
    session, turn = _waiting_chat(full_one)
    fleets.tick()
    assert _on(session) == full_one["two"].pk
    turn.refresh_from_db()
    assert turn.status == Turn.QUEUED and turn.pinned_runner_id == full_one["two"].pk
    handoff = session.handoffs.get()
    assert "was full with 1 message(s) waiting" in handoff.brief
    assert handoff.capture_status == "pending"  # the full machine still answers: it packs the work


@pytest.mark.parametrize("case", ["fresh", "not_full", "no_room", "silent", "pinned", "off"])
def test_a_chat_stays_on_its_member_when(full_one, settings, case):
    from apps.harness.models import MachineSample
    one, two = full_one["one"], full_one["two"]
    if case == "not_full":
        MachineSample.objects.filter(runner=one).update(not_claiming="")
    elif case == "no_room":
        MachineSample.objects.filter(runner=two).update(not_claiming="disk")
    elif case == "silent":
        MachineSample.objects.filter(runner=two).delete()
    elif case == "off":
        settings.RUNNER_FULL_MOVE_S = 0
    session, _ = _waiting_chat(full_one, age=60 if case == "fresh" else 200,
                               **({"pinned_runner": one} if case == "pinned" else {}))
    fleets.tick()
    assert _on(session) == one.pk


def test_one_chat_moves_to_a_target_each_tick_and_a_moved_chat_stays_put(full_one):
    from apps.harness.models import MachineSample
    first, _ = _waiting_chat(full_one, "c1", age=400)
    second, _ = _waiting_chat(full_one, "c2", age=300)
    fleets.tick()
    assert (_on(first), _on(second)) == (full_one["two"].pk, full_one["one"].pk)
    # Now `two` is the full one: the chat that just moved is not sent straight back.
    MachineSample.objects.filter(runner=full_one["two"]).update(not_claiming="memory")
    MachineSample.objects.filter(runner=full_one["one"]).update(not_claiming="")
    fleets.tick()
    assert _on(first) == full_one["two"].pk


def test_a_new_chat_on_the_fleet_is_placed_again_but_a_chosen_machine_is_kept(full_one):
    one, two = full_one["one"], full_one["two"]
    _, fleet_turn = _waiting_chat(full_one, "c1", bound=False, pinned_runner=one,
                                  metadata={"requested_fleet_id": str(full_one["fleet"].pk)})
    _, chosen = _waiting_chat(full_one, "c2", bound=False, pinned_runner=one)
    fleets.tick()
    fleets.tick()
    fleet_turn.refresh_from_db()
    chosen.refresh_from_db()
    assert (fleet_turn.pinned_runner_id, chosen.pinned_runner_id) == (two.pk, one.pk)


def test_choosing_the_fleet_avoids_a_full_member_and_place_takes_a_fleet(full_one):
    from apps.canopy_sessions import placement
    one, two = full_one["one"], full_one["two"]
    Turn.objects.create(agent=full_one["agent"], origin=Turn.ORIGIN_API, idempotency_key="busy",
                        status=Turn.RUNNING, claimed_by=two)  # fewer turns on `one`, which is full
    session, turn = _waiting_chat(full_one, bound=False, pinned_runner=one)
    assert placement.fleet_member_for(session, full_one["fleet"].pk).pk == two.pk
    placement.place_queued_turn(session=session, placement=f"fleet:{full_one['fleet'].pk}",
                                user=full_one["org"]["user"])
    turn.refresh_from_db()
    assert turn.pinned_runner_id == two.pk


def test_a_transfer_takes_a_message_pinned_to_the_old_machine_along(full_one):
    from apps.canopy_sessions import placement
    session, turn = _waiting_chat(full_one, pinned_runner=full_one["one"])
    placement.transfer_session(session=session, placement=str(full_one["two"].pk),
                               user=full_one["org"]["user"])
    turn.refresh_from_db()
    assert turn.pinned_runner_id == full_one["two"].pk
