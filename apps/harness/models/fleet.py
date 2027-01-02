"""Runner fleets, holds, invitations, pairings and private runners.

Framework tier. Split from the former models.py; `apps.harness.models` re-exports.
"""
from __future__ import annotations

import datetime as dt
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from .credentials import RunnerAccountList
from .runner import Runner


class FleetHold(models.Model):
    """The fleet-wide hold: while `held`, NO runner is handed a turn — anywhere.

    The per-runner pause (`Runner.paused`) parks one box; this parks the whole fleet,
    for the moment something is starting sessions nobody can account for. Turns keep ENQUEUING while held — that
    is the point: they pile up QUEUED, each carrying its origin, `origin_ref.trigger`
    and initiator, so `/harness/turns?status=queued` is the list of everything that
    tried to start, and `unclaimable_queued_turns` names the hold as the reason.

    Enforced in ONE place, `claim.claim_next_turn` (both the HTTP and the WebSocket
    claim run through it), so it binds every runner regardless of its binary. Like the
    runner pause it stops STARTING work, never finishing it: an executing turn keeps
    its lease, and no NEW claim, ride or pin is granted while held.

    What it cannot reach, because none of it passes through a claim: a laptop emdash
    session that keeps working after its turn was closed on delivery (stop that with
    `interrupt_session`); a menu answer pressed into a live session; and `claude -p`
    run directly by canopy CLI tools or a local launchd job.

    A single row (pk=1). Set and released only by a superuser — it spans every tenant.
    """

    SINGLETON_PK = 1

    held = models.BooleanField(default=False)
    note = models.CharField(max_length=500, blank=True, default="")
    held_at = models.DateTimeField(null=True, blank=True)
    held_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                null=True, blank=True, related_name="+")

    @classmethod
    def current(cls) -> "FleetHold":
        row, _ = cls.objects.get_or_create(pk=cls.SINGLETON_PK)
        return row

    @classmethod
    def is_held(cls) -> bool:
        return cls.objects.filter(pk=cls.SINGLETON_PK, held=True).exists()


#: How long a pairing invitation stays open: long enough for `up.sh` to bring a
#: box up and the operator to touch their passkey, short enough that a forgotten
#: one is no standing way in.
INVITATION_TTL = dt.timedelta(hours=1)


class RunnerInvitation(models.Model):
    """A person invites ONE new cloud box, named, into ONE workspace, bound to the
    box's EC2 instance role — so the box pairs holding no long-lived secret.

    `up.sh` creates it with the operator's own token once the stack's role exists.
    The operator approves it from a browser, behind a passkey step-up
    (`/api/harness/runner-invitations/{id}/approve`) — a token cannot, so neither
    `up.sh` nor the box can approve its own. The box then proves its role
    (`POST /api/harness/runners/pair-by-role`, `aws_iam_proof`) and canopy-web
    creates the Runner (owned by the invitation's creator, in its workspace) with
    an ACTIVE aws-iam device key, and marks the invitation consumed. Single use.

    One live (unconsumed) invitation per (role, name): a new one replaces it.
    """

    PENDING, APPROVED, CONSUMED, EXPIRED = "pending", "approved", "consumed", "expired"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    #: The Runner.name the box will pair as (`runner/ec2/_lib.sh::runner_name_ok`).
    name = models.CharField(max_length=63)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE,
                                  related_name="runner_invitations")
    #: The person inviting the box: they approve it, and they own the runner.
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                   related_name="+")
    #: The box's instance role, canonical (`aws_iam_proof.canonical_role_arn`).
    role_arn = models.CharField(max_length=300)
    #: sha256 of `role_arn` — the `jkt` the box's aws-iam device key will carry.
    role_jkt = models.CharField(max_length=64, db_index=True)
    #: The box's zero-knowledge ECDH public key (the `<stack>-ecdh` KMS key), when
    #: `up.sh` could read it: one approval covers both. {} when none.
    ecdh_public_jwk = models.JSONField(default=dict, blank=True)
    #: The runners the machine will pair as
    #: (`docs/architecture/runners.md § Several runners on one machine`): `[{name, workspace, kind, slug,
    #: ecdh_public_jwk, runner_id}]`. `kind` is "tree" or "agent" (`slug` names the
    #: agent). Empty for a single-runner invitation, which pairs as `name` in
    #: `workspace` by its instance role (`invited_runners`). `runner_id` is filled in when
    #: the box pairs.
    runners = models.JSONField(default=list, blank=True)
    #: Pair its runners directed-only (`Runner.directed`): a test box (`up.sh
    #: --test`) is directed from the moment it pairs, before anyone could route to it.
    directed = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                    null=True, blank=True, related_name="+")
    consumed_at = models.DateTimeField(null=True, blank=True)
    runner = models.ForeignKey(Runner, on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="+")
    #: A FLEET's invitation (`fleets.py`): approving it activates the fleet, and it
    #: is used up by that approval — its members join on AWS's word, never on it.
    fleet = models.ForeignKey("RunnerFleet", on_delete=models.CASCADE, null=True, blank=True,
                              related_name="invitations")

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["role_jkt", "name"], condition=models.Q(consumed_at__isnull=True),
                                    name="one_live_runner_invitation_per_role_and_name"),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"runner-invitation:{self.name}:{self.status}"

    def save(self, *args, **kwargs):
        if self.expires_at is None:
            self.expires_at = (self.created_at or timezone.now()) + INVITATION_TTL
        super().save(*args, **kwargs)

    @property
    def expired(self) -> bool:
        return self.consumed_at is None and timezone.now() >= self.expires_at

    @property
    def status(self) -> str:
        if self.consumed_at is not None:
            return self.CONSUMED
        if self.expired:
            return self.EXPIRED
        return self.APPROVED if self.approved_at is not None else self.PENDING


#: How long a laptop pairing waits for its approval and claim.
PAIRING_TTL = dt.timedelta(minutes=15)


#: Added to `expires_at` on approval, so a slow claim after a late approval works.
PAIRING_APPROVAL_GRACE = dt.timedelta(minutes=10)


class RunnerFleet(models.Model):
    """A set of interchangeable cloud runners: the instances of ONE EC2 Auto Scaling
    group, which canopy-web grows and shrinks with the work waiting for it
    (`apps/harness/fleets.py`).

    A person approves the fleet ONCE, from a browser behind a passkey (its
    `RunnerInvitation`); no token can. After that an instance joins on its own when
    AWS says it is the fleet's: STS that it signs as `assumed-role/<role>/<i-…>`,
    EC2 that the instance carries the group's reserved `aws:autoscaling:groupName`
    tag. Each member is its own runner with its own device key (role + instance id);
    all of them open vaults with the fleet's one KMS ECDH key, which only the role
    can use, and read the fleet's account list.
    """

    PENDING, ACTIVE, RETIRED = "pending", "active", "retired"
    STATUS_CHOICES = [(PENDING, "Waiting for approval"), (ACTIVE, "Active"), (RETIRED, "Retired")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    #: A slug, and the prefix of every member's name (`<name>-<instance id>`).
    name = models.CharField(max_length=40, unique=True)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE,
                                  related_name="runner_fleets")
    #: Its creator, who approves it and owns every member.
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    #: The members' instance role, canonical (`aws_iam_proof.canonical_role_arn`).
    role_arn = models.CharField(max_length=300)
    role_jkt = models.CharField(max_length=64, unique=True)
    #: The fleet's ECDH public key (its KMS key), approved with the fleet.
    ecdh_public_jwk = models.JSONField(default=dict, blank=True)
    #: The fleet's RSA-4096 public key (its KMS `RSA_4096` key, beside the ECDH one), `{}`
    #: when its stack has made none. Approved with the fleet when it came with it; one added
    #: to an approved fleet waits for its owner's approval (`fleet_rsa`), and its members
    #: hold it only once approved. Every member's device key carries it as its RSA key.
    rsa_public_jwk = models.JSONField(default=dict, blank=True, db_default={})
    rsa_approved_at = models.DateTimeField(null=True, blank=True)
    rsa_approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                        null=True, blank=True, related_name="+")
    region = models.CharField(max_length=32)
    group_name = models.CharField(max_length=255)
    min_members = models.PositiveSmallIntegerField(default=1)
    max_members = models.PositiveSmallIntegerField(default=4)
    #: Turns one member runs at once — how many waiting turns one more member absorbs.
    member_turns = models.PositiveSmallIntegerField(default=2)
    account_list = models.ForeignKey(RunnerAccountList, on_delete=models.PROTECT, related_name="fleets")
    #: The fleet's own copy of each vault key wrapped to its ECDH key,
    #: `{vault_id: {"kv": n, "wrap": …}}`: what a new member is given (`fleets.join`).
    #: Ciphertext for a key only the fleet's role can use; canopy-web opens none of it.
    vault_wraps = models.JSONField(default=dict, blank=True)
    #: The fleet's routing: every row an agent's runner list or a workspace's runner
    #: order holds for its members, `{key: fields}` (`fleets.sync_routing`). Members are
    #: routed as the fleet, so a new member joins with these rows and a change to one
    #: member's rows reaches all of them; kept here so it outlives every member.
    routing = models.JSONField(default=dict, blank=True)
    #: A machine in service this long is replaced by a clean one and deleted
    #: (`fleet_replacements.py`). NULL: only when a person asks.
    rotate_after_hours = models.PositiveIntegerField(null=True, blank=True)
    #: Minutes running work on a machine being emptied gets before it is stopped and
    #: carried on elsewhere (`RunnerLeave.time_limit_minutes`); 0 is no limit.
    drain_minutes = models.PositiveIntegerField(default=30, db_default=30)
    #: What each of the fleet's own runners has switched on (`box_features.py`) unless its own
    #: `Runner.box_features` is set, so a machine that joins tomorrow comes up like the others.
    #: Not another tree's runners: those read their tree's (`RunnerFleetTree.box_features`).
    box_features = models.JSONField(default=dict, blank=True, db_default={})
    #: {instance id: iso time} — when the scaler first saw each machine in service, which
    #: its age counts from: a spare waits in the warm pool for days without ageing.
    in_service_since = models.JSONField(default=dict, blank=True, db_default={})
    #: {instance id: {"since": iso time, "late": iso time}} — each machine AWS lists that no
    #: runner ever joined from, when the scaler first saw it, and when it had taken too long
    #: (`fleet_replacements.START_WITHIN`). A late one is kept here for a day after it is gone.
    unjoined = models.JSONField(default=dict, blank=True, db_default={})
    #: What stops canopy-web replacing or removing any machine, as of the last tick ("" when
    #: nothing does): the group is set up to keep used machines.
    group_problem = models.CharField(max_length=300, blank=True, default="", db_default="")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING)
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                    null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:  # pragma: no cover
        return f"fleet:{self.name}"


class RunnerFleetAdmin(models.Model):
    """Someone its owner trusts to look after a fleet (`apps/harness/fleet_admins.py`)."""

    fleet = models.ForeignKey(RunnerFleet, on_delete=models.CASCADE, related_name="admins")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    granted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["fleet", "user"], name="one_admin_grant_per_fleet_user")]


class RunnerFleetReplacement(models.Model):
    """One used machine of a fleet on its way out, and the record of how it went
    (`apps/harness/fleet_replacements.py`): emptied, then deleted with its disk, never
    stopped and kept. Usually a clean machine is started first and takes its sessions
    over; one the fleet no longer needs (`IDLE`) goes to a machine already there."""

    AGE, ASKED, IDLE, UNJOINED = "age", "asked", "idle", "unjoined"
    REASON_CHOICES = [(AGE, "Reached its age"), (ASKED, "A person asked"), (IDLE, "No longer needed"),
                      (UNJOINED, "Never finished starting")]

    WAITING, STARTING, DRAINING, DELETING = "waiting", "starting", "draining", "deleting"
    DONE, CANCELLED, GONE = "done", "cancelled", "gone"
    STATUS_CHOICES = [
        (WAITING, "Waiting its turn"), (STARTING, "Its replacement is starting"),
        (DRAINING, "Moving its sessions"), (DELETING, "Being deleted"), (DONE, "Deleted"),
        (CANCELLED, "Cancelled"), (GONE, "Left the fleet by itself")]
    #: At most one machine of a fleet is in one of these, `set_aside` ones apart.
    ACTIVE = (STARTING, DRAINING, DELETING)
    OPEN = (WAITING, *ACTIVE)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    fleet = models.ForeignKey(RunnerFleet, on_delete=models.CASCADE, related_name="replacements")
    instance_id = models.CharField(max_length=32)
    #: The machine that takes over ("" until it is ready).
    replacement_instance_id = models.CharField(max_length=32, blank=True, default="")
    reason = models.CharField(max_length=10, choices=REASON_CHOICES)
    asked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                 null=True, blank=True, related_name="+")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=WAITING)
    #: DRAINING, with nothing left but work that a person must decide about, or runs that canopy does
    #: not stop and that move when they end: it is kept, takes nothing new, and the next machine's replacement does not wait for it.
    set_aside = models.BooleanField(default=False, db_default=False)
    #: What it waits for now, in one sentence; and, when a person should look, what is wrong.
    note = models.CharField(max_length=500, blank=True, default="")
    problem = models.CharField(max_length=500, blank=True, default="")
    problem_since = models.DateTimeField(null=True, blank=True)
    #: Every problem it had, `[{"at": iso time, "problem": str}]`: what the trial is judged on.
    problems = models.JSONField(default=list, blank=True)
    #: Work in progress: the machines in service before a clean one was asked for (so the
    #: new one is told apart), the runners whose leave this started, and
    #: {session id: {"state", "ended", "refused", "reassigned", "why"}} over every leave it started.
    in_service_before = models.JSONField(default=list, blank=True)
    leaves = models.JSONField(default=list, blank=True)
    sessions = models.JSONField(default=dict, blank=True)
    #: {session id: "nothing" | "saved" | "only_there"}: what the conversations that were closed already held
    #: (`canopy_sessions.closed_work.outcomes`).
    closed_work = models.JSONField(default=dict, blank=True, db_default={})
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    drained_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["fleet"], condition=models.Q(
                status__in=["starting", "draining", "deleting"], set_aside=False),
                                    name="one_active_replacement_per_fleet"),
            models.UniqueConstraint(fields=["fleet", "instance_id"],
                                    condition=models.Q(status__in=["waiting", "starting", "draining", "deleting"]),
                                    name="one_open_replacement_per_machine"),
        ]

    def count(self, **want) -> int:
        """How many of its sessions match: `count(state="moved", ended="stopped")`."""
        return sum(1 for s in (self.sessions or {}).values() if all(s.get(k) == v for k, v in want.items()))


class RunnerFleetMinute(models.Model):
    """One minute of a fleet as its scaler saw it, and what it decided and why
    (`apps/harness/fleet_minutes.py`): the record that says whether the fleet's rules, the
    number of machines and their size are right. Numbers and machine names only."""

    HOLD, GROW, SHRINK, REPLACE = "hold", "grow", "shrink", "replace"
    DECISIONS = [(HOLD, "No change"), (GROW, "One or more machines more"),
                 (SHRINK, "One machine fewer"), (REPLACE, "Replacing a machine")]

    fleet = models.ForeignKey(RunnerFleet, on_delete=models.CASCADE, related_name="minutes")
    at = models.DateTimeField()
    decision = models.CharField(max_length=10, choices=DECISIONS, default=HOLD)
    why = models.CharField(max_length=300, blank=True, default="")
    #: What the tick did, in its own words.
    did = models.JSONField(default=list, blank=True)
    #: Machines: asked for, taking work, on their way, and those with room for a heavy turn.
    desired = models.PositiveSmallIntegerField(default=0)
    in_service = models.PositiveSmallIntegerField(default=0)
    coming = models.PositiveSmallIntegerField(default=0)
    with_room = models.PositiveSmallIntegerField(default=0)
    #: The fleet could have done without one of them (`fleet_replacements.spare`).
    spare = models.BooleanField(default=False)
    #: Why a machine the fleet does not need stays, when that is only that an organisation is not ready on any other
    #: one (`fleet_replacements.kept_by`); "" otherwise.
    unready = models.CharField(max_length=300, blank=True, default="", db_default="")
    #: Turns: executing; waiting for the fleet at all, long enough to grow for, and on a full
    #: machine though another has room; and the longest wait among them.
    turns = models.PositiveIntegerField(default=0)
    queued = models.PositiveIntegerField(default=0)
    starving = models.PositiveIntegerField(default=0)
    stuck = models.PositiveIntegerField(default=0)
    oldest_wait_s = models.PositiveIntegerField(default=0)
    #: [{"machine", **capacity.Room.said()}], one per machine in service.
    machines = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-at"]
        indexes = [models.Index(fields=["fleet", "-at"], name="fleetminute_fleet_at_idx"),
                   models.Index(fields=["at"], name="fleetminute_at_idx")]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.fleet_id} @ {self.at:%Y-%m-%d %H:%M} {self.decision}"


class RunnerFleetTree(models.Model):
    """One MORE workspace tree a fleet's members run a runner for (a multi-tree fleet,
    `apps/harness/fleets.py`). The fleet's own tree is the fleet itself (`RunnerFleet`
    holds its approval, key, copies and routing); each row here is another, with ALL
    of those of its own, so a member of a fleet with two trees is a machine running
    two runners, each isolated as on a single box of several runners.

    Who decides. The fleet's owner offers its machines to the tree, and must be able to
    run work at the tree's ROOT (its runners serve the whole tree, and the owner holds
    root on every member). An ADMIN of the tree's root workspace approves it, from a
    browser behind a passkey, and owns its runners. That may be the fleet's owner, but
    only if they are such an admin: one person may run a fleet for trees they
    administer; an editor who can only offer it cannot also approve it. Nothing of the
    tree joins before that. If either loses their right (`fleets.tree_lost`, asked at
    every join and every scaler tick), the tree's runners are HELD at once (they claim
    nothing and are given no vault copy) and the tree is retired only if the right is
    still missing after a grace (`RUNNER_FLEET_TREE_GRACE_S`, 24 h); restored if it
    comes back.
    """

    PENDING, ACTIVE, RETIRED = "pending", "active", "retired"
    STATUS_CHOICES = [(PENDING, "Waiting for approval"), (ACTIVE, "Active"), (RETIRED, "Retired")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    fleet = models.ForeignKey(RunnerFleet, on_delete=models.CASCADE, related_name="trees")
    #: The workspace this tree's runners are paired into. Its slug is also the
    #: runner's id on a member (`tree:<slug>` in the stack's `Runners`, Unix user
    #: `cu-<slug>`, KMS key slot) and the suffix of its runner's name
    #: (`<fleet>-<instance id>-<slug>`).
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    #: What the people of this tree call the fleet (`machine_names.fleet_name`): every place
    #: one of them sees the fleet or its runners uses it, never the fleet's own name, which is
    #: another organisation's. Set when the tree is first offered (`fleets.default_tree_name`,
    #: `<workspace>-fleet-<n>`); the fleet's owner may rename it. Display only: runner names
    #: and ids, and so routing, are unchanged.
    display_name = models.CharField(max_length=40, blank=True, default="", db_default="")
    #: The fleet's owner, who offered its machines to this tree.
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    #: The tree's OWN ECDH public key: a KMS key of the fleet's `-ecdh` stack that the
    #: member's root-only broker derives with for this tree's runner only. Never the
    #: fleet's key or another tree's (`fleets.request_tree`), so a vault copy for this
    #: tree opens for no other tree's runner on the same machine.
    ecdh_public_jwk = models.JSONField(default=dict, blank=True)
    #: The tree's OWN RSA-4096 key, beside its ECDH key (as `RunnerFleet.rsa_public_jwk`):
    #: approved with the tree, or, added later, by the tree's owner (`fleet_rsa`).
    rsa_public_jwk = models.JSONField(default=dict, blank=True, db_default={})
    rsa_approved_at = models.DateTimeField(null=True, blank=True)
    rsa_approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                        null=True, blank=True, related_name="+")
    #: As `RunnerFleet.box_features`, for this tree's runners on every member: set by the tree's
    #: owner or an admin of its root, never taken from the fleet.
    box_features = models.JSONField(default=dict, blank=True, db_default={})
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING)
    #: The person of THIS tree who approved it: the owner of its runners, as a
    #: fleet's creator is of its own tree's.
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                              related_name="+")
    approved_at = models.DateTimeField(null=True, blank=True)
    #: The list its runners read: one of the tree owner's sets (its vault for this
    #: tree, `account_lists.vault_in_tree`). Set on approval.
    account_list = models.ForeignKey(RunnerAccountList, on_delete=models.PROTECT, null=True, blank=True,
                                     related_name="fleet_trees")
    #: As `RunnerFleet.vault_wraps`, wrapped to THIS tree's key.
    vault_wraps = models.JSONField(default=dict, blank=True)
    #: As `RunnerFleet.routing`, for this tree's runners only.
    routing = models.JSONField(default=dict, blank=True)
    #: Since when the tree has lost a right it runs on (`fleets.tree_lost`), and why:
    #: its runners are held (claim nothing, are given no vault copy) meanwhile; the
    #: tree is retired once this is older than `RUNNER_FLEET_TREE_GRACE_S`, and
    #: restored, nothing lost, if the right comes back first. NULL while all is well.
    lost_since = models.DateTimeField(null=True, blank=True)
    lost_reason = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [models.UniqueConstraint(fields=["fleet", "workspace"], name="uniq_fleet_tree_workspace")]

    def __str__(self) -> str:  # pragma: no cover
        return f"fleet-tree:{self.fleet_id}:{self.workspace_id}:{self.status}"

    @property
    def approved_by(self):
        """Who approved it: its owner (the same person, as for a fleet's own tree)."""
        return self.owner

    @property
    def approved_by_id(self):
        return self.owner_id


class FleetCharter(models.Model):
    """A person's one approval of a fleet for their organisation's vaults (`fleet_charters.py`).

    An admin of a workspace tree's root compares a short fingerprint of a fleet's ECDH key
    (printed by `fleet.sh` from KMS, under the operator's own AWS login, and shown on the
    fleet's page) and signs, in their browser, with their own vault key:

        canopy-vault/v1/charter|<tree root>|<fleet id>|<ECDH jkt>|<aws account>|<role arn>|<owner>|scope=tree|<issued at>

    From then on a keeper that holds the key of a vault in that tree, and trusts the signer
    for THAT vault (their key is in the vault's encrypted record), wraps the vault key to the
    fleet's ECDH key with nobody asked: every agent of the organisation, those made later
    included. canopy-web stores the statement and checks it, but cannot make one: the
    keeper verifies the signature itself. Withdrawn by its signer, by the fleet's owner, or
    when the fleet (or the tree's place in it) is retired; keepers then stop granting on it.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    fleet = models.ForeignKey(RunnerFleet, on_delete=models.CASCADE, related_name="charters")
    #: The tree the charter is for, when it is not the fleet's own: its key is that tree's.
    fleet_tree = models.ForeignKey(RunnerFleetTree, on_delete=models.CASCADE, null=True, blank=True,
                                   related_name="charters")
    #: The root workspace of the organisation whose vaults it covers (the signed `tree_id`).
    tree_root = models.CharField(max_length=64, db_index=True)
    #: The signed fields, exactly as signed.
    ecdh_jkt = models.CharField(max_length=64, db_index=True)
    aws_account = models.CharField(max_length=20, blank=True, default="")
    role_arn = models.CharField(max_length=255)
    owner_email = models.CharField(max_length=254)
    issued_at = models.CharField(max_length=40)
    signer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    #: The thumbprint of the vault key it was signed with (the signer's keyset then).
    signer_jkt = models.CharField(max_length=64)
    sig = models.CharField(max_length=128)
    #: The fleet's RSA-4096 key the signer approved with a second signature bound to `sig`
    #: (`fleet_charters.rsa_msg`): its name, and that signature. Blank = the charter names
    #: only the ECDH key. It lives and ends with the charter.
    rsa_kid = models.CharField(max_length=64, blank=True, default="", db_default="")
    rsa_sig = models.CharField(max_length=128, blank=True, default="", db_default="")
    #: One of the fleet's machines vouched to the signer, with the ECDH key this charter
    #: approved, that `rsa_vouch_kid` is the fleet's RSA key (`fleet_vouches.py`). Only the
    #: signer's browser can check `rsa_vouch`; it grants nothing.
    rsa_vouch_kid = models.CharField(max_length=64, blank=True, default="", db_default="")
    rsa_vouch = models.CharField(max_length=64, blank=True, default="", db_default="")
    rsa_vouched_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    withdrawn_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    withdrawn_why = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ["created_at"]
        constraints = [models.UniqueConstraint(fields=["ecdh_jkt", "tree_root", "signer"],
                                               condition=models.Q(withdrawn_at__isnull=True),
                                               name="one_live_charter_per_key_tree_signer")]

    def __str__(self) -> str:  # pragma: no cover
        return f"fleet-charter:{self.fleet_id}:{self.tree_root}:{self.signer_id}"


class RunnerPairing(models.Model):
    """A laptop box asks to be paired, and a person approves it in their browser
    (`apps/harness/api_runner_pairings.py`).

    The box makes its device key first and opens a pairing with a DPoP proof of
    it (anonymous: no token exists yet). The person opens `/pair/<user_code>`,
    picks a workspace and a name, and approves behind a passkey step-up. The
    approval's one-time secret goes back ONLY through a redirect to the box's
    loopback (`redirect_port`), so whoever approves must be at that machine. The
    box then claims with the secret and a proof of the same key, and gets a
    Runner whose device key is already ACTIVE. Single use; one live pairing per
    key (`jkt`).
    """

    PENDING, APPROVED, CONSUMED, DECLINED, EXPIRED = "pending", "approved", "consumed", "declined", "expired"
    PLATFORMS = ("macos", "windows", "linux")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    #: What the person checks against the box's window: `ABCD-EFGH`.
    user_code = models.CharField(max_length=9, unique=True)
    #: The box's signing key (reduced public JWK) and its RFC 7638 thumbprint.
    public_jwk = models.JSONField(default=dict)
    jkt = models.CharField(max_length=64, db_index=True)
    kind = models.CharField(max_length=16)
    ecdh_public_jwk = models.JSONField(default=dict, blank=True)
    ecdh_store = models.CharField(max_length=16, blank=True, default="")
    #: Self-reported by the box: shown to the approver, trusted for nothing.
    hostname = models.CharField(max_length=100, blank=True, default="")
    account = models.CharField(max_length=100, blank=True, default="")
    platform = models.CharField(max_length=10)
    #: The runner it makes drives emdash (else Claude CLI): an emdash the box can
    #: actually drive, as `api_runner_pairings.drives_emdash` decides it.
    has_emdash = models.BooleanField(default=False)
    redirect_port = models.PositiveIntegerField()
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, null=True, blank=True,
                                  related_name="+")
    #: The Runner.name the approver chose.
    name = models.CharField(max_length=63, blank=True, default="")
    #: Who the approver said the runner works for: True = just them (a private runner),
    #: False = their agents too (shared, takes routed turns). None until approved; a
    #: reconnect keeps the runner's own setting.
    private = models.BooleanField(null=True, blank=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                    null=True, blank=True, related_name="+")
    approved_at = models.DateTimeField(null=True, blank=True)
    #: sha256 of the approval's one-time secret; the raw value is only ever in
    #: the loopback redirect.
    secret_hash = models.CharField(max_length=64, blank=True, default="")
    declined_at = models.DateTimeField(null=True, blank=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    runner = models.ForeignKey(Runner, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    #: The runner this box says it already IS (its runner.json), when its token stopped
    #: working: approved by that runner's owner, the claim adds the key to that runner
    #: instead of making a new one. The box's word alone changes nothing.
    reconnect_runner = models.ForeignKey(Runner, on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name="+")

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:  # pragma: no cover
        return f"runner-pairing:{self.user_code}:{self.status}"

    def save(self, *args, **kwargs):
        if self.expires_at is None:
            self.expires_at = (self.created_at or timezone.now()) + PAIRING_TTL
        super().save(*args, **kwargs)

    @property
    def status(self) -> str:
        if self.consumed_at is not None:
            return self.CONSUMED
        if self.declined_at is not None:
            return self.DECLINED
        if timezone.now() >= self.expires_at:
            return self.EXPIRED
        return self.APPROVED if self.approved_at is not None else self.PENDING


class PrivateRunner(models.Model):
    """A PERSON's own machine: plain Claude Code with the canopy plugin, no runner app.

    On its own it never claims a turn and nothing routes to it. It exists so a session a person
    opens there with an agent is a real, recorded turn (`Turn.ORIGIN_LOCAL`,
    `apps/harness/local_turns.py`): who ran it, on which machine, under which license.
    It belongs to the person, not to an agent or a workspace — one private runner serves
    every agent they use. When the machine also runs the runner app,
    `runner` links the two, and that runner is marked `private`.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                              related_name="private_runners")
    #: What the person calls it (`canopy private-runner register --name`), e.g. aath-mbp.
    name = models.CharField(max_length=100)
    #: The hostname it registered from — a hint for the person, never an identity.
    host = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    #: Last time a direct turn opened or renewed from it.
    last_seen_at = models.DateTimeField(null=True, blank=True)
    retired_at = models.DateTimeField(null=True, blank=True)
    #: The runner this machine also is: one machine, one object with
    #: two powers — direct sessions here, and the runner app's turns. Its device key is
    #: what a direct turn proves itself with.
    runner = models.OneToOneField("harness.Runner", null=True, blank=True,
                                  on_delete=models.SET_NULL, related_name="private_runner")

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["owner", "name"], name="one_private_runner_name_per_owner"),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"private_runner:{self.name}"
