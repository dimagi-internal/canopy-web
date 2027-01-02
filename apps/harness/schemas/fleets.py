"""Runner fleet schemas."""
from __future__ import annotations

import datetime as dt
import uuid
from typing import Literal

from ninja import Schema
from pydantic import Field


class RunnerFleetMemberOut(Schema):
    id: uuid.UUID
    name: str
    instance_id: str
    #: Where the scaler has it: on / stopped (a spare, or being deleted) / waking / held (its tree lost a right).
    power: str
    live_status: str


class RunnerFleetOut(Schema):
    """A runner fleet: one EC2 Auto Scaling group whose instances join as its
    members once its owner approved it, and whose size canopy-web sets from the
    work waiting for it."""

    id: uuid.UUID
    name: str
    workspace: str
    #: pending (waiting for its owner's approval) / active / retired.
    status: str
    role_arn: str
    region: str
    group_name: str
    min_members: int
    max_members: int
    #: Turns one member runs at once.
    member_turns: int
    #: A machine in service this many hours is replaced by a clean one and deleted;
    #: null when only a person has one replaced.
    rotate_after_hours: int | None = None
    #: Minutes running work on a machine being emptied gets before it is stopped and
    #: carried on elsewhere; 0 is no limit.
    drain_minutes: int = 30
    #: {shared_env, turn_users} for every runner of the fleet's own tree, a new machine's included,
    #: unless it has a setting of its own; {} is nothing set, which is both on.
    box_features: dict = {}
    #: What stops any machine being replaced or removed; "" when nothing does.
    group_problem: str = ""
    #: Why a machine the fleet does not need has stayed longer than the idle time, when the only reason is that an
    #: organisation is not ready on any other one: which, what is wrong, and since when. "" and null otherwise.
    unready: str = ""
    unready_since: dt.datetime | None = None
    #: The account list every member reads, and the vault its values are in
    #: (made with the first member). Null for an admin who does not own the fleet.
    account_list_id: uuid.UUID | None = None
    credential_vault_id: uuid.UUID | None = None
    has_ecdh_key: bool = False
    #: Its KMS RSA-4096 key beside the ECDH key, and that key's fingerprint (compare it with
    #: `fleet.sh`'s, read from KMS); `rsa_waiting`: added since the fleet was approved, and
    #: waiting for your approval (`POST …/rsa-key/approve`).
    has_rsa_key: bool = False
    rsa_fingerprint: str = ""
    rsa_waiting: bool = False
    approved_at: dt.datetime | None = None
    owner_email: str = ""
    #: You own it: its size, keys, names and admins are yours to change. An admin
    #: (`GET …/admins`) reads it, replaces machines and sets its rotation.
    can_manage: bool = False
    #: Its members' runners for the fleet's own tree.
    members: list[RunnerFleetMemberOut] = []
    #: The other workspace trees its members serve, each with its own runners.
    trees: list["RunnerFleetTreeOut"] = []


class RunnerFleetIn(Schema):
    """A new fleet (or the same pending one, asked again): `fleet.sh up` sends it
    once its stack exists. Nothing joins until its creator approves it."""

    name: str = Field(..., pattern=r"^[a-z]([a-z0-9-]{0,38}[a-z0-9])?$")
    workspace: str
    role_arn: str
    ecdh_public_jwk: dict | None = None
    #: The fleet's KMS RSA-4096 key (RSA_4096, e = 65537), when its `-ecdh` stack made one:
    #: approved with the fleet.
    rsa_public_jwk: dict | None = None
    region: str = Field("us-east-1", pattern=r"^[a-z]{2}(-[a-z]+)+-\d$")
    group_name: str = Field(..., pattern=r"^[A-Za-z0-9_+=,.@/-]+$", max_length=255)
    min_members: int = Field(1, ge=1, le=50)
    max_members: int = Field(4, ge=1, le=50)
    member_turns: int = Field(2, ge=1, le=32)
    #: One of your account lists for the members to read (other runners may read it
    #: too, in this tree or another); omitted, the fleet gets a new one.
    account_list: uuid.UUID | None = None


class RunnerFleetSizeIn(Schema):
    min_members: int = Field(..., ge=1, le=50)
    max_members: int = Field(..., ge=1, le=50)


class RunnerFleetRotationIn(Schema):
    """Both settings, as they should be. Either takes effect on the scaler's next tick; a
    machine already being emptied keeps the limit it started with."""

    #: Replace a machine once it has been in service this long; null for never.
    rotate_after_hours: int | None = Field(None, ge=1, le=24 * 90)
    #: How long running work gets on a machine being emptied before it is stopped and
    #: carried on elsewhere; 0 for no limit.
    drain_minutes: int = Field(30, ge=0, le=7 * 24 * 60)


class RunnerFleetMachineRunnerOut(Schema):
    """One runner on a machine: one workspace tree's."""

    runner_id: uuid.UUID
    name: str
    workspace: str
    live_status: str
    open_sessions: int


class RunnerFleetMachineOut(Schema):
    """One machine of a fleet, with every tree's runner on it."""

    instance_id: str
    #: running / silent (in service, and no runner of it answers) / draining (its sessions
    #: are moving off) / deleting / starting / spare (set up, has never done work).
    state: str
    #: When it went into service, which its age counts from; null for a spare.
    in_service_since: dt.datetime | None = None
    #: When it reaches the fleet's age; null when the fleet has none.
    due_at: dt.datetime | None = None
    #: How full its disk is, as it last reported; null when it has not.
    disk_pct: int | None = None
    #: Under 10% of its disk is free: another machine of the fleet that can take new work now
    #: gets it, and this one only what none of them can.
    low_disk: bool = False
    #: Its open replacement, and the machine whose sessions it is being given ("" for none).
    replacement_id: uuid.UUID | None = None
    taking_over_from: str = ""
    runners: list[RunnerFleetMachineRunnerOut] = []


class RunnerFleetWorkLeftOut(Schema):
    """One moved session whose work is still only on the machine: how much, never what."""

    session_id: str
    why: str = ""
    #: What its last snapshot counted; null when it was never packed.
    commits: int | None = None
    files: int | None = None
    snapshot_bytes: int | None = None


class RunnerFleetReplacementRunnerOut(Schema):
    """Where emptying one of the machine's runners stands (`GET /runners/{id}/leave` has
    each session, for that runner's owner)."""

    runner_id: uuid.UUID
    name: str
    workspace: str
    #: You own this runner, so you can read its sessions.
    mine: bool
    #: When running work is stopped; null for no limit.
    deadline: dt.datetime | None = None
    done: bool
    remaining: int
    moved: int
    closed: int
    refused: int
    executing: int
    #: Moved sessions that keep the machine, each of them, whoever may read it. Empty for a
    #: runner the fleet's owner does not own (its owner sees them).
    work_left: list[RunnerFleetWorkLeftOut] = []


class RunnerFleetProblemOut(Schema):
    at: dt.datetime
    problem: str


class RunnerFleetReplacementSessionOut(Schema):
    """One session the replacement moved or tried to move, and what became of it."""

    session_id: str
    #: moved / closed (quiet, closed instead of moved) / kept (moved, but its old task was
    #: left open holding the only copy of its work) / refused (could not move) /
    #: restore_failed (moved, but its work did not restore on the new machine) / waiting.
    outcome: str
    why: str = ""
    #: Among the moved: `stopped` (cut off at the time limit) or `asking` (waiting for a
    #: person's answer); "" when it finished by itself.
    ended: str = ""
    #: Who it is, for a session you may read; "" otherwise.
    agent: str = ""
    person: str = ""
    title: str = ""


class SpreadOut(Schema):
    """Where a measure lay: the middle one, the 90th and 99th of 100, and the most. Null: not measured."""

    median: int | None = None
    p90: int | None = None
    p99: int | None = None
    most: int | None = None


class RunnerFleetMachinesOut(SpreadOut):
    """Machines in service over the recorded minutes, and the bounds now."""

    fewest_allowed: int
    most_allowed: int


class RunnerFleetShapeOut(Schema):
    """The recorded work on machines of one size: how many it would have taken each minute."""

    shape: str
    processors: int
    memory_mb: int
    machines: SpreadOut
    average: float
    processor_hours: float  # what they add up to: compare shapes by this and by price
    limited_by_processor: float  # the share of minutes it, not memory, decided how many
    limited_by_memory: float


class RunnerFleetChangeOut(Schema):
    at: dt.datetime
    decision: str  # hold / grow / shrink / replace
    why: str
    did: list[str] = []
    desired: int


class RunnerFleetHoldOut(Schema):
    """Why the number of machines stayed as it was, and for what share of the minutes."""

    why: str
    share: float


class RunnerFleetLongWaitOut(Schema):
    """One of the runs that waited longest. `withheld`: the reader may not read that run's log, so it is not named."""

    turn_id: uuid.UUID | None = None
    sent_at: dt.datetime | None = None
    waited_s: int
    why: Literal["own_chat_busy", "no_machine", "other"]
    said: str = ""  # what canopy last said it was waiting for, "" when it said nothing
    withheld: bool


class RunnerFleetLateStartsOut(Schema):
    """Runs that started over a minute after they were sent, by why."""

    runs: int
    own_chat_busy: int  # its own chat was still working on an earlier message
    no_machine: int  # no machine could take it: more or bigger ones would help
    other: int
    longest_no_machine_s: int
    longest: list[RunnerFleetLongWaitOut] = []  # the longest first


class RunnerFleetAddedOut(Schema):
    """Machines removed because there was no work for them."""

    removed: int
    never_used: int  # of those, the ones that never ran anything


class RunnerFleetDiskOut(Schema):
    """How full the machines' disks got. `fullest` is 0 to 1; null when none was measured."""

    fullest: float | None = None
    machines: int
    nearly_full: int  # reached 80%, where a machine starts to clear old files


class RunnerFleetReportOut(Schema):
    """Whether a fleet has enough machines, too many, and of the right size. Shares are 0 to 1,
    of the minutes recorded; null when none were."""

    since: dt.datetime
    until: dt.datetime
    minutes: int  # the scaler recorded
    recorded_since: dt.datetime | None = None  # the first of them: later than `since` when the record is shorter
    work_minutes: int  # the machines recorded, which `shapes` replays
    machines: RunnerFleetMachinesOut
    no_room: float | None = None  # no machine could have taken a heavy turn
    at_most_and_no_room: float | None = None  # ... and the fleet may run no more
    spare: float | None = None  # one machine could have been done without
    stuck: float | None = None  # a chat waited on a full machine while another had room
    turns: int
    wait_seconds: SpreadOut  # from sent to started
    oom_kills: int
    last_oom_at: dt.datetime | None = None
    late_starts: RunnerFleetLateStartsOut
    added: RunnerFleetAddedOut
    disk: RunnerFleetDiskOut
    turn_peak_mb: SpreadOut
    turn_average_mb: SpreadOut
    turn_cpu_seconds: SpreadOut
    turn_peak_cores_pct: SpreadOut  # 100 is one whole processor
    shapes: list[RunnerFleetShapeOut] = []
    holds: list[RunnerFleetHoldOut] = []  # the commonest reasons for no change
    changes: list[RunnerFleetChangeOut] = []  # the last 200
    changes_total: int = 0  # `changes` holds the newest 200 of them


class ClosedLookedAtOut(Schema):
    """The conversations that were closed already when a machine went, by what they still held there."""

    nothing: int = 0
    #: canopy holds a copy of the work.
    saved: int = 0
    #: It could not be copied (or not yet): it was on that machine only.
    only_there: int = 0


class RunnerFleetReplacementOut(Schema):
    """A used machine being emptied and deleted, or one that was: kept as history."""

    id: uuid.UUID
    instance_id: str
    #: The machine that takes, or took, its sessions; "" until one is ready.
    replacement_instance_id: str = ""
    #: age (reached the fleet's age) / asked (a person) / idle (the fleet needs fewer) /
    #: unjoined (it never finished starting).
    reason: str
    asked_by_email: str = ""
    #: waiting / starting (the clean machine) / draining (moving sessions) / deleting /
    #: done (deleted) / cancelled / gone (it left the fleet by itself).
    status: str
    #: What it waits for now, and what a person should look at ("" when nothing).
    note: str = ""
    problem: str = ""
    problem_since: dt.datetime | None = None
    #: Every problem it had.
    problems: list[RunnerFleetProblemOut] = []
    created_at: dt.datetime
    started_at: dt.datetime | None = None
    ready_at: dt.datetime | None = None
    #: How long the clean machine took to be ready for every tree.
    ready_after_s: int | None = None
    drained_at: dt.datetime | None = None
    ended_at: dt.datetime | None = None
    #: How its sessions went. `stopped` and `asking` are among the moved: cut off at the
    #: limit, or waiting for a person's answer. `refused`: could not move at some point.
    #: `reassigned`, among the moved too: quiet since an earlier move, so nothing was copied or started, it only
    #: has a new machine to start on. 0 on a record from before this was counted.
    moved: int = 0
    reassigned: int = 0
    closed: int = 0
    stopped: int = 0
    asking: int = 0
    refused: int = 0
    closed_looked_at: ClosedLookedAtOut = ClosedLookedAtOut()
    #: Each runner of the machine, while it is being emptied.
    runners: list[RunnerFleetReplacementRunnerOut] = []
    #: Each session it moved or tried to, and what became of it.
    sessions: list[RunnerFleetReplacementSessionOut] = []


class RunnerFleetTreeOut(Schema):
    """One more workspace tree a fleet's members run a runner for: offered by the
    fleet's owner, approved by an admin of that tree's root workspace, who owns its
    runners."""

    id: uuid.UUID
    fleet_id: uuid.UUID
    fleet_name: str
    #: What this tree's people call the fleet, everywhere they see it or its runners
    #: (`machine_names.fleet_name`): `<workspace>-fleet-<n>` until the fleet's owner renames it.
    name: str = ""
    #: The workspace its runners are paired into (and their id on a member).
    workspace: str
    #: pending (waiting for an admin of the tree) / active / retired.
    status: str
    #: Who runs the machines: the fleet's owner, root on every member.
    fleet_owner_email: str = ""
    role_arn: str
    region: str
    group_name: str
    member_turns: int
    has_ecdh_key: bool = False
    #: As on a fleet: the tree's own RSA-4096 key, and whether it waits for its owner.
    has_rsa_key: bool = False
    rsa_fingerprint: str = ""
    rsa_waiting: bool = False
    #: What each of the tree's runners has switched on (`PUT …/trees/{id}/box-features`), unless its own is set.
    box_features: dict = {}
    #: Who approved it, and owns its runners.
    owner_email: str = ""
    approved_at: dt.datetime | None = None
    #: Set while the tree has lost a right it runs on: its runners claim nothing, and
    #: it is retired if the right is still missing at `held_until`; restored if it
    #: comes back first.
    held_since: dt.datetime | None = None
    held_until: dt.datetime | None = None
    held_reason: str = ""
    account_list_id: uuid.UUID | None = None
    credential_vault_id: uuid.UUID | None = None
    #: The page an admin of the tree's root approves it on.
    approve_url: str
    created_at: dt.datetime
    members: list[RunnerFleetMemberOut] = []


class RunnerFleetTreeIn(Schema):
    """`fleet.sh up --runners`: offer the fleet's machines to one more workspace tree.
    `ecdh_public_jwk` is that tree's own KMS key (its slot in the fleet's -ecdh stack)."""

    workspace: str = Field(..., max_length=64)
    ecdh_public_jwk: dict
    #: The tree's own KMS RSA-4096 key beside it, when the stack made one.
    rsa_public_jwk: dict | None = None


class RunnerFleetRsaKeyIn(Schema):
    """`fleet.sh up` on an approved fleet whose `-ecdh` stack has since made an RSA-4096 key:
    the fleet's own (`workspace` empty) or one tree's. It waits for one approval."""

    rsa_public_jwk: dict
    #: The tree it is the key of, by its workspace; empty for the fleet's own tree.
    workspace: str = Field("", max_length=64)


class RunnerFleetTreeNameIn(Schema):
    """What the tree's people will call the fleet: a slug, no fleet's or other tree's name."""

    name: str = Field(..., max_length=40)


class RunnerFleetTreeApproveIn(Schema):
    """Optional: one of your account lists for the tree's runners to read. Omitted,
    they read the fleet's when you own the fleet, else a new set of yours."""

    account_list: uuid.UUID | None = None


class RunnerFleetAgentOut(Schema):
    """One agent whose work can reach the fleet (routed to its runners through the agent's
    runner list, a runner rule or the workspace runner order), and whether the fleet's
    machines can open its zero-knowledge secrets (`fleet_agents.agents_of`)."""

    slug: str
    name: str
    workspace: str
    #: ready (every machine can open them, now and after replacements) / waiting (the
    #: caller gives the fleet access once, or a keeper is passing it on) / needs_person
    #: (someone else in the agent's vault has to act first; `detail` says who and what).
    #: / no_key (the agent's vault has no key yet, so no keeper can pass one on; `detail` says
    #: who can set it up).
    status: str
    #: The caller can give access now: they manage the agent's vault and hold its key.
    can_give: bool = False
    #: The ONE member key to wrap the vault key to; the copy then reaches every machine.
    key: uuid.UUID | None = None
    #: The organisation (workspace tree) whose runners these are.
    tree: str = ""
    #: What it waits for, in one sentence ("" when ready).
    detail: str = ""
    #: People who hold the agent's vault key and manage its vault: who can give access.
    granters: list[str] = []


class FleetCharterOut(Schema):
    """One person's live approval of a fleet for their organisation's vaults."""

    id: uuid.UUID
    tree_root: str
    ecdh_jkt: str
    fingerprint: str
    by_email: str
    issued_at: str
    created_at: dt.datetime
    #: The signer's key and signature, so `canopy fleet approve` can check what was stored.
    by_jkt: str = ""
    sig: str = ""
    #: The fleet RSA key this approval also covers, and the signature that says so; blank = only the P-256 key.
    rsa_kid: str = ""
    rsa_sig: str = ""
    #: The rest of what was signed, so the signer's browser can check its own approval.
    fleet_id: str = ""
    aws_account: str = ""
    role_arn: str = ""
    owner: str = ""
    #: The fleet's machines' proof to the signer that `rsa_vouch_kid` is the fleet's RSA key,
    #: made with the key this approval names (`fleet_vouches`); blank until one answers.
    rsa_vouch_kid: str = ""
    rsa_vouch: str = ""
    #: False once the signer replaced the vault key that signed this: they can add nothing to it,
    #: only withdraw it and approve the fleet again.
    signer_key_current: bool = True


class FleetCharterOfferOut(Schema):
    """One organisation a fleet serves, and the statement an admin of it signs to let the
    fleet open every vault of that organisation (`fleet_charters`). `statement` is what
    is signed, fields joined; `fingerprint` is the fleet key's, as `fleet.sh up` prints it."""

    #: None for the fleet's own tree, else the `RunnerFleetTree` id.
    tree: uuid.UUID | None = None
    fleet_name: str
    tree_root: str
    fleet_id: str
    ecdh_jkt: str
    ecdh_public_jwk: dict
    aws_account: str
    role_arn: str
    owner: str
    issued_at: str
    statement: str
    fingerprint: str
    #: The fleet's RSA-4096 key, once approved for its machines; blank while it has none.
    rsa_kid: str = ""
    rsa_fingerprint: str = ""
    rsa_public_jwk: dict | None = None
    #: The caller may sign: an admin of `tree_root` with a vault key of their own.
    can_sign: bool
    mine: FleetCharterOut | None = None
    charters: list[FleetCharterOut] = []


class FleetCharterIn(Schema):
    """Your signature over the offer's statement, made in your browser with your vault key."""

    tree: uuid.UUID | None = None
    issued_at: str = Field(max_length=40)
    by_jkt: str = Field(max_length=64)
    sig: str = Field(max_length=128)


class FleetCharterRsaIn(Schema):
    """Your signature that your approval also covers the fleet's RSA key, made in your browser."""

    tree: uuid.UUID | None = None
    rsa_kid: str = Field(max_length=64)
    by_jkt: str = Field(max_length=64)
    sig: str = Field(max_length=128)


class FleetCharterRecordOut(Schema):
    """One of your fleet approvals, as a vault's signed record holds it (the browser adds
    your public key)."""

    tree_root: str
    fleet_id: str
    ecdh_jkt: str
    aws_account: str
    role_arn: str
    owner: str
    issued_at: str
    scope: str = "tree"
    sig: str
    by: str
    by_email: str = ""
    by_jkt: str
    rsa_kid: str = ""
    rsa_sig: str = ""


class FleetCharterVaultOut(Schema):
    """A vault of the organisation, for writing an approval into its signed record."""

    kind: str
    slug: str = ""
    vault_id: str = ""
    name: str
    #: The caller's role in it: owner, admin, member, or "" (none).
    role: str = ""
    #: The caller holds a copy of its current key.
    held: bool = False
    #: The workspace the vault is in: the browser reads and writes an agent's vault there,
    #: which may be another organisation than the page it approves from.
    workspace: str = ""


class FleetCharterWithdrawIn(Schema):
    tree: uuid.UUID | None = None
