"""Runner fleets: interchangeable cloud runners that canopy-web grows and shrinks
with the work waiting for them.

A fleet is ONE EC2 Auto Scaling group. A person approves it once — its
`RunnerInvitation`, from a browser behind a passkey; no token can — and from then
on an instance joins by itself when AWS says it is the group's:

* STS: the instance signs as `assumed-role/<the fleet's role>/<i-…>`. The role
  trusts only `ec2.amazonaws.com`, so the session name is the instance id, set by
  EC2 — not by anything the box chose.
* EC2: that instance is pending or running and carries the reserved tag
  `aws:autoscaling:groupName = <the fleet's group>`. No caller can set an `aws:`
  tag; only Auto Scaling does.

Each member is its own runner: its own device key (role + instance,
`aws_iam_proof.member_jkt`), its own `machine_id`, its own name
(`<fleet>-<instance id>`). They share what makes them interchangeable: the
fleet's KMS ECDH key (only the role can use it), so canopy-web hands a new
member the fleet's copy of each vault key, ciphertext it cannot open
(`_give_wraps`); and the fleet's account list, which every member reads as its
own list (`runners.list_owner`).

One job on the off-request clock (`apps/common/ticks.py`), `tick`, every
RUNNER_SCALER_TICK_S (default 30 s), per active fleet:

1. read the group; a member's `power` follows its instance (`InService` on,
   `Pending` waking, `Warmed:*` stopped: a spare that is set up and has never done
   work). A member whose instance left the group is
   retired, and a turn it was running is queued again;
2. **fail over**: a chat bound to a member that is gone, with a turn waiting, is
   moved to a live member (`placement.move_queued_turns`, carrying its work when the
   old member still answers, else from its history) — before demand is measured,
   so a moved turn counts against the member it moved to. A chat that has waited
   RUNNER_FULL_MOVE_S (20 s) on a live member that is FULL moves to one with room
   (`relieve_full`);
3. **grow** by one as soon as NO machine in service has room for a heavy turn
   (`capacity.Room.has`: measured memory and processor, never a count of turns), before
   anyone waits; and when turns the fleet could take have waited past RUNNER_WAKE_AFTER_S
   (30 s) anyway: `ceil(starving / member_turns)` more, up to `max_members`. Not counted:
   a turn queued only behind its own agent's or session's current turn, and a chat on a
   full machine that a sibling has room for (it moves; a new machine is no use to it);
4. **replace and remove** used machines (`fleet_replacements.py`): one that has reached
   the fleet's age, that a person asked to replace, or that the fleet has not needed for
   RUNNER_IDLE_STOP_S (10 min) above `min_members` (idle, or another machine would still
   have room with its work too) is emptied and then deleted with its
   disk, one at a time. AWS never picks a member: every one is protected from scale-in
   until canopy-web has emptied it;
5. refresh the fleet's copy of each vault key from a member that holds it;
6. write down what it saw, what it decided and why (`fleet_minutes.py`), once a minute.

Members are routed AS THE FLEET (`sync_routing`): a member joins with the rows its
fleet holds in agents' runner lists and workspaces' runner orders, and each tick
first carries a change made to one member's rows (adding it to an agent, taking it
off one, switching it off) to every member. Without it a member the scaler added
would be in no list, and the work it was added for would never reach it.

**Several trees (`RunnerFleetTree`).** A fleet serves its own workspace tree, and
may serve more: then every member is a machine of several runners (one Unix user,
one runner, one KMS ECDH key per tree, as `runner.cfn.yaml` builds such a machine),
and everything above is per tree — a tree's own approval (by an admin of the tree's
root workspace, who owns its runners; `approve_tree`), its own key and copies,
its own account list, its own routing, fail-over only to its own runners. A
fleet's own tree is the fleet row; another is a `RunnerFleetTree` row; code that
treats both alike calls either a *holder* (`holder_of`). The scaler sizes ONE
group for every tree's work and counts INSTANCES: a member is idle, emptied and
deleted only with all its runners (`_instances`).
"""
from __future__ import annotations

import datetime as dt
import functools
import json
import logging
import math
import re
from dataclasses import dataclass

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Max, Q
from django.utils import timezone

from apps.common import crypto_registry, ticks
from apps.events import activity
from apps.workspaces import permissions as perms

from . import (
    account_lists,
    aws_iam_proof,
    capacity,
    device_keys,
    fleet_charters,
    fleet_minutes,
    fleet_replacements,
    fleet_rsa,
    machine_names,
    mail_reading,
    runner_checks,
)
from .claim_reach import _assignment_rows_for_turns, _coverage
from .models import (
    SERVES,
    FleetHold,
    Runner,
    RunnerAccessToken,
    RunnerAssignment,
    RunnerAccountList,
    RunnerDeviceKey,
    RunnerFleet,
    RunnerFleetReplacement,
    RunnerFleetTree,
    RunnerInvitation,
    RunnerLeave,
    Turn,
    WorkspaceRunnerOrder,
)
from .routing import EXECUTING, ServingFacts, blocking_turn, prime_machine_runners, runner_tenant_slugs_of

logger = logging.getLogger(__name__)

#: A fleet's name: a slug short enough that `<name>-<17 hex>` is a runner name.
NAME = re.compile(r"^[a-z]([a-z0-9-]{0,38}[a-z0-9])?$")


def tick_every_s() -> float:
    return float(getattr(settings, "RUNNER_SCALER_TICK_S", 30) or 0)


def _seconds(name: str, default: int) -> dt.timedelta:
    return dt.timedelta(seconds=int(getattr(settings, name, default)))


def wake_after() -> dt.timedelta:
    return _seconds("RUNNER_WAKE_AFTER_S", 30)


def idle_stop_after() -> dt.timedelta:
    return _seconds("RUNNER_IDLE_STOP_S", 10 * 60)


def tree_grace() -> dt.timedelta:
    """How long a tree that lost a right is held before it is retired."""
    return _seconds("RUNNER_FLEET_TREE_GRACE_S", 24 * 3600)


def failover_after() -> dt.timedelta:
    return _seconds("RUNNER_FAILOVER_AFTER_S", 3 * 60)


def full_move_after() -> dt.timedelta:
    """How long a chat waits on a full member before it moves to one with room; 0 = never."""
    return _seconds("RUNNER_FULL_MOVE_S", 20)


#: A chat that just moved stays put this long, so it never bounces between busy machines.
MOVE_AGAIN_AFTER = dt.timedelta(minutes=15)

#: After growing, how long before growing again only because no machine has room.
SETTLE_FOR = dt.timedelta(minutes=5)
#: How long every machine must have had no room before the fleet grows for busy processors, or
#: for memory that only a guess at new turns says is gone.
BUSY_FOR = dt.timedelta(minutes=3)

#: How many chats one machine is given in one tick: what they take shows in its next sample.
MOVES_PER_TARGET = 3

#: How many times a turn whose member died is queued again before it is left lost.
MAX_REQUEUES = 2


def member_name(fleet: RunnerFleet, instance_id: str) -> str:
    return f"{fleet.name}-{instance_id.removeprefix('i-')}"


def tree_member_name(fleet: RunnerFleet, instance_id: str, tree: RunnerFleetTree) -> str:
    """The runner of `tree` on a member: as `cloud_runner.parse_runners` names a runner
    for a tree other than the machine's own, `<machine name>-<its id>`."""
    return f"{member_name(fleet, instance_id)}-{tree.workspace_id}"


#: A tree's id on a member (`tree:<slug>`, Unix user `cu-<slug>`, KMS key slot) — as
#: `cloud_runner._INSTANCE_ID` takes it.
TREE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,27}$")
#: The longest runner name (`RUNNER_NAME_PATTERN`), and the longest instance id's hex.
_RUNNER_NAME_MAX, _INSTANCE_HEX = 63, 17
#: How many trees besides its own a fleet's members can run: `ecdh-kms.cfn.yaml`'s key slots.
MAX_TREES = 4


#: A tree's name (`RunnerFleetTree.display_name`): as a fleet's, a slug.
TREE_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def default_tree_name(workspace: str, *, besides: RunnerFleetTree | None = None) -> str:
    """`<workspace>-fleet-<n>`, the first n no fleet and no other tree is named: what a tree is
    called until the fleet's owner renames it (as migration 0164 named the trees before it)."""
    taken = set(RunnerFleet.objects.values_list("name", flat=True))
    others = RunnerFleetTree.objects.exclude(display_name="")
    if besides is not None:
        others = others.exclude(pk=besides.pk)
    taken |= set(others.values_list("display_name", flat=True))
    n = 1
    while f"{workspace}-fleet-{n}" in taken:
        n += 1
    return f"{workspace}-fleet-{n}"


def rename_tree(tree: RunnerFleetTree, name: str, user) -> RunnerFleetTree:
    """The fleet's owner names what one more tree's people call the fleet. A slug, and no
    fleet's or other tree's name: a name that is another's would read as that fleet. Only
    the name people read changes; every runner keeps its name and id, so routing does too."""
    name = (name or "").strip()
    if tree.fleet.owner_id != user.pk:
        raise FleetRefused("only the fleet's owner names it for another organisation")
    if not TREE_NAME.fullmatch(name):
        raise FleetRefused("a name is lowercase letters, digits and '-', at most 40 characters")
    if RunnerFleet.objects.filter(name=name).exists() or \
            RunnerFleetTree.objects.filter(display_name=name).exclude(pk=tree.pk).exists():
        raise FleetRefused(f"'{name}' is already a fleet's name")
    RunnerFleetTree.objects.filter(pk=tree.pk).update(display_name=name, updated_at=timezone.now())
    tree.display_name = name
    return tree


def name_for(fleet: RunnerFleet, workspace: str) -> str:
    """The fleet as the people of `workspace` name it: its tree's name when the workspace is
    in a tree the fleet serves besides its own, else the fleet's (`machine_names.fleet_name`
    for a place that has a runner rather than a workspace)."""
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — as `request_tree`

    trees = [t for t in fleet.trees.all() if t.status != RunnerFleetTree.RETIRED]
    if not trees or not workspace:
        return fleet.name
    roots = wsvc.tree_roots({workspace, *(t.workspace_id for t in trees)})
    root = roots.get(workspace, workspace)
    for t in trees:
        if roots.get(t.workspace_id, t.workspace_id) == root:
            return machine_names.tree_name(t)
    return fleet.name


def holder_of(runner: Runner):
    """What a member runner is a runner OF: its `RunnerFleetTree`, else its fleet (the
    fleet's own tree). Both carry the fields a tree has: owner, approval, ECDH key,
    vault copies, routing, account list."""
    return runner.fleet_tree if runner.fleet_tree_id else runner.fleet


def _fleet_of(holder) -> RunnerFleet:
    return holder if isinstance(holder, RunnerFleet) else holder.fleet


def _members_of(holder):
    """The member runners of one tree of a fleet, retired ones included."""
    if isinstance(holder, RunnerFleet):
        return holder.members.filter(fleet_tree__isnull=True)
    return holder.members.all()


def _label(holder) -> str:
    fleet = _fleet_of(holder)
    return fleet.name if holder is fleet else f"{fleet.name}/{holder.workspace_id}"


# ── AWS, behind one seam ────────────────────────────────────────────────────
# Tests replace `get` (monkeypatch.setattr(fleets, "get", lambda region: fake)),
# so no test reaches AWS. The credentials are canopy-web's task role; each fleet's
# own stack grants it its group, and nothing else (runner/ec2/fleet.cfn.yaml).

class AwsError(Exception):
    """An AWS call failed. The message is safe to log."""


class Aws:
    def __init__(self, region: str):
        # boto3 is imported only by a process that makes the call (a web task's
        # tick, a join), not by every import of the harness.
        import boto3  # noqa: PLC0415 — see above
        from botocore.config import Config  # noqa: PLC0415 — see above

        cfg = Config(connect_timeout=5, read_timeout=15, retries={"max_attempts": 2, "mode": "standard"})
        self._ec2 = boto3.client("ec2", region_name=region, config=cfg)
        self._asg = boto3.client("autoscaling", region_name=region, config=cfg)

    def _call(self, what: str, fn, **kw):
        from botocore.exceptions import BotoCoreError, ClientError  # noqa: PLC0415 — as boto3

        try:
            return fn(**kw)
        except (ClientError, BotoCoreError) as e:
            raise AwsError(f"{what}: {e}") from e

    def instance(self, instance_id: str) -> dict | None:
        """`{"state", "group", "lifecycle"}` for one instance, or None when EC2 has
        no such instance. `group` is its reserved `aws:autoscaling:groupName` tag;
        `lifecycle` its state in that group ("" when it is in none)."""
        out = self._call("describe instance", self._ec2.describe_instances, InstanceIds=[instance_id])
        found = None
        for res in out.get("Reservations") or []:
            for inst in res.get("Instances") or []:
                tags = {t["Key"]: t["Value"] for t in inst.get("Tags") or []}
                found = {"state": (inst.get("State") or {}).get("Name", ""),
                         "group": tags.get("aws:autoscaling:groupName", "")}
        if found is None:
            return None
        asg = self._call("describe group instance", self._asg.describe_auto_scaling_instances,
                         InstanceIds=[instance_id])
        rows = asg.get("AutoScalingInstances") or []
        found["lifecycle"] = rows[0].get("LifecycleState", "") if rows else ""
        return found

    def group(self, name: str) -> dict | None:
        """`{"desired", "reuses", "instances": [{"id", "lifecycle", "protected"}]}` for the
        group and its warm pool, or None when there is no such group. `reuses`: a member
        scaled in is stopped and kept in the warm pool, not deleted."""
        out = self._call("describe group", self._asg.describe_auto_scaling_groups,
                         AutoScalingGroupNames=[name])
        groups = out.get("AutoScalingGroups") or []
        if not groups:
            return None
        g = groups[0]
        rows = [{"id": i["InstanceId"], "lifecycle": i.get("LifecycleState", ""),
                 "protected": bool(i.get("ProtectedFromScaleIn"))} for i in g.get("Instances") or []]
        warm = self._call("describe warm pool", self._asg.describe_warm_pool, AutoScalingGroupName=name)
        rows += [{"id": i["InstanceId"], "lifecycle": i.get("LifecycleState", ""), "protected": False}
                 for i in warm.get("Instances") or []]
        reuse = (warm.get("WarmPoolConfiguration") or {}).get("InstanceReusePolicy") or {}
        return {"desired": int(g.get("DesiredCapacity") or 0), "instances": rows,
                "reuses": bool(reuse.get("ReuseOnScaleIn"))}

    def console(self, instance_id: str) -> str:
        """The end of what the machine has printed since it last booted. AWS keeps 64 KB, and
        only of the latest boot."""
        out = self._call("read console", self._ec2.get_console_output, InstanceId=instance_id, Latest=True)
        return out.get("Output") or ""

    def set_desired(self, name: str, n: int) -> None:
        self._call("set desired capacity", self._asg.set_desired_capacity,
                   AutoScalingGroupName=name, DesiredCapacity=n, HonorCooldown=False)

    def protect(self, name: str, instance_id: str, protected: bool) -> None:
        self._call("set instance protection", self._asg.set_instance_protection,
                   AutoScalingGroupName=name, InstanceIds=[instance_id], ProtectedFromScaleIn=protected)


@functools.lru_cache(maxsize=8)
def get(region: str) -> Aws:
    return Aws(region)


# ── making and approving a fleet ────────────────────────────────────────────

class FleetRefused(ValueError):
    """A fleet that cannot be made as asked; the message says why."""


def create(*, user, name: str, workspace: str, role_arn: str, ecdh_public_jwk: dict | None, region: str,
           group_name: str, min_members: int, max_members: int, member_turns: int,
           account_list: RunnerAccountList | None = None,
           rsa_public_jwk: dict | None = None) -> RunnerInvitation:
    """A PENDING fleet, its account list, and the invitation its creator approves
    (the existing approve page). Nothing joins until that approval. `account_list`:
    one of the creator's existing sets for its members to read (others' runners may
    already read it, in this tree or another); else a new one, `<name> credentials`.
    `rsa_public_jwk`: the fleet's KMS RSA-4096 key, approved with the fleet (`fleet_rsa`)."""
    if not NAME.fullmatch(name):
        raise FleetRefused("a fleet's name is a lowercase slug of at most 40 characters")
    if not 1 <= min_members <= max_members:
        raise FleetRefused("min_members must be at least 1 and at most max_members")
    role = aws_iam_proof.canonical_role_arn(role_arn)
    jkt = aws_iam_proof.role_jkt(role)
    # A role is ONE thing: a fleet's (every member signs with it) or one box's
    # identity. Never both, or the box's key would sign in as the fleet.
    if RunnerDeviceKey.objects.filter(jkt=jkt).exists() or RunnerInvitation.objects.filter(
            role_jkt=jkt, fleet__isnull=True, consumed_at__isnull=True).exists():
        raise FleetRefused(f"{role} already belongs to a runner; a fleet needs a role of its own")
    ecdh = device_keys.normalize_public_jwk(ecdh_public_jwk) if ecdh_public_jwk else {}
    rsa_jwk = fleet_rsa.checked(rsa_public_jwk) if rsa_public_jwk else None
    if account_list is not None and account_list.owner_id != user.pk:
        raise FleetRefused("a fleet reads only an account list its creator owns")
    with transaction.atomic():
        existing = RunnerFleet.objects.select_for_update().filter(name=name).first()
        if existing is not None:
            if existing.status != RunnerFleet.PENDING or existing.owner_id != user.pk:
                raise FleetRefused(f"there is already a fleet named {name}")
            # Asking again before approving: the same fleet, as asked now.
            fleet = existing
            if fleet.role_jkt != jkt and RunnerFleet.objects.filter(role_jkt=jkt).exists():
                raise FleetRefused(f"{role} is another fleet's role")
            fleet.invitations.all().delete()
            if account_list is not None:
                fleet.account_list = account_list
        elif RunnerFleet.objects.filter(role_jkt=jkt).exists():
            raise FleetRefused(f"{role} is another fleet's role")
        else:
            alist = account_list or RunnerAccountList.objects.create(
                name=f"{name} credentials", workspace_id=workspace, owner=user)
            fleet = RunnerFleet(name=name, owner=user, account_list=alist)
        fleet.workspace_id, fleet.role_arn, fleet.role_jkt = workspace, role, jkt
        fleet.ecdh_public_jwk, fleet.region, fleet.group_name = ecdh, region, group_name
        fleet_rsa.offered(fleet, rsa_jwk)
        fleet.min_members, fleet.max_members, fleet.member_turns = min_members, max_members, member_turns
        fleet.save()
        return RunnerInvitation.objects.create(
            name=name, workspace_id=workspace, created_by=user, role_arn=role, role_jkt=jkt,
            ecdh_public_jwk=ecdh, fleet=fleet)


def approve(invitation: RunnerInvitation, user) -> None:
    """The creator approved a fleet's invitation (behind the passkey the route
    asked for): the fleet is active, and the invitation is used up — its members
    join on AWS's word (`join`), never on the invitation."""
    now = timezone.now()
    with transaction.atomic():
        fleet = RunnerFleet.objects.select_for_update().get(pk=invitation.fleet_id)
        if fleet.status == RunnerFleet.PENDING:
            fleet.status, fleet.approved_at, fleet.approved_by = RunnerFleet.ACTIVE, now, user
            # Its RSA key, when it came with the fleet, is approved by this one approval.
            more = fleet_rsa.approve_with(fleet, user, now)
            fleet.save(update_fields=["status", "approved_at", "approved_by", "updated_at", *more])
        RunnerInvitation.objects.filter(pk=invitation.pk, consumed_at__isnull=True).update(consumed_at=now)


def retire(fleet: RunnerFleet) -> None:
    """No more members join, and the scaler leaves its group alone. Its members
    are retired as their instances go (`fleet.sh down` sets the group to zero)."""
    for row in fleet.replacements.filter(status__in=RunnerFleetReplacement.OPEN).exclude(
            status=RunnerFleetReplacement.DELETING):
        fleet_replacements.cancel(row)
    RunnerFleet.objects.filter(pk=fleet.pk).update(status=RunnerFleet.RETIRED, updated_at=timezone.now())
    # Its owner retired it: every organisation's approval of it ends (`fleet_charters`).
    fleet_charters.withdraw_all(fleet=fleet, why="the fleet was retired")


def fleet_of_role(role_arn: str) -> RunnerFleet | None:
    return RunnerFleet.objects.filter(role_jkt=aws_iam_proof.role_jkt(role_arn)).first()


# ── more trees: offered by the fleet's owner, approved by an admin of the tree ──

def _key_jkt(jwk: dict | None) -> str:
    return device_keys.thumbprint(jwk) if jwk else ""


def tree_root(workspace_id: str) -> str:
    """The root of the tree `workspace_id` is in: what a tree's runners serve
    (`_serves_tree`), so where every right over them is asked."""
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — workspaces imports harness

    return wsvc.tree_roots({workspace_id}).get(workspace_id, workspace_id)


def operator_may_serve(fleet: RunnerFleet, root: str) -> bool:
    """The fleet's owner holds root on every member, so they must be able to run work
    in the WHOLE tree its runners serve: `agent.work` at the tree's root, as an
    invitation's creator must in every runner's workspace."""
    owner = fleet.owner
    return owner.is_active and perms.can(owner, root, perms.AGENT_WORK)


def is_tree_admin(user, tree: RunnerFleetTree) -> bool:
    """An admin of the tree's ROOT workspace: who may approve, or withdraw, the
    fleet's machines for that tree (`runners.route` — deciding which boxes take a
    workspace's work is an admin's)."""
    return (user.is_active and getattr(user, "agent_identity", None) is None
            and perms.can(user, tree_root(tree.workspace_id), perms.RUNNERS_ROUTE))


def _keys_ever_used(fleet: RunnerFleet, *, besides: RunnerFleetTree | None) -> set[str]:
    """Every ECDH key this fleet has ever used for a tree other than `besides`: its
    own, every other tree row's (retired ones too), and every key a runner of another
    tree registered. A key once a tree's is never another tree's: a freed KMS slot
    reassigned in place is the SAME key, and the old tree's copies would open."""
    keys = {_key_jkt(fleet.ecdh_public_jwk)}
    trees = fleet.trees.all() if besides is None else fleet.trees.exclude(pk=besides.pk)
    keys |= {_key_jkt(t.ecdh_public_jwk) for t in trees}
    runners = Runner.objects.filter(fleet=fleet)
    if besides is not None:
        runners = runners.exclude(fleet_tree=besides)
    keys |= set(RunnerDeviceKey.objects.filter(runner__in=runners).exclude(ecdh_jkt="")
                .values_list("ecdh_jkt", flat=True))
    return keys - {""}


def _rsa_keys_ever_used(fleet: RunnerFleet, *, besides: RunnerFleetTree | None) -> set[str]:
    """As `_keys_ever_used`, for RSA keys: the fleet's own and every other tree's (retired
    ones too). A tree's RSA key is never another tree's, or its copies would open there."""
    holders = [fleet, *(fleet.trees.all() if besides is None else fleet.trees.exclude(pk=besides.pk))]
    return {fleet_rsa.kid_of(h) for h in holders} - {""}


def request_tree(fleet: RunnerFleet, *, user, workspace: str, ecdh_public_jwk: dict | None,
                 rsa_public_jwk: dict | None = None) -> RunnerFleetTree:
    """The fleet's owner offers its machines to one more workspace tree: a PENDING
    `RunnerFleetTree`, which an admin of that tree's root approves (`approve_tree`).
    The caller must have `agent.work` at the tree's ROOT (`operator_may_serve`): its
    runners serve the whole tree, and the caller holds root on every member. Asking
    again for a pending tree replaces its key; an approved tree keeps the key it was
    approved with.

    `ecdh_public_jwk` is the tree's OWN KMS key (a slot of the fleet's `-ecdh` stack),
    required, and never a key this fleet ever used for another tree or itself
    (`_keys_ever_used`): a member's broker derives with it for this tree's runner only,
    so the copies of this tree's vault keys open for no other runner on the machine.
    `rsa_public_jwk`: the tree's KMS RSA-4096 key beside it, approved with the tree; one
    sent for an approved tree that has none (or another) waits for its owner (`fleet_rsa`)."""
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — as `join`

    if fleet.owner_id != user.pk:
        raise FleetRefused("only a fleet's owner offers its machines to another tree")
    if fleet.status == RunnerFleet.RETIRED:
        raise FleetRefused(f"fleet {fleet.name} is retired")
    if not TREE_ID.fullmatch(workspace):
        raise FleetRefused(f"'{workspace}' cannot be a runner id on a member (lowercase, digits, '-', "
                           "at most 28 characters)")
    if len(fleet.name) + 1 + _INSTANCE_HEX + 1 + len(workspace) > _RUNNER_NAME_MAX:
        raise FleetRefused(f"a runner named {fleet.name}-<instance>-{workspace} would be longer than "
                           f"{_RUNNER_NAME_MAX} characters: use a shorter fleet name")
    if not ecdh_public_jwk:
        raise FleetRefused("another tree needs its own ECDH key (its slot in the fleet's -ecdh stack)")
    ecdh = device_keys.normalize_public_jwk(ecdh_public_jwk)
    jkt = device_keys.thumbprint(ecdh)
    rsa_jwk = fleet_rsa.checked(rsa_public_jwk) if rsa_public_jwk else None
    with transaction.atomic():
        RunnerFleet.objects.select_for_update().filter(pk=fleet.pk).first()
        others = list(fleet.trees.exclude(workspace_id=workspace).exclude(status=RunnerFleetTree.RETIRED))
        roots = wsvc.tree_roots({fleet.workspace_id, workspace, *(t.workspace_id for t in others)})
        root = roots.get(workspace, workspace)
        if not operator_may_serve(fleet, root):
            raise FleetRefused(f"offering the fleet to the tree of '{workspace}' needs permission to run work "
                               f"at its root, '{root}': its runners serve the whole tree")
        if root == roots.get(fleet.workspace_id, fleet.workspace_id):
            raise FleetRefused(f"'{workspace}' is in the fleet's own tree, which its members already serve")
        if any(roots.get(t.workspace_id, t.workspace_id) == root for t in others):
            raise FleetRefused(f"the fleet already serves the tree '{workspace}' is in")
        if len(others) >= MAX_TREES:
            raise FleetRefused(f"a fleet serves at most {MAX_TREES} trees besides its own")
        tree = RunnerFleetTree.objects.select_for_update().filter(fleet=fleet, workspace_id=workspace).first()
        # One key per tree, ever, or a tree's copies would open on another tree's runner.
        if jkt in _keys_ever_used(fleet, besides=tree):
            raise FleetRefused("that ECDH key is, or was, the fleet's or another tree's; each tree needs its own")
        rsa_others = _rsa_keys_ever_used(fleet, besides=tree)
        if rsa_jwk is not None and crypto_registry.kid(rsa_jwk) in rsa_others:
            raise FleetRefused("that RSA key is, or was, the fleet's or another tree's; each tree needs its own")
        if tree is None:
            tree = RunnerFleetTree(fleet=fleet, workspace_id=workspace, requested_by=user, ecdh_public_jwk=ecdh,
                                   display_name=default_tree_name(workspace))
            fleet_rsa.offered(tree, rsa_jwk)
            tree.save()
            return tree
        if tree.status == RunnerFleetTree.ACTIVE:
            if jkt != _key_jkt(tree.ecdh_public_jwk):
                raise FleetRefused(f"tree {workspace} was approved with another ECDH key; retire it and ask again")
            if rsa_jwk is not None:
                # An approved tree's stack made its RSA key since: it waits for the tree's owner.
                _add_rsa(tree, rsa_jwk, others=rsa_others, user=user)
            return tree
        if tree.status == RunnerFleetTree.RETIRED and tree.members.exclude(status=Runner.RETIRED).exists():
            raise FleetRefused(f"tree {workspace} is still retiring its runners; ask again in a minute")
        # Pending, or retired: asked again from the start. Nothing of an earlier
        # approval carries over — a new one may be another person's.
        tree.status, tree.requested_by, tree.ecdh_public_jwk = RunnerFleetTree.PENDING, user, ecdh
        fleet_rsa.offered(tree, rsa_jwk)
        tree.owner, tree.approved_at, tree.account_list = None, None, None
        tree.vault_wraps, tree.routing = {}, {}
        tree.save()
        return tree


def may_approve_tree(tree: RunnerFleetTree, user) -> bool:
    """Who may approve a tree: a PERSON who is an admin of the tree's root workspace
    (`is_tree_admin`), never an agent's login. The fleet's owner may approve their own
    offer only when they are such an admin: one person may run a fleet for trees they
    administer; an editor who could only offer it cannot also consent for the tree."""
    return is_tree_admin(user, tree)


def approve_tree(tree: RunnerFleetTree, user, *, account_list: RunnerAccountList | None = None) -> None:
    """An admin of the tree's root approved it (behind the passkey the route asked for): its
    runners join every member from now on, owned by them. `account_list`: one of
    theirs for its runners to read; else the fleet's when they own the fleet (the
    list is shared, each tree keeps its own vault), else a new one of theirs."""
    if not may_approve_tree(tree, user):
        raise FleetRefused("approving a tree needs to be an admin of its root workspace")
    if account_list is not None and account_list.owner_id != user.pk:
        raise FleetRefused("a tree's runners read only an account list their owner owns")
    with transaction.atomic():
        # The fleet first (as request_tree does): it must not be retired under the approval.
        RunnerFleet.objects.select_for_update().filter(pk=tree.fleet_id).first()
        locked = RunnerFleetTree.objects.select_for_update(of=("self",)).select_related("fleet").get(pk=tree.pk)
        if locked.status == RunnerFleetTree.ACTIVE:
            return
        if locked.status != RunnerFleetTree.PENDING or locked.fleet.status == RunnerFleet.RETIRED:
            raise FleetRefused("this tree is not waiting for approval")
        fleet = locked.fleet
        alist = account_list or (fleet.account_list if fleet.owner_id == user.pk else None) or \
            RunnerAccountList.objects.create(name=f"{fleet.name} {locked.workspace_id} credentials"[:100],
                                               workspace_id=locked.workspace_id, owner=user)
        locked.status, locked.owner, locked.approved_at = RunnerFleetTree.ACTIVE, user, timezone.now()
        locked.account_list = alist
        more = fleet_rsa.approve_with(locked, user, locked.approved_at)
        locked.save(update_fields=["status", "owner", "approved_at", "account_list", "updated_at", *more])
    tree.refresh_from_db()


def retire_tree(tree: RunnerFleetTree, now: dt.datetime | None = None, *, by=None, why: str = "") -> int:
    """The tree leaves the fleet: no runner of it joins any more, and every runner it
    has is retired now (what they were running is queued again), so withdrawing a
    tree takes effect at once, not when the members next go. Its copies of vault keys
    and its routing go with it: a later approval of the tree, maybe another person's,
    starts from nothing. Returns how many runners it retired."""
    now = now or timezone.now()
    RunnerFleetTree.objects.filter(pk=tree.pk).update(status=RunnerFleetTree.RETIRED, vault_wraps={},
                                                      routing={}, updated_at=now)
    tree.status, tree.vault_wraps, tree.routing = RunnerFleetTree.RETIRED, {}, {}
    fleet_charters.withdraw_all(tree=tree, by=by, why="the fleet stopped serving the tree")
    gone = list(tree.members.exclude(status=Runner.RETIRED))
    for m in gone:
        _retire_gone(m, now, note="retired: its workspace tree left the fleet", said=by is not None)
    activity.emit(activity.RUNNER_FLEET_TREE_RETIRED, workspace=tree.workspace_id, actor=by, surface="runner",
                  ref=str(tree.pk), meta={"fleet": tree.fleet.name, "tree": tree.workspace_id,
                                          "retired": len(gone), **({"why": why} if why else {})})
    return len(gone)


# ── an instance joins: `POST /api/harness/runners/pair-by-role` ──────────────

#: The lifecycle states that mean "in the warm pool" (stopped, or getting there).
_WARM = "Warmed:"


def power_of(lifecycle: str) -> str:
    """A member's `power` from its instance's state in the group."""
    if lifecycle == "InService":
        return Runner.POWER_ON
    if lifecycle.startswith(_WARM) or lifecycle.startswith("Terminat") or lifecycle in ("Standby", "Detached"):
        return Runner.POWER_STOPPED
    return Runner.POWER_WAKING


@dataclass(frozen=True)
class Joined:
    status: str            # "joined" | "reattached" | "waiting"
    runner: Runner | None = None
    #: A member whose runner has its own Unix user: that runner's own signing key, which it signs in with.
    runner_key: RunnerDeviceKey | None = None


def _vouch(fleet: RunnerFleet, caller_arn: str, refuse) -> tuple[str, str, str]:
    """AWS's word that the caller is an instance of `fleet`'s group: (instance id,
    canonical role, the member's power). Every refusal is `refuse(why)`."""
    instance = aws_iam_proof.session_name(caller_arn)
    if not aws_iam_proof.INSTANCE_ID.fullmatch(instance):
        raise refuse(f"{caller_arn} is not an EC2 instance's session")
    try:
        seen = get(fleet.region).instance(instance)
    except AwsError as exc:
        raise refuse(f"fleet {fleet.name}: could not ask EC2 about {instance}: {exc}") from exc
    if seen is None or seen["state"] not in ("pending", "running"):
        raise refuse(f"{instance} is not a pending or running instance in {fleet.region}")
    if seen["group"] != fleet.group_name:
        raise refuse(f"{instance} is not in group {fleet.group_name} (its group: {seen['group'] or 'none'})")
    return instance, aws_iam_proof.canonical_role_arn(caller_arn), power_of(seen.get("lifecycle", ""))


def join(*, fleet: RunnerFleet, caller_arn: str, name: str, host: str, capabilities: dict,
         ecdh_public_jwk: dict | None, ecdh_store: str, refuse, runner_jwk: dict | None = None,
         vouched: tuple[str, str, str] | None = None) -> Joined:
    """An instance of `fleet`'s group joins as its own runner of the fleet's own tree.
    `caller_arn` is the verified STS ARN (`aws_iam_proof.verify_caller`). `refuse(why)`
    builds the uniform 401 every refusal is; the reason goes to the log only.

    A member built like a machine of several runners (`runner.cfn.yaml`'s cloud-init)
    sends `runner_jwk`: the signing key of its runner for the fleet's own tree. The
    instance role belongs to root, so the runner signs in with that key instead; it is
    made active under the fleet's approval, and it carries the fleet's ECDH key, so it
    is the key the fleet's vault copies are given to. The role + instance key is still
    the member's identity, for a rejoin. Its runners for the fleet's other trees join
    beside it (`join_runners`)."""
    from .api import declared_capabilities  # noqa: PLC0415 — the api module imports this one
    from .api_device_keys import ECDH_STORES  # noqa: PLC0415 — as above

    if not aws_iam_proof.INSTANCE_ID.fullmatch(aws_iam_proof.session_name(caller_arn)):
        raise refuse(f"{caller_arn} is not an EC2 instance's session")
    if fleet.status == RunnerFleet.PENDING:
        return Joined("waiting")
    if fleet.status != RunnerFleet.ACTIVE:
        raise refuse(f"fleet {fleet.name} is {fleet.status}")
    instance = aws_iam_proof.session_name(caller_arn)
    if name != member_name(fleet, instance):
        raise refuse(f"{instance} joins {fleet.name} as {member_name(fleet, instance)}, not {name}")
    owner = fleet.owner
    # As for an invitation: approving a fleet is not a standing grant that
    # outlives its owner's access.
    if not owner.is_active or not perms.can(owner, fleet.workspace_id, perms.AGENT_WORK):
        raise refuse(f"fleet {fleet.name}: its owner may no longer run work in {fleet.workspace_id}")
    instance, role, power = vouched or _vouch(fleet, caller_arn, refuse)
    ecdh = dict(fleet.ecdh_public_jwk or {})
    if ecdh_public_jwk:
        try:
            sent = device_keys.normalize_public_jwk(ecdh_public_jwk)
        except device_keys.KeyError_ as exc:
            raise refuse(f"ecdh_public_jwk: {exc}") from exc
        if ecdh and device_keys.thumbprint(sent) != device_keys.thumbprint(ecdh):
            raise refuse(f"{instance}: its ECDH key is not fleet {fleet.name}'s")
        ecdh = ecdh or sent
    jkt = aws_iam_proof.member_jkt(role, instance)
    own_jwk = None
    if runner_jwk is not None:
        try:
            own_jwk = device_keys.normalize_public_jwk(runner_jwk)
        except device_keys.KeyError_ as exc:
            raise refuse(f"runner key: {exc}") from exc

    existing = RunnerDeviceKey.objects.select_related("runner").filter(jkt=jkt).first()
    if existing is not None:
        if existing.status != RunnerDeviceKey.ACTIVE or existing.runner.status == Runner.RETIRED:
            raise refuse(f"{instance} was {existing.runner.name}, which is retired")
        _reattach_power(existing.runner, power)
        if existing.ecdh_jkt and existing.ecdh_jkt == _key_jkt(fleet.ecdh_public_jwk):
            fleet_rsa.apply(fleet, existing, fleet_rsa.STORE_KMS)
        runner_key = _runner_key(fleet, existing.runner, own_jwk, name, ecdh_public_jwk) if own_jwk else None
        return Joined("reattached", existing.runner, runner_key)

    ecdh_jkt = device_keys.thumbprint(ecdh) if ecdh else ""
    store = ecdh_store if ecdh_store in ECDH_STORES else ("aws-kms" if fleet.ecdh_public_jwk else "")
    caps = declared_capabilities(capabilities)
    if own_jwk is not None:
        # canopy-web says what it serves, as for any such runner: the fleet's tree.
        caps[SERVES] = _serves_tree(fleet.workspace_id)
        # The runner's key carries the ECDH key; the role + instance key is identity only.
        ecdh, ecdh_jkt, store = {}, "", ""
    runner_key = None
    try:
        with transaction.atomic():
            runner = Runner.objects.create(
                name=name, kind=Runner.CLOUD, host=host, capabilities=caps,
                owner=owner, workspace_id=fleet.workspace_id, machine_id=f"{role}/{instance}",
                fleet=fleet, instance_id=instance, account_list=fleet.account_list,
                power=power, power_changed_at=timezone.now())
            key = RunnerDeviceKey.objects.create(
                runner=runner, kind=RunnerDeviceKey.AWS_IAM, role_arn=role, jkt=jkt,
                label=f"{name} (fleet {fleet.name} instance)", status=RunnerDeviceKey.ACTIVE,
                created_by=owner, approved_by=fleet.approved_by, approved_at=fleet.approved_at,
                ecdh_public_jwk=ecdh, ecdh_jkt=ecdh_jkt, ecdh_store=store,
                # The fleet's own key, approved with the fleet; a key it did not
                # name waits for a person, as a new ECDH key always does.
                ecdh_approved_at=fleet.approved_at if fleet.ecdh_public_jwk else None,
                ecdh_approved_by=fleet.approved_by if fleet.ecdh_public_jwk else None,
                # Its RSA key beside it: the fleet's, approved when the fleet's is.
                **(fleet_rsa.key_fields(fleet, fleet_rsa.STORE_KMS)
                   if ecdh and ecdh_jkt == _key_jkt(fleet.ecdh_public_jwk) else {}),
            )
            if own_jwk is not None:
                runner_key = _runner_key(fleet, runner, own_jwk, name, ecdh_public_jwk)
    except IntegrityError:
        raise refuse(f"{instance}: a concurrent join won, or its runner key is another runner's") from None
    _attach_vault(fleet, runner)
    # Routed first: an agent's copy goes only to a key that serves the agent.
    _put_routes(runner, _current_routing(fleet, exclude=runner))
    _give_wraps(fleet, runner_key or key)
    activity.emit(activity.RUNNER_PAIRED, workspace=fleet.workspace_id, actor=owner, surface="runner",
                  ref=str(runner.pk), meta={"name": runner.name, "fleet": fleet.name})
    return Joined("joined", runner, runner_key)


def _reattach_power(r: Runner, power: str) -> None:
    """A re-attach reports what AWS says, but never puts back a machine that was emptied
    and is being deleted, however often its box pairs again."""
    if power == Runner.POWER_ON and r.instance_id in fleet_replacements.going(r.fleet):
        return
    _set_power(r, power)


def _serves_tree(workspace_id: str) -> dict:
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — workspaces imports harness

    return {"kind": "tree", "root": wsvc.tree_roots({workspace_id}).get(workspace_id, workspace_id)}


@dataclass(frozen=True)
class JoinedMachine:
    """A member's runners, after one `pair-by-role` call (`join_runners`)."""

    status: str                      # "joined" (any runner made) | "reattached" | "waiting"
    runners: dict[str, Runner]       # by runner name: the ones that joined or re-attached
    keys: dict[str, RunnerDeviceKey]
    #: Runners the machine brought that do not join yet: their tree is not approved,
    #: or its owner may no longer run work there. The box asks again.
    waiting: tuple[str, ...] = ()


def join_runners(*, fleet: RunnerFleet, caller_arn: str, entries: list, refuse) -> JoinedMachine:
    """A member built as a machine of several runners joins every runner in ONE call:
    the one for the fleet's own tree (`join`, named `<fleet>-<instance>`, which must be
    there) and one per other tree it brings (`<fleet>-<instance>-<tree>`). `entries` are
    the pair-by-role call's runners (name, public_jwk, ecdh_public_jwk, host,
    capabilities).

    Which runner is which tree's is the NAME, checked against this instance, and each
    runner proves nothing more: the machine's root (the only user that can reach the
    instance role) sends every key, as on a single box of several runners. What keeps
    the trees apart on the machine is the machine (a Unix user and a KMS key per
    runner, the broker deriving for that uid only); what keeps them apart here is
    that each runner gets ONLY its own tree's approval, owner, ECDH key, vault copies,
    account list and routing. So the call is refused whole when a runner brings
    another tree's ECDH key (its broker would serve one tree's key to another's
    runner), two runners bring one key, or a name is no tree's of this fleet."""
    instance = aws_iam_proof.session_name(caller_arn)
    if not aws_iam_proof.INSTANCE_ID.fullmatch(instance):
        raise refuse(f"{caller_arn} is not an EC2 instance's session")
    home_name = member_name(fleet, instance)
    by_name = {e.name: e for e in entries}
    if len(by_name) != len(entries):
        raise refuse("runners: a name twice")
    if home_name not in by_name:
        raise refuse(f"{instance} brings no runner for fleet {fleet.name}'s own tree ({home_name})")
    trees = {tree_member_name(fleet, instance, t): t for t in fleet.trees.all()}
    unknown = sorted(set(by_name) - set(trees) - {home_name})
    if unknown:
        raise refuse(f"{instance}: runners {unknown} are no tree's of fleet {fleet.name}")
    signing = []
    keys_by_slot: dict[str, str] = {home_name: _key_jkt(fleet.ecdh_public_jwk)}
    keys_by_slot.update({n: _key_jkt(t.ecdh_public_jwk) for n, t in trees.items()})
    sent_ecdh: dict[str, str] = {}
    for name, e in by_name.items():
        try:
            signing.append(device_keys.thumbprint(device_keys.normalize_public_jwk(e.public_jwk)))
            sent_ecdh[name] = (device_keys.thumbprint(device_keys.normalize_public_jwk(e.ecdh_public_jwk))
                               if e.ecdh_public_jwk else "")
        except device_keys.KeyError_ as exc:
            raise refuse(f"runner {name}: {exc}") from exc
    if len(set(signing)) != len(signing):
        raise refuse("two runners sent the same signing key")
    sent = [j for j in sent_ecdh.values() if j]
    if len(set(sent)) != len(sent):
        raise refuse(f"{instance}: two runners brought one ECDH key; each tree's runner has its own")
    for name, j in sent_ecdh.items():
        if j and any(j == k for other, k in keys_by_slot.items() if other != name and k):
            raise refuse(f"{instance}: runner {name} brought another tree's ECDH key")

    if fleet.status == RunnerFleet.PENDING:
        return JoinedMachine("waiting", {}, {}, tuple(by_name))
    if fleet.status != RunnerFleet.ACTIVE:
        raise refuse(f"fleet {fleet.name} is {fleet.status}")
    vouched = _vouch(fleet, caller_arn, refuse)
    home = by_name[home_name]
    joined = join(fleet=fleet, caller_arn=caller_arn, name=home_name, host=home.host,
                  capabilities=home.capabilities, ecdh_public_jwk=home.ecdh_public_jwk,
                  ecdh_store=home.ecdh_store, refuse=refuse, runner_jwk=home.public_jwk, vouched=vouched)
    runners, keys = {home_name: joined.runner}, {home_name: joined.runner_key}
    made = joined.status == "joined"
    waiting = []
    for name, tree in trees.items():
        if name not in by_name:
            continue
        out = _join_tree(tree, name=name, entry=by_name[name], vouched=vouched, refuse=refuse)
        if out is None:
            waiting.append(name)
            continue
        runners[name], keys[name], new = out
        made = made or new
    return JoinedMachine("joined" if made else "reattached", runners, keys, tuple(waiting))


def tree_lost(tree: RunnerFleetTree) -> str:
    """Why an approved tree may no longer run on the fleet, or "": its owner (who owns
    its runners) is no longer an admin of its root, the fleet's owner (root on every
    member) may no longer run work there, or its workspace moved so that its root is
    now the fleet's own or an older tree's (two runners on one machine would serve one
    root). Asked at every join and on every tick."""
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — workspaces imports harness

    fleet = tree.fleet
    older = list(fleet.trees.filter(status=RunnerFleetTree.ACTIVE, created_at__lt=tree.created_at)
                 .exclude(pk=tree.pk))
    roots = wsvc.tree_roots({fleet.workspace_id, tree.workspace_id, *(t.workspace_id for t in older)})
    root = roots.get(tree.workspace_id, tree.workspace_id)
    if root == roots.get(fleet.workspace_id, fleet.workspace_id):
        return f"its workspace is now in the fleet's own tree, {root}"
    if any(roots.get(t.workspace_id, t.workspace_id) == root for t in older):
        return f"its workspace is now in the tree of another of the fleet's trees, {root}"
    if tree.owner is None or not is_tree_admin(tree.owner, tree):
        return f"its owner is no longer an admin of {root}"
    if not operator_may_serve(fleet, root):
        return f"the fleet's owner may no longer run work in {root}"
    return ""


def check_trees(fleet: RunnerFleet, now: dt.datetime) -> tuple[set, list[str]]:
    """Each approved tree's rights, on every tick. A tree that lost one is HELD at
    once: its runners claim nothing (`POWER_HELD`) and are given no vault copy, but
    keep their copies and routing, so a momentary demotion costs nothing once the
    right returns (then it is restored). Still missing after `tree_grace`, the tree is
    retired. Returns (the held trees' ids, what it did)."""
    held, did = set(), []
    for tree in fleet.trees.filter(status=RunnerFleetTree.ACTIVE).select_related("owner", "fleet__owner"):
        why = tree_lost(tree)
        if not why:
            if tree.lost_since is not None:
                RunnerFleetTree.objects.filter(pk=tree.pk).update(lost_since=None, lost_reason="")
                did.append(f"restored tree {tree.workspace_id}: its rights are back")
            continue
        if tree.lost_since is None:
            RunnerFleetTree.objects.filter(pk=tree.pk).update(lost_since=now, lost_reason=why[:255])
            did.append(f"holding tree {tree.workspace_id}: {why}")
        elif now - tree.lost_since >= tree_grace():
            n = retire_tree(tree, now, why=why)
            did.append(f"retired tree {tree.workspace_id} and its {n} runner(s): {why}")
            continue
        held.add(tree.pk)
    return held, did


def _join_tree(tree: RunnerFleetTree, *, name: str, entry, vouched: tuple[str, str, str],
               refuse) -> tuple[Runner, RunnerDeviceKey, bool] | None:
    """One member's runner for `tree`: made (owned by the tree's owner, in its
    workspace, reading its account list, routed as its other runners) or re-attached.
    None — it waits — while the tree is not approved, or its owner or the fleet's may
    no longer run work in it (the fleet's owner holds root on every member)."""
    from .api import declared_capabilities  # noqa: PLC0415 — the api module imports this one

    fleet = tree.fleet
    instance, role, power = vouched
    if tree.status != RunnerFleetTree.ACTIVE or tree.owner is None:
        logger.info("fleet %s: %s waits: tree %s is %s", fleet.name, name, tree.workspace_id, tree.status)
        return None
    if why := tree_lost(tree):
        logger.info("fleet %s: %s waits: %s", fleet.name, name, why)
        return None
    try:
        jwk = device_keys.normalize_public_jwk(entry.public_jwk)
    except device_keys.KeyError_ as exc:
        raise refuse(f"runner {name}: {exc}") from exc
    mine = Runner.objects.filter(fleet=fleet, fleet_tree=tree, instance_id=instance)
    existing = mine.exclude(status=Runner.RETIRED).first()
    if existing is not None:
        if existing.name != name or existing.owner_id != tree.owner_id:
            raise refuse(f"{instance}: tree {tree.workspace_id}'s runner is {existing.name}, not {name}")
        _reattach_power(existing, power)
        return existing, _runner_key(tree, existing, jwk, name, entry.ecdh_public_jwk), False
    if mine.filter(paired_at__gte=tree.approved_at).exists():
        # Retired under THIS approval (its owner retired it): it does not come back on
        # its own, as a retired member of the fleet's own tree does not. One retired
        # under an earlier approval of the tree does not count against this one.
        logger.info("fleet %s: %s waits: this instance's runner for %s was retired", fleet.name, name,
                    tree.workspace_id)
        return None
    caps = declared_capabilities(entry.capabilities)
    caps[SERVES] = _serves_tree(tree.workspace_id)  # canopy-web's word, from the approval
    try:
        with transaction.atomic():
            runner = Runner.objects.create(
                name=name, kind=Runner.CLOUD, host=entry.host or name, capabilities=caps,
                owner=tree.owner, workspace_id=tree.workspace_id, machine_id=f"{role}/{instance}",
                fleet=fleet, fleet_tree=tree, instance_id=instance, account_list=tree.account_list,
                power=power, power_changed_at=timezone.now())
            key = _runner_key(tree, runner, jwk, name, entry.ecdh_public_jwk)
    except IntegrityError:
        raise refuse(f"{instance}: a concurrent join won, or {name}'s key is another runner's") from None
    _attach_vault(tree, runner)
    _put_routes(runner, _current_routing(tree, exclude=runner))
    _give_wraps(tree, key)
    activity.emit(activity.RUNNER_PAIRED, workspace=tree.workspace_id, actor=tree.owner, surface="runner",
                  ref=str(runner.pk), meta={"name": runner.name, "fleet": fleet.name, "tree": tree.workspace_id})
    return runner, key, True


def _runner_key(holder, runner: Runner, jwk: dict, name: str, ecdh_public_jwk: dict | None) -> RunnerDeviceKey:
    """A member runner's own signing key: active under its tree's approval (the fleet's,
    or a `RunnerFleetTree`'s), with that tree's ECDH key (its broker serves the tree's
    KMS key to this runner only). A rejoin with a new runner key (the instance's disk
    was replaced) replaces the old one in place, so the vault copies on it are kept;
    the same key again changes nothing."""
    jkt = device_keys.thumbprint(jwk)
    ecdh = dict(holder.ecdh_public_jwk or {})
    if ecdh_public_jwk and ecdh and device_keys.thumbprint(
            device_keys.normalize_public_jwk(ecdh_public_jwk)) != device_keys.thumbprint(ecdh):
        ecdh = {}  # not the tree's key: it gets no copy, and waits for a person like any new ECDH key
    owner = holder.owner
    fields = dict(kind=RunnerDeviceKey.SOFTWARE, public_jwk=jwk, jkt=jkt, label=f"{name} (fleet runner key)",
                  status=RunnerDeviceKey.ACTIVE, created_by=owner, approved_by=holder.approved_by,
                  approved_at=holder.approved_at, ecdh_public_jwk=ecdh,
                  ecdh_jkt=device_keys.thumbprint(ecdh) if ecdh else "", ecdh_store="kms-broker" if ecdh else "",
                  ecdh_approved_at=holder.approved_at if ecdh else None,
                  ecdh_approved_by=holder.approved_by if ecdh else None,
                  # The tree's RSA key beside its ECDH key, which this runner's broker decrypts with.
                  **(fleet_rsa.key_fields(holder, fleet_rsa.STORE_BROKER) if ecdh else {}))
    key = (RunnerDeviceKey.objects.filter(runner=runner, kind=RunnerDeviceKey.SOFTWARE,
                                          status=RunnerDeviceKey.ACTIVE).first())
    if key is None:
        return RunnerDeviceKey.objects.create(runner=runner, **fields)
    if key.jkt != jkt:
        for f, v in fields.items():
            setattr(key, f, v)
        key.save()
        RunnerAccessToken.objects.filter(device_key=key).delete()
    elif ecdh and key.ecdh_jkt == fields["ecdh_jkt"]:
        fleet_rsa.apply(holder, key, fleet_rsa.STORE_BROKER)
    return key


def _attach_vault(holder, runner: Runner) -> None:
    """Serve a new member runner from its tree's account list's vault for that tree —
    made with the tree's first runner there, since a vault for runners is made attached
    to one (`account_lists.attach_member`)."""
    from apps.agents.credentials.zk import ZkError  # noqa: PLC0415 — agents imports harness

    if holder.account_list is None:
        return
    try:
        account_lists.attach_member(holder.account_list, runner, by=holder.owner)
    except ZkError as exc:
        # The member still runs; it reads no credentials until this is fixed, and
        # its health says so (`claude.credentials`).
        logger.warning("fleet %s: could not attach %s to its credential vault: %s", _label(holder), runner.name, exc)


def _of_holder(runner: Runner, holder) -> bool:
    fleet = _fleet_of(holder)
    tree_id = None if holder is fleet else holder.pk
    return runner.fleet_id == fleet.pk and runner.fleet_tree_id == tree_id


def _opens(copy: dict, holder_rsa_kid: str) -> bool:
    """Can a member of the holder open this copy? An ECDH copy, always (it is wrapped to the
    holder's ECDH key, which every member key handed one carries); an RSA copy only when it
    names the holder's approved RSA key, which every member key carries once approved
    (`fleet_rsa.apply`) — never handed to a member that could not open it."""
    wrap = copy.get("wrap") or {}
    if wrap.get("alg") != crypto_registry.RSA_OAEP_4096:
        return True
    return bool(holder_rsa_kid) and wrap.get("kid") == holder_rsa_kid


def _add_rsa(holder, jwk, *, others: set[str], user) -> bool:
    """Record a new RSA key for `holder` (waiting for its one approval) and give it to every
    live member key, waiting too."""
    try:
        changed = fleet_rsa.add(holder, jwk, others=others, user=user)
    except fleet_rsa.RsaRefused as exc:
        raise FleetRefused(str(exc)) from exc
    if changed:
        fleet_rsa.propagate(holder, _members_of(holder))
    return changed


def add_rsa_key(holder, jwk, *, user) -> bool:
    """`fleet.sh up` on an approved fleet whose `-ecdh` stack has since made its RSA key (the
    fleet's own, or a tree's): it waits for one approval (`approve_rsa_key`)."""
    return _add_rsa(holder, jwk, others=_rsa_keys_ever_used(_fleet_of(holder), besides=_tree_or_none(holder))
                    - {fleet_rsa.kid_of(holder)}, user=user)


def _tree_or_none(holder) -> RunnerFleetTree | None:
    return None if isinstance(holder, RunnerFleet) else holder


def may_approve_rsa(holder, user) -> bool:
    """Who approves a holder's RSA key: whoever approves its machines — the fleet's owner for
    the fleet's own tree, an admin of the tree's root for another tree."""
    if isinstance(holder, RunnerFleet):
        return user.pk == holder.owner_id
    return may_approve_tree(holder, user)


def approve_rsa_key(holder, user) -> bool:
    """A person approved the holder's waiting RSA key: every live member key carries it,
    approved, and the holder's copies of vault keys wrapped to it are handed on."""
    if not may_approve_rsa(holder, user):
        raise FleetRefused("approving this RSA key needs whoever approves the machines it serves")
    if holder.status != "active":
        raise FleetRefused("only an approved, active fleet or tree has an RSA key to approve")
    try:
        changed = fleet_rsa.approve(holder, user)
    except fleet_rsa.RsaRefused as exc:
        raise FleetRefused(str(exc)) from exc
    fleet_rsa.propagate(holder, _members_of(holder))
    return changed


def _give_wraps(holder, key: RunnerDeviceKey) -> int:
    """Hand a new member runner its tree's copy of each vault key (`_give`)."""
    return _give(holder, [key])


def _give(holder, keys, only: set[str] | None = None) -> int:
    """Hand member runners their tree's copy of each vault key: a workspace vault's
    (the account list's) and an agent's. The copy is wrapped to the tree's ECDH key,
    which each runner's key IS (and only the fleet's role can use, and the member's
    broker serves to this tree's runner only), so it opens there: ciphertext copied from
    one row to another, never opened here. Only to runners of THAT tree. A copy for an
    older key version is skipped — the vault was rotated, and its next holder gives the
    live runners the new one. An agent's copy goes only to a key the agent's own rule
    lets hold one (`zk.eligible_device_keys`), as a person's grant would."""
    from apps.agents.models import Vault, VaultKeyWrap  # noqa: PLC0415 — agents imports harness

    holder_jkt = _key_jkt(holder.ecdh_public_jwk)
    if getattr(holder, "lost_since", None) is not None:
        return 0  # a held tree: its runners get nothing new until its rights are back
    keys = [k for k in keys
            if holder_jkt and k.ecdh_jkt == holder_jkt and _of_holder(k.runner, holder)
            and k.runner.owner_id == holder.owner_id and k.runner.status != Runner.RETIRED
            and k.status == RunnerDeviceKey.ACTIVE]
    copies = holder.vault_wraps or {}
    if only is not None:
        copies = {vid: c for vid, c in copies.items() if vid in only}
    if not keys or not copies:
        return 0
    given = 0
    agent_copies: dict = {}
    holder_rsa = fleet_rsa.kid_of(holder) if fleet_rsa.approved(holder) else ""
    for vault in Vault.objects.filter(pk__in=list(copies)).select_related("agent"):
        copy = copies[str(vault.pk)]
        if not _opens(copy, holder_rsa):
            continue
        if vault.kind == Vault.AGENT:
            agent = vault.agent
            if agent is not None and agent.zk_kv and agent.zk_kv == copy.get("kv"):
                agent_copies[agent] = copy
            continue
        if vault.kv != copy.get("kv"):
            continue
        for key in keys:
            _, made = VaultKeyWrap.objects.get_or_create(
                vault=vault, kv=vault.kv, kind=VaultKeyWrap.DEVICE, device_key=key,
                defaults={"wrap": copy["wrap"], "created_by": holder.owner})
            given += made
    if agent_copies:
        given += _give_agent_copies(holder, keys, agent_copies)
    return given


def _give_agent_copies(holder, keys: list, copies: dict) -> int:
    """`copies` ({agent: {"kv", "wrap"}}) to each of `keys` that lacks one at the
    agent's current version and that the agent's vault lets hold it. Every member of
    one tree is routed as the tree (`sync_routing`) and owned by its owner, so one
    approval of a member is an approval of every member; the eligibility check is the
    same one a person's grant passes, so a copy never reaches a key a grant could not."""
    from apps.agents.credentials import zk  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import AgentVaultWrap  # noqa: PLC0415 — as above

    have = set(AgentVaultWrap.objects.filter(kind=AgentVaultWrap.DEVICE, device_key__in=keys,
                                             agent__in=list(copies), kv=F("agent__zk_kv"))
               .values_list("agent_id", "device_key_id"))
    missing = {a: [k for k in keys if (a.pk, k.pk) not in have] for a in copies}
    missing = {a: ks for a, ks in missing.items() if ks}
    if not missing:
        return 0
    facts = ServingFacts(list({k.runner_id: k.runner for k in keys}.values()), list(missing))
    given = 0
    for agent, ks in missing.items():
        ok = set(zk.eligible_device_keys_qs(agent, facts).filter(pk__in=[k.pk for k in ks])
                 .values_list("pk", flat=True))
        for key in ks:
            if key.pk not in ok:
                continue
            _, made = AgentVaultWrap.objects.get_or_create(
                agent=agent, kv=agent.zk_kv, kind=AgentVaultWrap.DEVICE, device_key=key,
                defaults={"wrap": copies[agent]["wrap"], "created_by": holder.owner})
            given += made
    return given


def refresh_wraps(holder, only: tuple[str, object] | None = None) -> None:
    """Keep a tree's copy of each vault key at that vault's current version, from any
    of the tree's runners that holds it — so the tree keeps it when no member is left,
    and a runner that joins after a rotation gets the new key — and hand it to every
    live runner of the tree that lacks it. A tree's copies are read only from its own
    runners' keys holding its own ECDH key. Workspace vaults (`VaultKeyWrap`) and
    agents' vaults (`AgentVaultWrap`, keyed by the agent's `Vault`) alike.

    `only`: `("agent", agent id)` or `("vault", vault id)`, the one vault a grant just
    wrote to: only its copy is read and handed on (the scaler's tick does every vault)."""
    from apps.agents.credentials import vault_members  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import Agent, AgentVaultWrap, VaultKeyWrap  # noqa: PLC0415 — as above

    if not holder.ecdh_public_jwk or holder.owner is None:
        return
    jkt = device_keys.thumbprint(holder.ecdh_public_jwk)
    fleet = _fleet_of(holder)
    tree = None if holder is fleet else holder
    copies = dict(holder.vault_wraps or {})
    changed = False
    # Only from the tree's CURRENT owner's live runners: a retired runner's wraps, or
    # an earlier approver's, are never handed to whoever approves the tree next.
    mine = dict(device_key__runner__fleet=fleet, device_key__runner__fleet_tree=tree,
                device_key__runner__owner_id=holder.owner_id, device_key__status=RunnerDeviceKey.ACTIVE,
                device_key__ecdh_jkt=jkt)
    rows = (VaultKeyWrap.objects.filter(kind=VaultKeyWrap.DEVICE, kv=F("vault__kv"), **mine)
            .exclude(device_key__runner__status=Runner.RETIRED)
            .select_related("vault").order_by("vault_id", "-created_at"))
    agent_rows = (AgentVaultWrap.objects.filter(kind=AgentVaultWrap.DEVICE, kv=F("agent__zk_kv"),
                                                agent__zk_kv__gt=0, **mine)
                  .exclude(device_key__runner__status=Runner.RETIRED))
    if only is not None:
        kind, pk = only
        rows = rows.filter(vault_id=pk) if kind == "vault" else rows.none()
        agent_rows = agent_rows.filter(agent_id=pk) if kind == "agent" else agent_rows.none()
    for w in rows:
        have = copies.get(str(w.vault_id))
        if have is None or have.get("kv") != w.kv:
            copies[str(w.vault_id)] = {"kv": w.kv, "wrap": w.wrap}
            changed = True
    agent_rows = agent_rows.order_by("agent_id", "-created_at").values_list("agent_id", "kv", "wrap")
    newest: dict = {}
    for agent_id, kv, wrap in agent_rows:
        newest.setdefault(agent_id, (kv, wrap))
    scope: set[str] | None = None
    if only is not None:
        scope = {str(w.vault_id) for w in rows}
    if newest:
        vaults = dict(_agent_vaults(Agent.objects.filter(pk__in=list(newest)), vault_members))
        if scope is not None:
            scope |= set(vaults.values())
        for agent_id, (kv, wrap) in newest.items():
            vid = vaults.get(agent_id)
            have = copies.get(vid) if vid else None
            if vid and (have is None or have.get("kv") != kv):
                copies[vid] = {"kv": kv, "wrap": wrap}
                changed = True
    if changed:
        type(holder).objects.filter(pk=holder.pk).update(vault_wraps=copies)
        holder.vault_wraps = copies
    if scope is not None and not scope:
        return
    # Runners that joined before the tree had a copy get theirs now.
    _give(holder, list(RunnerDeviceKey.objects.select_related("runner")
                       .filter(runner__in=_members_of(holder), status=RunnerDeviceKey.ACTIVE, ecdh_jkt=jkt)
                       .exclude(runner__status=Runner.RETIRED)), only=scope)


def _agent_vaults(agents, vault_members):
    """(agent id, its `Vault` id as text) — the vault made the first time it is needed."""
    for agent in agents:
        vault = vault_members.vault_for_agent(agent)
        if vault is not None:
            yield agent.pk, str(vault.pk)


def share_device_wraps(device_key_ids, only: tuple[str, object] | None = None) -> int:
    """A person (or a keeper) just wrapped a vault key to these device keys. When one is
    a fleet member runner's key carrying its tree's ECDH key, the tree takes the copy NOW
    and every other live runner of the tree — the standby machines too — gets it at
    once (`refresh_wraps`), not on the scaler's next tick: one approval covers every
    machine of the fleet, now and after replacements. `only`: the vault the copy is of
    (`refresh_wraps`), so one grant hands on that vault alone. Returns how many trees it
    ran for."""
    keys = (RunnerDeviceKey.objects.filter(pk__in=list(device_key_ids), runner__fleet__isnull=False,
                                           status=RunnerDeviceKey.ACTIVE)
            .exclude(ecdh_jkt="").select_related("runner__fleet__owner", "runner__fleet_tree__owner",
                                                 "runner__fleet_tree__fleet"))
    holders = {}
    for key in keys:
        holder = holder_of(key.runner)
        if _key_jkt(holder.ecdh_public_jwk) == key.ecdh_jkt:
            holders[(type(holder).__name__, holder.pk)] = holder
    for holder in holders.values():
        refresh_wraps(holder, only=only)
    return len(holders)


def agents_page_path(runner) -> str:
    """The Agents section of the fleet page of a member runner (workspace-relative), or ""
    for a runner that is no fleet's: where a person lets the whole fleet open an agent's
    secrets with one approval."""
    if not getattr(runner, "fleet_id", None):
        return ""
    return f"/settings/topology/fleets/{runner.fleet_id}#agents"


def agents_page_url(runner) -> str:
    """`agents_page_path`, absolute, at the fleet's own workspace; "" when not a member."""
    from apps.workspaces import links as wslinks  # noqa: PLC0415 — workspaces imports harness

    path = agents_page_path(runner)
    return wslinks.scoped_url(runner.fleet.workspace_id, path) if path else ""


# ── routing: a member is routed as its fleet ────────────────────────────────
# A route is one routing row naming a member, keyed without the member:
# ["a", agent id, source, actor] for an agent's runner list (`RunnerAssignment`),
# ["w", workspace] for a workspace's runner order (`WorkspaceRunnerOrder`).

_A_FIELDS = ("rank", "enabled", "strict")


def _stored_routing(holder) -> dict:
    """A tree's copy (the fleet's, or a `RunnerFleetTree`'s), keeping only the fields a
    routing row still has. A copy saved while routing rows carried `turn_mode` (now
    `TurnModeRule`'s) would otherwise fail to write back and look changed on every tick."""
    out = {}
    for key, fields in (holder.routing or {}).items():
        if json.loads(key)[0] == "a":
            fields = {f: fields[f] for f in _A_FIELDS if f in fields}
        out[key] = fields
    return out


def _routes_of(runner: Runner) -> dict:
    out = {}
    for a in RunnerAssignment.objects.filter(runner=runner).values("agent_id", "source", "actor", *_A_FIELDS):
        out[json.dumps(["a", a["agent_id"], a["source"], a["actor"]])] = {f: a[f] for f in _A_FIELDS}
    for o in WorkspaceRunnerOrder.objects.filter(runner=runner).values("workspace_id", "rank", "enabled"):
        out[json.dumps(["w", o["workspace_id"]])] = {"rank": o["rank"], "enabled": o["enabled"]}
    return out


def _put_routes(runner: Runner, want: dict) -> int:
    """Make `runner`'s rows exactly `want`. Returns how many rows it wrote or removed."""
    have = _routes_of(runner)
    n = 0
    for key in set(have) - set(want):
        kind, *k = json.loads(key)
        if kind == "a":
            RunnerAssignment.objects.filter(runner=runner, agent_id=k[0], source=k[1], actor=k[2]).delete()
        else:
            WorkspaceRunnerOrder.objects.filter(runner=runner, workspace_id=k[0]).delete()
        n += 1
    for key, fields in want.items():
        if have.get(key) == fields:
            continue
        kind, *k = json.loads(key)
        if kind == "a":
            RunnerAssignment.objects.update_or_create(
                runner=runner, agent_id=k[0], source=k[1], actor=k[2], defaults=fields)
        else:
            WorkspaceRunnerOrder.objects.update_or_create(runner=runner, workspace_id=k[0], defaults=fields)
        n += 1
    return n


def _current_routing(holder, *, exclude: Runner | None = None) -> dict:
    """What a joining runner is given: a live runner's rows OF THE SAME TREE (they may
    hold a change the next tick has not carried yet), else that tree's own copy. Never
    another tree's: its agents and workspaces are another organisation's."""
    sibling = (_members_of(holder).exclude(status=Runner.RETIRED).exclude(pk=getattr(exclude, "pk", None))
               .order_by("-power_changed_at").first())
    return _routes_of(sibling) if sibling is not None else _stored_routing(holder)


def sync_routing(holder, members: list[Runner]) -> list[str]:
    """Carry each of one tree's runners' routing changes to every runner of that tree,
    against the tree's copy: a route a runner has that the copy lacks or holds
    differently is added or changed for all; a route the copy has that a runner lacks
    was taken off it, so it is taken off all (a change elsewhere to the same route
    loses to the removal). A runner that joined was given the copy, so it differs only
    where a person changed something. `members` are that tree's runners only."""
    members = [m for m in members if _of_holder(m, holder)]
    if not members:
        return []
    base = _stored_routing(holder)
    seen = {m.pk: _routes_of(m) for m in members}
    want = dict(base)
    removed = set()
    for rows in seen.values():
        for key, fields in rows.items():
            if base.get(key) != fields:
                want[key] = fields
        removed |= set(base) - set(rows)
    for key in removed:
        want.pop(key, None)
    did = []
    with transaction.atomic():
        for m in members:
            if seen[m.pk] != want and _put_routes(m, want):
                did.append(f"routed {m.name} as the fleet")
        if want != (holder.routing or {}):  # the raw copy, so a stale field is dropped too
            type(holder).objects.filter(pk=holder.pk).update(routing=want)
            holder.routing = want
    return did


# ── the scaler's view of the work ───────────────────────────────────────────

@dataclass(frozen=True)
class Facts:
    """What the tick knows about one member."""

    #: Queued turns it could take that have waited past `wake_after` and are not
    #: behind their agent's or session's current turn.
    starving: frozenset
    #: Queued turns of any age it could take.
    queued: int
    #: Turns it is executing (claimed, running, or blocked on a person).
    executing: int
    #: The last time it did anything: its last claim or finish, or its last power change.
    idle_since: dt.datetime | None


def _turn_workspace(t: Turn) -> str:
    if t.chat_session_id:
        return t.chat_session.workspace_id
    if t.agent_id:
        return t.agent.workspace_id
    return t.workspace_id


def _covered(runners: list[Runner], queued: list[Turn]) -> dict:
    """{runner pk: {turn pk}} — the queued turns each runner would claim, by the
    claim's coverage AND the tenant gate (`runner_tenant_slugs`), which the
    coverage alone does not apply."""
    if not runners or not queued:
        return {r.pk: set() for r in runners}
    by_pk = {t.pk: t for t in queued}
    prime_machine_runners(runners)
    defaults, priorities = _assignment_rows_for_turns(queued)
    tenants = runner_tenant_slugs_of(runners)
    cover = _coverage(set(by_pk), runners, defaults, priorities)
    return {r.pk: {pk for pk in pks if _turn_workspace(by_pk[pk]) in tenants[r.pk]}
            for r, pks in cover.items()}


def facts(runners: list[Runner], now: dt.datetime) -> dict:
    queued = list(Turn.objects.filter(status=Turn.QUEUED).select_related(
        "agent", "chat_session", "chat_session__runner_binding", "chat_session__agent", "enqueued_by"))
    covered = _covered(runners, queued)
    cutoff = now - wake_after()
    # While the fleet is held nothing is claimed, so nothing is worth growing for.
    starving = set() if FleetHold.is_held() else {
        t.pk for t in queued if t.created_at <= cutoff and blocking_turn(t) is None}
    out = {}
    for r in runners:
        mine = Turn.objects.filter(claimed_by=r)
        last = mine.aggregate(claimed=Max("claimed_at"), finished=Max("finished_at"))
        seen = [x for x in (last["claimed"], last["finished"], r.power_changed_at) if x is not None]
        out[r.pk] = Facts(
            starving=frozenset(covered[r.pk] & starving),
            queued=len(covered[r.pk]),
            executing=mine.filter(status__in=EXECUTING).count(),
            idle_since=max(seen) if seen else None,
        )
    return out


# ── the tick ────────────────────────────────────────────────────────────────

def _set_power(r: Runner, power: str, now: dt.datetime | None = None, *, note: str | None = None) -> None:
    if r.power == power and note is None:
        return
    was_counting = runner_checks.counts(r)
    r.power, r.power_changed_at = power, now or timezone.now()
    fields = ["power", "power_changed_at"]
    if runner_checks.counts(r) and not was_counting and r.checks_failing:
        r.checks_failing = {}                                   # what it held from before it was switched off
        fields.append("checks_failing")
    if note is not None:
        # The box's own heartbeat overwrites it, so it reads only while the box is down.
        r.status_note = note[:255]
        fields.append("status_note")
    r.save(update_fields=fields)


def tick(now: dt.datetime | None = None) -> dict[str, list[str]]:
    """One pass over every active fleet. Returns {fleet name: [what it did]}.
    One fleet's failure (an AWS error) never stops the rest."""
    now = now or timezone.now()
    done: dict[str, list[str]] = {}
    # A retired fleet is still read while it has members: they are retired, and
    # their chats move, as `fleet.sh down` takes its instances away.
    due = RunnerFleet.objects.filter(
        Q(status=RunnerFleet.ACTIVE)
        | Q(status=RunnerFleet.RETIRED, members__in=Runner.objects.exclude(status=Runner.RETIRED)))
    for fleet in due.distinct().select_related("owner"):
        try:
            did = tick_fleet(fleet, now)
        except Exception:  # noqa: BLE001 — one fleet's AWS error must not stop the rest
            logger.exception("fleet %s: tick failed", fleet.name)
            continue
        if did:
            logger.info("fleet %s: %s", fleet.name, "; ".join(did))
            done[fleet.name] = did
    return done


def _instances(runners: list[Runner]) -> dict[str, list[Runner]]:
    """Member runners by their instance: one machine, every tree's runner on it. The
    scaler counts, drains and stops MACHINES — never one runner of a machine whose
    other runner is busy."""
    out: dict[str, list[Runner]] = {}
    for r in runners:
        out.setdefault(r.instance_id, []).append(r)
    return out


def _holders(fleet: RunnerFleet) -> list:
    """The fleet's own tree and each other tree that is not retired."""
    return [fleet, *fleet.trees.exclude(status=RunnerFleetTree.RETIRED).select_related("owner", "fleet")]


def tick_fleet(fleet: RunnerFleet, now: dt.datetime) -> list[str]:
    from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — canopy_sessions imports harness

    did: list[str] = []
    aws = get(fleet.region)
    try:
        group = aws.group(fleet.group_name)
    except AwsError:
        if fleet.status != RunnerFleet.RETIRED:
            raise
        # Its stack carried canopy-web's permission to read the group, so once
        # `fleet.sh down` deletes it the read is refused rather than empty.
        logger.info("fleet %s: retired and its group is unreadable: treating it as gone", fleet.name)
        group = None
    if group is None and fleet.status != RunnerFleet.RETIRED:
        logger.warning("fleet %s: no group %s in %s", fleet.name, fleet.group_name, fleet.region)
        return did
    # A retired fleet's group is deleted by `fleet.sh down`: every member left with it.
    in_group = {i["id"]: i for i in group["instances"]} if group else {}
    # 0. each tree's copy of each vault key, from the runners still here: a member that
    # left since the last tick is retired below, and its copies with it, so a key
    # rotated onto it alone would otherwise be lost to every later member.
    for holder in _holders(fleet):
        refresh_wraps(holder)
    # A tree that lost a right is held now (its runners claim nothing), and retired
    # only once the grace has run out.
    held, checked = check_trees(fleet, now)
    did += checked
    members = list(fleet.members.exclude(status=Runner.RETIRED)
                   .select_related("owner", "fleet", "fleet_tree")
                   .prefetch_related("declared_flags", "enrollments"))

    if group is not None:
        fleet_replacements.track(fleet, group, members, now)
        for iid in fleet_replacements.note_unjoined(fleet, group, now):
            did.append(f"{iid} never finished starting")
            _keep_boot_log(fleet, aws, iid)
    going = fleet_replacements.going(fleet)
    # 1. what AWS says each member is — per MACHINE, the same for all its runners
    live: list[Runner] = []
    machine_power: dict[str, str] = {}
    for iid, runners in _instances(members).items():
        inst = in_group.get(iid)
        for m in runners:
            if inst is None:
                runner_leave.mark_lost(m)
                _retire_gone(m, now)
                did.append(f"retired {m.name} (its instance left the group)")
            elif m.fleet_tree_id and m.fleet_tree.status != RunnerFleetTree.ACTIVE:
                _retire_gone(m, now, note="retired: its workspace tree left the fleet")
                did.append(f"retired {m.name} (its tree left the fleet)")
        runners = [m for m in runners if inst is not None and m.status != Runner.RETIRED
                   and not (m.fleet_tree_id and m.fleet_tree.status != RunnerFleetTree.ACTIVE)]
        if not runners:
            continue
        power = power_of(inst["lifecycle"])
        if iid in going:
            power = Runner.POWER_STOPPED  # emptied, and AWS has not deleted it yet
        elif power == Runner.POWER_ON and not inst["protected"]:
            # In service and unprotected: one from the warm pool. Protected, so the only
            # member AWS can ever scale in is one canopy-web emptied.
            aws.protect(fleet.group_name, iid, True)
        for m in runners:
            # A held tree's runner is up but takes nothing; the machine's own power
            # (`machines` below) is read from its other runners and from AWS.
            mine = power
            if m.fleet_tree_id in held and power == Runner.POWER_ON:
                mine = Runner.POWER_HELD
            _set_power(m, mine, now)
        machine_power[iid] = power
        live += runners
    # Routing before demand: a runner is counted only for work routed to it. Each
    # tree's runners are routed as THAT tree, never another's.
    for holder in _holders(fleet):
        did += sync_routing(holder, live)
    # 2. fail over the chats of members that are gone FIRST: a moved turn is then
    # counted against the member it moved to, not as demand for one more.
    did += fail_over(fleet, now)
    if fleet.status != RunnerFleet.ACTIVE:
        return did  # retired: canopy-web no longer sizes its group
    did += relieve_full(live, now)
    f = facts(live, now)
    room = machine_rooms(live, now)

    # 3. grow — by machines: one more member is one more runner for every tree
    machines = _instances(live)
    in_service = {i: rs for i, rs in machines.items() if machine_power[i] == Runner.POWER_ON}
    coming = [i for i, rs in machines.items() if machine_power[i] == Runner.POWER_WAKING]
    # Members AWS has not joined yet (launching, still installing) count as coming too.
    # One that never will join (`never_joined`) is not coming, whatever AWS says of it.
    lost = fleet_replacements.never_joined(fleet, group)
    unjoined = sum(1 for i in in_group if i not in machines and i not in lost
                   and power_of(in_group[i]["lifecycle"]) == Runner.POWER_WAKING)
    # Work only a held tree's runners could take grows nothing: a new member's runner
    # for that tree would be held too.
    waiting = set().union(*(f[m.pk].starving for m in live if m.power != Runner.POWER_HELD)) if live else set()
    placed, stuck = _placed(live, now)
    starving = waiting - placed
    desired = group["desired"]
    # No machine could take a heavy turn: none is removed, and with none on its way one is
    # started now, before work waits. Not twice within SETTLE_FOR: a new machine is busy
    # setting itself up at first.
    # Memory measured short counts at once. Busy processors (work there is slow, not stuck), and
    # memory short only by what turns just claimed may use, count once they have lasted: the
    # next minute's numbers settle most of it, and a burst is over before a new machine is up.
    short = "" if FleetHold.is_held() else _no_room(fleet, in_service, room)
    no_room = short == capacity.MEMORY or (
        bool(short) and fleet_minutes.busy_throughout(fleet, now, BUSY_FOR))
    tight = (no_room and not coming and not unjoined
             and not fleet_minutes.grew_since(fleet, now - SETTLE_FOR))
    # 4. replace and remove used machines — first, so that work which wants a machine the
    # fleet was about to delete keeps that one rather than starting another.
    view = fleet_replacements.View(fleet=fleet, aws=aws, group=group, machines=machines, facts=f,
                                   starving=bool(starving) or no_room, now=now, rooms=room)
    moved, resized = fleet_replacements.step(view)
    did += moved
    want = desired
    if (starving or tight) and not resized:
        absorbs = (len(coming) + unjoined) * fleet.member_turns
        extra = max(math.ceil(max(0, len(starving) - absorbs) / fleet.member_turns), int(tight))
        want = min(fleet.max_members, max(desired, len(in_service) + len(coming) + unjoined
                                          + len(lost) + extra))
    want = max(want, fleet_replacements.floor(fleet, len(lost)))
    if want > desired and not resized:
        aws.set_desired(fleet.group_name, want)
        did.append(f"desired {desired} → {want} for {len(starving)} waiting turn(s)" if starving else
                   f"desired {desired} → {want}: no machine has room for a heavy turn")
        activity.emit(activity.RUNNER_FLEET_SCALED, workspace=fleet.workspace_id, surface="runner",
                      ref=str(fleet.pk), meta={"fleet": fleet.name, "from": desired, "to": want,
                                               "waiting": len(starving), "no_room": tight})
    try:
        with transaction.atomic():
            fleet_minutes.note(fleet, now, view=view, desired=desired, want=want, coming=len(coming) + unjoined,
                               starving=starving, stuck=stuck, short=short, no_room=no_room, did=did)
    except Exception:  # noqa: BLE001 — a record that cannot be written never stops the scaler
        logger.exception("fleet %s: could not record the minute", fleet.name)

    # 5. each tree's copy of each vault key
    for holder in _holders(fleet):
        refresh_wraps(holder)
    return did


def _keep_boot_log(fleet: RunnerFleet, aws, iid: str) -> None:
    """Put a failed machine's boot log in canopy-web's own log: the machine is about to be
    deleted, and its log is the only thing that says why it never joined."""
    try:
        said = aws.console(iid)[-60_000:] or "(it printed nothing)"
    except AwsError as exc:
        said = f"(its log could not be read: {exc})"
    logger.warning("fleet %s: %s never finished starting. Its boot log:\n%s", fleet.name, iid, said)


def machine_rooms(live: list[Runner], now: dt.datetime) -> dict:
    """{instance id: `capacity.Room`} of each machine. Full when any of its runners is."""
    found = capacity.rooms(live, now)
    out = {}
    for iid, rs in _instances(live).items():
        mine = [found[r.pk] for r in rs if r.power == Runner.POWER_ON] or [found[r.pk] for r in rs]
        best = max(mine, key=lambda x: (x.known, x.full))
        out[iid] = best
    return out


def _no_room(fleet: RunnerFleet, in_service_: dict, room: dict) -> str:
    """What the fleet is short of when every machine taking work has said how it is and none
    has room: MEMORY when none has any for a heavy turn (EXPECTED when only a guess at new turns
    says so), else PROCESSOR; "" when one has room. Busy processors where no machine runs two
    turns ask for nothing: another machine cannot share one turn's work, nor a machine's own upkeep.
    One that joined a moment ago has said nothing yet, and may well have room: wait for its
    first minute."""
    out_ = fleet_replacements.emptying(fleet)
    up = [i for i, rs in in_service_.items() if i not in out_
          and any(r.live_status == Runner.ONLINE and not r.paused for r in rs)]
    if not up or any(not room[i].known or room[i].has for i in up):
        return ""
    if any(room[i].has_memory for i in up):
        return capacity.PROCESSOR if any(room[i].turns > 1 for i in up) else ""
    return capacity.MEMORY if all(room[i].measured_short for i in up) else capacity.EXPECTED


def _placed(live: list[Runner], now: dt.datetime) -> tuple[set, set]:
    """The waiting messages one more machine is no use to, and those of them stuck on a full
    one. A chat runs where it is bound: one on a member in service waits for that member (or
    for its own move there), and one on a FULL member moves to a sibling that has room
    (`relieve_full`). Only with no such sibling does it want a machine more."""
    found = capacity.rooms(live, now)
    up = in_service(live)
    taking = {m.pk for m in up if not found[m.pk].full}
    full = {m.pk for m in live if found[m.pk].full and any(
        t.pk in taking and found[t.pk].known
        and (t.fleet_tree_id, t.owner_id) == (m.fleet_tree_id, m.owner_id) for t in up)}
    rows = Turn.objects.filter(status=Turn.QUEUED, chat_session__runner_binding__runner_id__in=taking | full)
    by = dict(rows.values_list("pk", "chat_session__runner_binding__runner_id"))
    return set(by), {pk for pk, runner in by.items() if runner in full}


def _retire_gone(m: Runner, now: dt.datetime, *, note: str = "retired: its instance left the fleet's group",
                 said: bool = False) -> None:
    """Its instance is no longer in the group (terminated, or detached by hand), or its
    tree left the fleet: the runner is retired through the one retirement
    (`retirement.retire`: its routing rows, vault copies and attachments, tokens), and what
    it was running is queued again (`requeue_lost`). The fleet keeps its routing (`routing`)
    and its tree its own copy of each vault key (`refresh_wraps`). The machine is gone, so
    what only it could open is recorded, never a reason to stop; `said`: a person already
    accepted that loss."""
    from . import retirement, sole_holdings  # noqa: PLC0415 — both import this module's stack

    if not said:
        sole_holdings.record_gone(m)
    retirement.retire(m, now=now, note=note, power=Runner.POWER_STOPPED, requeue_executing=True)


def requeue_lost(turn: Turn) -> bool:
    """Queue a turn a gone member was running again, as itself — no second message
    in the chat. As `services.finish_turn`'s sessionless requeue does; capped at
    MAX_REQUEUES so a turn that kills its box is not retried forever."""
    from .ledger import append_events  # noqa: PLC0415 — ledger imports the services stack
    from .requeue import back_in_queue  # noqa: PLC0415 — as the two beside it
    from .services import _finish_riders  # noqa: PLC0415 — services imports this stack

    if turn.attempts >= MAX_REQUEUES or turn.job:
        # A job is not run a second time on the word of a box that vanished: it may
        # already have done half of what it does. It ends lost, and the next slot runs.
        return False
    moved = Turn.objects.filter(pk=turn.pk, status__in=list(EXECUTING)).update(
        **back_in_queue(attempts=F("attempts") + 1))
    if not moved:
        return False
    turn.refresh_from_db()
    _finish_riders(turn, Turn.LOST)
    append_events(turn, [{"kind": "status", "payload": {
        "status": Turn.QUEUED, "requeued_after": "fleet_member_gone", "attempt": turn.attempts}}])
    return True


def _gone(r: Runner, now: dt.datetime) -> bool:
    """A member that will not answer its chats: retired, or no longer reachable
    and either out of service or silent for `failover_after`.

    Never one that still answers. Its chats would then be moved WITH a handoff
    still being packed, and their waiting turns could reach the new member before
    the work does. A member in service with work waiting is not drained (that
    work undrains it). A live member that is FULL is `relieve_full`'s, not this."""
    if r.status == Runner.RETIRED:
        return True
    if r.is_reachable:
        return False
    if r.power in (Runner.POWER_STOPPED, Runner.POWER_WAKING):
        return True
    return r.last_heartbeat_at is None or now - r.last_heartbeat_at >= failover_after()


def in_service(members: list[Runner]) -> list[Runner]:
    """The members that take a chat now: in service (`power` on), online, not paused,
    retired or leaving (`RunnerLeave`: being emptied for a replacement, which placement
    refuses anyway), and current while a current one of the same tree is there. What
    fail-over moves a chat to, and what a chat started "on the fleet" is placed on
    (`canopy_sessions.placement.fleet_member_for`): never a spare, a machine being
    deleted, or one on its way out."""
    leaving = set(RunnerLeave.objects.filter(runner__in=[m.pk for m in members])
                  .values_list("runner_id", flat=True))
    up = [m for m in members if m.power == Runner.POWER_ON and m.status != Runner.RETIRED
          and m.live_status == Runner.ONLINE and not m.paused and m.pk not in leaving]
    # Behind the deployed code (`fleet_replacements.behind`: a spare that woke on what it had
    # when stopped, or every box for a few minutes after a deploy) takes a chat only when no
    # current member of its tree and owner can.
    lag = {m.pk: bool(fleet_replacements.behind(m)) for m in up}
    if not any(lag.values()):
        return up
    # ... can: a full one, or one nearly out of disk, cannot, and canopy releases many times a day, so without this a
    # release sends every chat to whichever machine updated first.
    room = capacity.rooms(up)
    current = {(m.fleet_tree_id, m.owner_id) for m in up if not lag[m.pk]
               and not room[m.pk].full and not room[m.pk].low_disk}
    return [m for m in up if not lag[m.pk] or (m.fleet_tree_id, m.owner_id) not in current]


def yields_to_current(runner: Runner, mailbox: str = "") -> bool:
    """Should this fleet member leave a ROUTED turn (not pinned to it, not of a session it
    holds) to a sibling: it is behind the deployed code (`fleet_replacements.behind`) and a
    current member of its tree and owner is in service (`in_service`) to take it. The claim's
    counterpart of `in_service`'s rule for chats. Never strands a turn: with no current member
    of its tree (every box for a few minutes after a deploy) the behind one still claims.
    `mailbox`: for an email's turn, only a member that can read it counts.
    False for any runner that is no fleet's member (laptops, standalone boxes). Asked once per
    claim, only by a fleet member: one query, for its tree's other members in service."""
    if runner.fleet_id is None or not fleet_replacements.behind(runner):
        return False
    siblings = list(Runner.objects.filter(fleet_id=runner.fleet_id, fleet_tree_id=runner.fleet_tree_id,
                                          owner_id=runner.owner_id, power=Runner.POWER_ON)
                    .exclude(status=Runner.RETIRED).exclude(pk=runner.pk))
    siblings = [m for m in siblings if not mail_reading.cannot_read(m, mailbox)]
    room = capacity.rooms(siblings)
    return any(not fleet_replacements.behind(m) and not room[m.pk].full and not room[m.pk].low_disk
               for m in in_service(siblings))


def loads(members: list[Runner]) -> dict:
    """{runner pk: turns it is executing now}: the member with the fewest takes the
    next chat, as fail-over moves one."""
    return {m.pk: Turn.objects.filter(claimed_by=m, status__in=list(EXECUTING)).count() for m in members}


def fail_over(fleet: RunnerFleet, now: dt.datetime) -> list[str]:
    """Move each chat that is bound to a gone member runner, and has a turn waiting or was
    open when its machine vanished (`runner_leave.mark_lost`: no leave emptied it), to the
    live runner OF THE SAME TREE with the most room — never to another tree's
    runner, whose owner, vault and organisation are another's.
    `placement.move_queued_turns` does the move: a real transfer, carrying the work
    when the old member still answers and the history when it does not. Acts as the
    owner of that tree's runners (the fleet's owner for its own tree), who
    administers every one of them."""
    from apps.canopy_sessions import placement as session_placement  # noqa: PLC0415 — canopy_sessions imports harness
    from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — as above
    from apps.canopy_sessions.models import RunnerBinding  # noqa: PLC0415 — as above

    from . import initiator as who  # noqa: PLC0415 — initiator imports the agents stack
    from . import sensitivity  # noqa: PLC0415 — as above

    members = list(fleet.members.select_related("fleet", "owner"))
    gone = {m.pk for m in members if _gone(m, now)}
    if not gone:
        return []
    bound = RunnerBinding.objects.select_related("session", "runner__owner")
    bindings = list(bound.filter(runner_id__in=gone, session__turns__status=Turn.QUEUED).distinct())
    waiting = {b.pk for b in bindings}
    bindings += list(bound.filter(runner_leave.lost_q(gone)).exclude(pk__in=waiting))
    if not bindings:
        return []
    targets = in_service([m for m in members if m.pk not in gone])
    if not targets:
        return []  # the grow step is already bringing one in for these turns
    load, room = loads(targets), capacity.rooms(targets, now)
    did = []
    for b in bindings:
        session = b.session
        if sensitivity.is_sensitive(session):
            continue  # a sealed conversation is moved by its own people
        mine = [m for m in targets if m.fleet_tree_id == b.runner.fleet_tree_id
                and m.owner_id == b.runner.owner_id]
        if not mine:
            continue  # the grow step brings a member, with a runner for this tree
        target = min(capacity.unless_low(mine, room), key=lambda m: load[m.pk])
        owner = b.runner.owner
        if b.pk not in waiting:
            try:
                if runner_leave.move_lost(session, b.runner, target):
                    load[target.pk] += 1
                    did.append(f"moved idle session {str(session.pk)[:8]} to {target.name}")
            except (LookupError, ValueError, RuntimeError, FileExistsError) as exc:
                logger.info("fleet %s: could not move idle session %s off %s: %s",
                            fleet.name, session.pk, b.runner.name, exc)
            continue
        try:
            moved = session_placement.move_queued_turns(
                session=session, placement=str(target.id), user=owner,
                initiator=who.for_user(owner, via="fleet", assurance=""))
        except (LookupError, ValueError, RuntimeError) as exc:
            logger.info("fleet %s: could not move session %s off %s: %s",
                        fleet.name, session.pk, b.runner.name if b.runner else "?", exc)
            continue
        load[target.pk] += len(moved)
        did.append(f"moved {len(moved)} turn(s) of session {str(session.pk)[:8]} to {target.name}")
    return did


def _waiting_on_full(full: dict, now: dt.datetime) -> list[Turn]:
    """The oldest waiting message of each chat stuck on one of these full members for
    `full_move_after`, longest wait first: one bound there, or started "on the fleet" and
    pinned there before any machine took it. Left alone: a sensitive conversation (its own
    people move it), a message that waits for something other than room, one a person pinned
    to that machine, and a chat that moved within `MOVE_AGAIN_AFTER`."""
    from . import sensitivity  # noqa: PLC0415 — initiator's stack, as fail_over

    queued = (Turn.objects.filter(status=Turn.QUEUED, chat_session__isnull=False)
              .filter(Q(chat_session__runner_binding__runner_id__in=full)
                      | Q(chat_session__runner_binding__isnull=True, pinned_runner_id__in=full))
              .select_related("agent", "chat_session", "chat_session__runner_binding")
              .order_by("created_at"))
    out, seen = [], set()
    for t in queued:
        session = t.chat_session
        if session.pk in seen:
            continue
        seen.add(session.pk)
        if now - t.created_at < full_move_after():
            continue
        binding = getattr(session, "runner_binding", None)
        if binding is None:
            chosen = not (session.metadata or {}).get("requested_fleet_id")
        else:
            moved = binding.transferred_at
            if moved is not None and now - moved < MOVE_AGAIN_AFTER:
                continue
            # A pin older than the last move is that move's own.
            chosen = t.pinned_runner_id is not None and (moved is None or moved < t.created_at)
        if chosen or sensitivity.is_sensitive(session) or blocking_turn(t) is not None:
            continue
        out.append(t)
    return out


def relieve_full(live: list[Runner], now: dt.datetime) -> list[str]:
    """Move a chat that has waited `full_move_after` on a full member (`capacity.full`) to
    one of the same tree and owner that says it has room. Without this it waits for as long
    as the turns ahead of it run, and a machine added for it is one it cannot use.

    `placement.move_queued_turns` moves it, as in `fail_over`, but the full member still
    answers, so its work is packed and restored first. At most MOVES_PER_TARGET chats per
    target each tick."""
    from apps.canopy_sessions import placement as session_placement  # noqa: PLC0415 — canopy_sessions imports harness

    from . import initiator as who  # noqa: PLC0415 — initiator imports the agents stack

    if not full_move_after() or FleetHold.is_held():
        return []
    full = {m.pk: m for m in live if m.power == Runner.POWER_ON and capacity.full(m, now)}
    if not full:
        return []
    waiting = _waiting_on_full(full, now)
    if not waiting:
        return []
    targets = [m for m in in_service(live) if m.pk not in full and capacity.has_room(m, now)]
    room, given = capacity.rooms(targets, now), dict.fromkeys((m.pk for m in targets), 0)
    did = []
    for t in waiting:
        session = t.chat_session
        binding = getattr(session, "runner_binding", None)
        source = full[binding.runner_id if binding else t.pinned_runner_id]
        mine = [m for m in targets if m.fleet_tree_id == source.fleet_tree_id
                and m.owner_id == source.owner_id]
        mine = [m for m in capacity.unless_low(mine, room) if given[m.pk] < MOVES_PER_TARGET]
        if not mine:
            continue
        target = min(mine, key=lambda m: (given[m.pk], room[m.pk].order(m.name)))
        try:
            moved = session_placement.move_queued_turns(
                session=session, placement=str(target.id), user=source.owner, why="was full",
                initiator=who.for_user(source.owner, via="fleet", assurance=""))
        except (LookupError, ValueError, RuntimeError) as exc:
            logger.info("fleet: could not move session %s off full %s: %s", session.pk, source.name, exc)
            continue
        given[target.pk] += 1
        did.append(f"moved {len(moved)} turn(s) of session {str(session.pk)[:8]} "
                   f"off full {source.name} to {target.name}")
    return did


def register() -> None:
    ticks.register("harness.runner_fleets", tick, tick_every_s)
