"""Runner fleets — the routes (`apps/harness/fleets.py` is the mechanism).

* `POST /api/harness/runner-fleets/` — `fleet.sh up`, with its creator's own
  token, once the fleet's stack exists: a PENDING fleet and the invitation its
  creator approves on the usual approve page, from a browser behind a passkey. A
  token cannot approve it (`api_runner_invitations.approve_runner_invitation`).
* `GET /api/harness/runner-fleets/` and `/{id}` — your fleets and their members.
* `PUT /api/harness/runner-fleets/{id}/size` — the bounds the scaler keeps it in.
* `PUT /api/harness/runner-fleets/{id}/rotation` — how old a machine gets before it is
  replaced, and how long its running work is given (`fleet_replacements.py`).
* `PUT …/{id}/box-features` — the shared toolchain and turn users for every machine of the
  fleet, the ones that join later included (`box_features.py`).
* `GET …/{id}/machines`, `GET …/{id}/replacements` — its machines, and each one that was
  or is being replaced or removed.
* `GET …/{id}/agents` — the agents routed to it, and whether its machines can open each
  one's secrets (`fleet_agents.py`): one approval of one machine covers them all.
* `GET …/{id}/charter`, `POST …/{id}/charter`, `POST …/{id}/charter/withdraw` — one
  approval of the fleet for an organisation's vaults (`fleet_charters.py`): an admin of
  the organisation's root compares the fleet key's fingerprint and signs, in the browser
  behind a passkey; keepers then give every vault of the organisation to the fleet.
* `POST …/{id}/machines/{instance_id}/replace`, `POST …/{id}/replacements/{id}/cancel`.
* `POST /api/harness/runner-fleets/{id}/retire` — no more members join and the
  scaler leaves its group alone (`fleet.sh down` then sets the group to zero).
* `POST …/{id}/rsa-key` — `fleet.sh up`: an RSA-4096 key the fleet's (or a tree's) `-ecdh`
  stack made after it was approved; `POST …/{id}/rsa-key/approve` (the fleet's own) and
  `POST …/trees/{tree_id}/rsa-key/approve` (a tree's), from a browser behind a passkey,
  by whoever approves those machines (`fleet_rsa.py`).

* `GET …/{id}/admins`, `POST …/{id}/admins`, `DELETE …/{id}/admins/{user_id}` — who else may
  look after it (`fleet_admins.py`).

Only a fleet's owner changes it. Its admins read it, its machines, report and replacements,
and replace a machine or stop that. Anyone else is told who may, if their runner list shows
them one of its machines; to everyone else it is not found.

More workspace trees (`RunnerFleetTree`, a multi-tree fleet; `fleets.request_tree`):

* `POST /api/harness/runner-fleets/{id}/trees` — `fleet.sh up --runners`: the owner,
  who must be able to run work at that tree's ROOT too (they hold root on every
  member, and its runners serve the whole tree), offers the fleet's machines to it.
* `GET /api/harness/runner-fleets/trees/{tree_id}` — the fleet's owner, the tree's,
  a person who may run work in the tree, or an admin of its root.
* `POST /api/harness/runner-fleets/trees/{tree_id}/approve` — an ADMIN of the tree's
  root workspace, from a browser behind a passkey; a token cannot. The fleet's owner
  may approve their own offer only if they are such an admin. The approver owns its
  runners. One tree's approval never lets another tree's work onto the machines.
* `POST /api/harness/runner-fleets/trees/{tree_id}/retire` — the fleet's owner, the
  tree's, or any admin of its root: its runners are retired at once.
* `PUT /api/harness/runner-fleets/trees/{tree_id}/name` — the fleet's owner: what the
  tree's people call the fleet (`fleets.rename_tree`). Display only.
* `GET /api/harness/runner-fleets/trees/{tree_id}/sole-holdings` — the secrets nobody could
  open once the fleet stops serving the tree. Retiring a tree or a fleet is refused for them
  until the caller accepts the loss (`sole_holdings`).
* `PUT /api/harness/runner-fleets/trees/{tree_id}/box-features` — the tree's owner or an
  admin of its root: the shared toolchain and turn users for its runners.
"""
from __future__ import annotations

import datetime as dt
import uuid

from django.contrib.auth.models import User
from django.http import HttpRequest
from django.utils import timezone
from ninja import Query, Router, Status
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.events import activity
from apps.events import audit as events_audit
from apps.passkeys import stepup
from apps.workspaces import permissions as perms

from . import (
    aws_iam_proof,
    box_features,
    device_key_notify,
    device_keys,
    fleet_admins,
    fleet_agents,
    fleet_charters,
    fleet_minutes,
    fleet_replacements,
    fleet_rsa,
    fleets,
    machine_names,
    sole_holdings,
)
from .api_runner_invitations import _may_invite_into, approve_url, fleet_out, fleet_tree_out, invitation_out
from .models import Runner, RunnerAccountList, RunnerFleet, RunnerFleetReplacement, RunnerFleetTree
from .runner_queries import listed_runners
from .schemas import (
    FleetCharterIn,
    FleetCharterOfferOut,
    FleetCharterRecordOut,
    FleetCharterRsaIn,
    FleetCharterVaultOut,
    FleetCharterWithdrawIn,
    RunnerAdminIn,
    RunnerAdminOut,
    RunnerBoxFeaturesIn,
    RunnerFleetAgentOut,
    RunnerFleetIn,
    RunnerFleetMachineOut,
    RunnerFleetOut,
    RunnerFleetReplacementOut,
    RunnerFleetReportOut,
    RunnerFleetRotationIn,
    RunnerFleetRsaKeyIn,
    RunnerFleetSizeIn,
    RunnerFleetTreeApproveIn,
    RunnerFleetTreeIn,
    RunnerFleetTreeNameIn,
    RunnerFleetTreeOut,
    RunnerInvitationOut,
    SoleHoldingsOut,
)

router = Router(auth=session_auth, tags=["harness"])


def _own_fleet_or_404(request: HttpRequest, fleet_id: uuid.UUID) -> RunnerFleet:
    fleet = (RunnerFleet.objects.select_related("owner", "account_list")
             .filter(pk=fleet_id, owner=request.user).first())
    if fleet is None:
        raise _fleet_refusal(request, fleet_id, owner_only=True)
    return fleet


def _fleet_refusal(request: HttpRequest, fleet_id: uuid.UUID, *, owner_only: bool = False,
                   charter: bool = False, retire: bool = False) -> HttpError:
    """Why this caller may not have a fleet. One with a machine their runner list shows them (each row names its
    fleet and its fleet's id) is a 403 saying who may; any other is "not found", as one that does not exist."""
    machine = listed_runners(request, Runner.objects.filter(fleet_id=fleet_id)
                             .select_related("fleet", "fleet_tree", "owner")).first()
    if machine is None:
        return HttpError(404, "fleet not found")
    # Named as their list names it: another organisation's tree has its own name for it, and is not told whose it is.
    name = machine_names.fleet_name(machine)
    # The address is the one on the machine's row, never one they are not already given.
    # Nor their own, when the machine is theirs and the fleet is not: they are not who to ask.
    named = machine.fleet_tree_id is None and machine.owner_id not in (None, request.user.pk)
    who = f"its owner ({machine.owner.email})" if named else "its owner"
    if charter:
        return HttpError(403, f"you can see machines of the fleet {name} but not its approvals: they are for {who}, "
                              "or whoever manages runners at the top of an organisation it serves. Ask one of them")
    if retire:
        return HttpError(403, f"you can see machines of the fleet {name} but not retire a runner into it: that takes "
                              f"{who}, or whoever looks after its share for the runner's organisation. Ask them to do it")
    if owner_only:
        return HttpError(403, f"you can see machines of the fleet {name} but not do this to it: only {who} may. "
                              "Ask them to do it")
    return HttpError(403, f"you can see machines of the fleet {name} but not read or run the fleet: that takes "
                          f"{who} or one of its admins. Its owner can make you one if you are in its workspace (MCP "
                          f"grant_runner_fleet_admin, POST /api/harness/runner-fleets/{fleet_id}/admins)")


def _fleet_or_404(request: HttpRequest, fleet_id: uuid.UUID) -> RunnerFleet:
    """A fleet its caller owns or is an admin of, to read it, replace a machine or set
    when machines are replaced. What only its owner may do asks `_own_fleet_or_404`."""
    fleet = RunnerFleet.objects.select_related("owner", "account_list").filter(pk=fleet_id).first()
    if fleet is None or not fleet_admins.may_look_after(request.user, fleet):
        raise _fleet_refusal(request, fleet_id)
    return fleet


def _save_box_features(row: RunnerFleet | RunnerFleetTree, payload: RunnerBoxFeaturesIn) -> dict:
    """Keep what `payload` switches on for a fleet's or a tree's runners; what it was before."""
    after = box_features.stored(payload)
    before = dict(row.box_features or {})
    if before != after:
        row.box_features = after
        row.save(update_fields=["box_features", "updated_at"])
    return before


@router.post("/", response={201: RunnerInvitationOut},
             summary="Ask for a runner fleet (approved by you, with a passkey)")
# member (else 404) with agent.work in the named workspace, as for a box's invitation
# asking for a fleet is asking for its invitation; approving it is the passkey-gated
# approve route (runner.invited / .approved activity)
@gate("agent.work", kind="request")
def create_runner_fleet(request: HttpRequest, payload: RunnerFleetIn):
    """A fleet of interchangeable cloud runners: the instances of one EC2 Auto
    Scaling group (`group_name`) signing with one instance role (`role_arn`),
    whose ECDH key is the fleet's KMS key (`ecdh_public_jwk`). Returns the
    invitation to approve at `approve_url`, once, with a passkey; after that every
    instance the group starts joins on its own as your runner in `workspace`, and
    canopy-web keeps the group between `min_members` and `max_members` by the work
    waiting for it. Asking again before approving replaces what you asked."""
    slug = _may_invite_into(request, payload.workspace)
    if payload.min_members > payload.max_members:
        raise HttpError(422, "min_members must not be more than max_members")
    alist = None
    if payload.account_list is not None:
        # Someone else's set is "not found", as their fleet is.
        alist = RunnerAccountList.objects.filter(pk=payload.account_list, owner=request.user).first()
        if alist is None:
            raise HttpError(404, "account list not found")
    try:
        invitation = fleets.create(
            user=request.user, name=payload.name, workspace=slug, role_arn=payload.role_arn,
            ecdh_public_jwk=payload.ecdh_public_jwk, region=payload.region, group_name=payload.group_name,
            min_members=payload.min_members, max_members=payload.max_members,
            member_turns=payload.member_turns, account_list=alist, rsa_public_jwk=payload.rsa_public_jwk)
    except (fleets.FleetRefused, aws_iam_proof.AwsProofError, device_keys.KeyError_, fleet_rsa.RsaRefused) as exc:
        raise HttpError(422, str(exc)) from exc
    activity.emit(activity.RUNNER_INVITED, workspace=slug, actor=request.user, surface="runner",
                  ref=str(invitation.pk), meta={"name": invitation.name, "fleet": payload.name})
    device_key_notify.notify_invitation_on_commit(invitation, approve_url(invitation))
    return Status(201, invitation_out(invitation))


@router.get("/", response=list[RunnerFleetOut], summary="Your runner fleets")
@gate("self", "fleet-admin")  # the fleets the caller owns or is an admin of
def list_runner_fleets(request: HttpRequest):
    """Every fleet you own or are an admin of, with its live members and where the scaler has each."""
    return [fleet_out(f, viewer=request.user) for f in fleet_admins.looked_after_by(request.user)]


# ---- more workspace trees -------------------------------------------------------------
# Declared before `/{fleet_id}`, which would match `trees`.

def _tree_or_404(request: HttpRequest, tree_id: uuid.UUID) -> RunnerFleetTree:
    """A tree its caller may see: the fleet's owner, the tree's (who owns its runners),
    or a person who may run work in the tree. Anyone else gets "not found", as for
    someone else's fleet."""
    tree = (RunnerFleetTree.objects.select_related("fleet__owner", "owner", "account_list")
            .filter(pk=tree_id).first())
    if tree is None or not (request.user.pk in (tree.fleet.owner_id, tree.owner_id)
                            or perms.can(request.user, tree.workspace_id, perms.AGENT_WORK)
                            or fleets.is_tree_admin(request.user, tree)):
        raise HttpError(404, "fleet tree not found")
    return tree


@router.get("/charters/mine", response=list[FleetCharterRecordOut],
            summary="Your live fleet approvals for a workspace's organisation, to put in a new vault")
@gate("self")  # the caller's own approvals only
def list_my_fleet_charters(request: HttpRequest, agent: str = "", vault: str = ""):
    """Each fleet approval you signed for the organisation an agent's vault (`agent`, its
    slug) or a workspace vault (`vault`, its id) is in, with your signature: a browser
    making a vault's first key writes them into its signed record, so a new agent reaches
    the fleets you approved with nobody asked. The browser checks each one is signed by
    your own key before it writes it. Empty for a vault that does not exist."""
    from apps.agents.models import Agent, Vault  # noqa: PLC0415 — agents imports harness

    ws = ""
    if agent:
        ws = Agent.objects.filter(slug=agent).values_list("workspace_id", flat=True).first() or ""
    elif vault:
        try:
            ws = Vault.objects.filter(pk=uuid.UUID(vault)).values_list("workspace_id", flat=True).first() or ""
        except ValueError:
            ws = ""
    return fleet_charters.mine_for_record(request.user, fleets.tree_root(ws)) if ws else []


@router.get("/trees/{tree_id}", response=RunnerFleetTreeOut, summary="A workspace tree a runner fleet serves")
@gate("self", "agent.work")  # the fleet's or the tree's owner, or agent.work in the tree's workspace; else 404
def get_runner_fleet_tree(request: HttpRequest, tree_id: uuid.UUID):
    """The tree, who offered it and who runs the machines, whether a person of the tree
    approved it, and its runners."""
    return fleet_tree_out(_tree_or_404(request, tree_id))


@router.post("/trees/{tree_id}/approve", response=RunnerFleetTreeOut,
             summary="Approve a runner fleet serving your workspace tree (browser session + passkey step-up)")
# an admin (runners.route) of the TREE's root workspace (not the fleet's), from a
# browser behind a fresh passkey; a token is refused. The fleet's owner too, only if
# they are such an admin. Lets the fleet's machines run this tree's work (a
# lifecycle act recorded as runner.invitation.approved, like a box's approval).
@gate("runners.route", kind="action", step_up=True)
def approve_runner_fleet_tree(request: HttpRequest, tree_id: uuid.UUID, payload: RunnerFleetTreeApproveIn):
    """Let the fleet's members each run a runner for this workspace tree: yours, in this
    workspace, reading `account_list` (one of yours; omitted, the fleet's when you
    own it, else a new one). The machines are the fleet owner's: they hold root on
    every member, as on any machine of several runners. Only a person who may run
    work in this tree; approving twice is a no-op."""
    tree = _tree_or_404(request, tree_id)
    if not fleets.may_approve_tree(tree, request.user):
        raise HttpError(403, "approving needs to be an admin of this workspace tree's root")
    stepup.require_recent_step_up(request)
    alist = None
    if payload.account_list is not None:
        alist = RunnerAccountList.objects.filter(pk=payload.account_list, owner=request.user).first()
        if alist is None:
            raise HttpError(404, "account list not found")
    was = tree.status
    try:
        fleets.approve_tree(tree, request.user, account_list=alist)
    except fleets.FleetRefused as exc:
        raise HttpError(409, str(exc)) from exc
    if was != RunnerFleetTree.ACTIVE:
        activity.emit(activity.RUNNER_INVITATION_APPROVED, workspace=tree.workspace_id, actor=request.user,
                      surface="runner", ref=str(tree.pk),
                      meta={"name": tree.fleet.name, "fleet": tree.fleet.name, "tree": tree.workspace_id,
                            "role_arn": tree.fleet.role_arn})
    return fleet_tree_out(_tree_or_404(request, tree_id))


def _tree_to_retire(request: HttpRequest, tree_id: uuid.UUID) -> RunnerFleetTree:
    tree = _tree_or_404(request, tree_id)
    if request.user.pk not in (tree.fleet.owner_id, tree.owner_id) and not fleets.is_tree_admin(request.user, tree):
        raise HttpError(403, "only the fleet's owner, the tree's owner or an admin of the tree's root retires it")
    return tree


def _live_members(holder) -> list[Runner]:
    return list(holder.members.exclude(status=Runner.RETIRED))


@router.get("/trees/{tree_id}/sole-holdings", response=SoleHoldingsOut,
            summary="The secrets nobody could open once a runner fleet stops serving a tree")
# who may retire the tree; names, never a value
@gate("self", "runners.route")
def runner_fleet_tree_sole_holdings(request: HttpRequest, tree_id: uuid.UUID):
    """Ask before a tree leaves a fleet (`fleet.sh up --remove-tree`): every vault value and lent
    token that only the tree's runners can open, by agent and name."""
    tree = _tree_to_retire(request, tree_id)
    return sole_holdings.shown_to(request.user, sole_holdings.of(_live_members(tree), [tree]))


@router.post("/trees/{tree_id}/retire", response={200: RunnerFleetTreeOut, **refusals(409)},
             summary="Stop a runner fleet serving a workspace tree")
# the fleet's owner, the tree's owner, or an admin (runners.route) of the tree's root
# (else 404/403); ends the tree's place in the fleet and retires its runners — a
# lifecycle act (runner.fleet.tree_retired in the tree's workspace), not a setting
@gate("self", "runners.route", kind="action")
def retire_runner_fleet_tree(request: HttpRequest, tree_id: uuid.UUID, accept_loss: bool = False):
    """The fleet's machines stop running this tree's work: every runner of it is
    retired now (what it was running is queued again) and none joins again until
    the tree is asked for and approved anew. The fleet's owner, the tree's owner, or
    any admin of the tree's root workspace. 409 `sole_holder`, changing nothing, while the
    tree's runners alone can open a vault value or a lent token; `accept_loss=true` retires
    it anyway."""
    tree = _tree_to_retire(request, tree_id)
    what = f"{tree.fleet.name}'s machines for {tree.workspace_id}"
    lost = sole_holdings.refuse_loss(request.user, what, _live_members(tree), [tree], accept_loss=accept_loss)
    fleets.retire_tree(tree, by=request.user)
    sole_holdings.record(lost, what, by=request.user.email)
    return fleet_tree_out(_tree_or_404(request, tree_id))


@router.put("/trees/{tree_id}/name", response=RunnerFleetTreeOut,
            summary="Name a runner fleet as one more workspace tree it serves sees it")
# the fleet's owner only (else 404/403): a display name, nothing routes on it
@gate("self", setting=True)
def rename_runner_fleet_tree(request: HttpRequest, tree_id: uuid.UUID, payload: RunnerFleetTreeNameIn):
    """What the people of this tree read wherever they see the fleet or its runners (pickers,
    runner lists, a session's header, alerts, move messages), instead of the fleet's own name,
    which is another organisation's. Lowercase letters, digits and '-'; no fleet's or other
    tree's name. Runner names and ids do not change, so neither does routing."""
    tree = _tree_or_404(request, tree_id)
    if request.user.pk != tree.fleet.owner_id:
        raise HttpError(403, "only the fleet's owner names it for another organisation")
    before = {"name": tree.display_name}
    try:
        fleets.rename_tree(tree, payload.name, request.user)
    except fleets.FleetRefused as exc:
        raise HttpError(422, str(exc)) from exc
    events_audit.note_change(scope=f"runner-fleet-tree:{tree.pk}", before=before, after={"name": tree.display_name},
                             workspace=tree.fleet.workspace)
    return fleet_tree_out(_tree_or_404(request, tree_id))


@router.put("/trees/{tree_id}/box-features", response=RunnerFleetTreeOut,
            summary="Switch the shared toolchain or turn users on or off for one more tree's runners on a fleet")
# the tree's owner or an admin (runners.route) of the tree's root (else 404/403), never the
# fleet's owner as such: the runners are the tree's
@gate("self", "runners.route", setting=True)
def set_runner_fleet_tree_box_features(request: HttpRequest, tree_id: uuid.UUID, payload: RunnerBoxFeaturesIn):
    """What `PUT /runner-fleets/{id}/box-features` is for the fleet's own runners, for this tree's
    runner on every machine of the fleet, the ones that join later included. A runner with a setting
    of its own keeps that one. The tree's owner, or an admin of the tree's root workspace."""
    tree = _tree_or_404(request, tree_id)
    if request.user.pk != tree.owner_id and not fleets.is_tree_admin(request.user, tree):
        raise HttpError(403, "only the tree's owner or an admin of the tree's root sets this for its runners")
    before = _save_box_features(tree, payload)
    events_audit.note_change(scope=f"runner-fleet-tree:{tree.pk}", before={"box_features": before},
                             after={"box_features": tree.box_features}, workspace=tree.workspace)
    return fleet_tree_out(_tree_or_404(request, tree_id))


@router.post("/trees/{tree_id}/rsa-key/approve", response=RunnerFleetTreeOut,
             summary="Approve the RSA key a fleet's workspace tree added (browser session + passkey step-up)")
# an admin (runners.route) of the TREE's root, as for approving the tree, from a browser
# behind a fresh passkey: which key receives the tree's vault keys is a trust decision
@gate("runners.route", setting=True, step_up=True)
def approve_runner_fleet_tree_rsa_key(request: HttpRequest, tree_id: uuid.UUID):
    """The tree's machines may receive its vault keys wrapped to the RSA-4096 key its stack
    made beside its ECDH key (compare `rsa_fingerprint` with `fleet.sh`'s first). Every
    machine of the tree carries it from now on; approving twice is a no-op."""
    tree = _tree_or_404(request, tree_id)
    stepup.require_recent_step_up(request)
    try:
        fleets.approve_rsa_key(tree, request.user)
    except fleets.FleetRefused as exc:
        raise HttpError(403 if not fleets.may_approve_rsa(tree, request.user) else 409, str(exc)) from exc
    return fleet_tree_out(_tree_or_404(request, tree_id))


@router.get("/{fleet_id}", response=RunnerFleetOut, summary="A runner fleet and its members")
@gate("fleet-admin")
def get_runner_fleet(request: HttpRequest, fleet_id: uuid.UUID):
    """The fleet, its bounds, its live members and, for its owner, its account list."""
    return fleet_out(_fleet_or_404(request, fleet_id), viewer=request.user)


@router.get("/{fleet_id}/admins", response=list[RunnerAdminOut], summary="Who may look after a runner fleet")
@gate("fleet-admin")
def list_runner_fleet_admins(request: HttpRequest, fleet_id: uuid.UUID):
    """The people and agents its owner made admins. The owner is not among them."""
    return [_admin_out(a) for a in fleet_admins.admins_of(_fleet_or_404(request, fleet_id))]


@router.post("/{fleet_id}/admins", response=RunnerAdminOut, summary="Make someone an admin of a runner fleet")
@gate("self", setting=True)  # its owner only: an admin cannot make another
def grant_runner_fleet_admin(request: HttpRequest, fleet_id: uuid.UUID, payload: RunnerAdminIn):
    """They (a person, or an agent by its login's address) read the fleet, its machines, why
    each was added or removed, and may replace one. They cannot change its size, its keys or
    its admins, and read no session through it. They must be a member of the fleet's workspace."""
    fleet = _own_fleet_or_404(request, fleet_id)
    user = User.objects.filter(email__iexact=payload.email.strip()).first()
    if user is None:
        raise HttpError(404, f"no account with email {payload.email!r}")
    try:
        return _admin_out(fleet_admins.grant(fleet, user, by=request.user))
    except fleet_admins.GrantRefused as exc:
        raise HttpError(422, str(exc)) from exc


@router.delete("/{fleet_id}/admins/{user_id}", response={204: None}, summary="Remove an admin of a runner fleet")
@gate("self", setting=True)  # its owner only
def revoke_runner_fleet_admin(request: HttpRequest, fleet_id: uuid.UUID, user_id: int):
    if not fleet_admins.revoke(_own_fleet_or_404(request, fleet_id), user_id):
        raise HttpError(404, "no such admin of this fleet")
    return Status(204, None)


def _admin_out(a) -> dict:
    return {"user_id": a.user_id, "email": a.user.email, "created_at": a.created_at,
            "granted_by_email": a.granted_by.email if a.granted_by_id else ""}


@router.post("/{fleet_id}/trees", response={201: RunnerFleetTreeOut},
             summary="Offer a runner fleet to another workspace tree (approved by an admin of that tree)")
# the fleet's owner (else 404), with agent.work in the tree's workspace and at its root
# (they hold root on every member); asking is a request — an admin of the tree approves it
@gate("self", "agent.work", kind="request")
def request_runner_fleet_tree(request: HttpRequest, fleet_id: uuid.UUID, payload: RunnerFleetTreeIn):
    """Every member of the fleet will also run a runner for `workspace`'s tree, once an
    admin of that tree's root approves it at `approve_url` with a passkey. You need to
    be able to run work at the tree's root. `ecdh_public_jwk` is the tree's own KMS
    key, never one the fleet ever used for itself or another tree.
    Asking again before approval replaces the key; an approved tree is returned as is."""
    fleet = _own_fleet_or_404(request, fleet_id)
    slug = _may_invite_into(request, payload.workspace)
    try:
        tree = fleets.request_tree(fleet, user=request.user, workspace=slug, ecdh_public_jwk=payload.ecdh_public_jwk,
                                   rsa_public_jwk=payload.rsa_public_jwk)
    except (fleets.FleetRefused, device_keys.KeyError_, fleet_rsa.RsaRefused) as exc:
        raise HttpError(422, str(exc)) from exc
    activity.emit(activity.RUNNER_INVITED, workspace=slug, actor=request.user, surface="runner",
                  ref=str(tree.pk), meta={"name": fleet.name, "fleet": fleet.name, "tree": slug})
    tree = RunnerFleetTree.objects.select_related("fleet__owner", "owner", "account_list").get(pk=tree.pk)
    return Status(201, fleet_tree_out(tree))


@router.post("/{fleet_id}/rsa-key", response=RunnerFleetOut,
             summary="Record the RSA key a fleet's stack made (waits for approval)")
# the fleet's owner (else 404), as `fleet.sh up` with their token; asking: the key waits
# for the approval of whoever approves those machines (`…/rsa-key/approve`)
@gate("self", kind="request")
def add_runner_fleet_rsa_key(request: HttpRequest, fleet_id: uuid.UUID, payload: RunnerFleetRsaKeyIn):
    """The fleet's (or, with `workspace`, one tree's) KMS RSA-4096 key, beside its ECDH key,
    as `fleet.sh up` read it from KMS. The same key again changes nothing. A new one waits
    for one approval — yours for the fleet's own tree, an admin of the tree's root for
    another — and until then the machines go on with their ECDH key."""
    fleet = _own_fleet_or_404(request, fleet_id)
    holder = fleet
    if payload.workspace:
        holder = fleet.trees.select_related("fleet__owner").filter(workspace_id=payload.workspace).first()
        if holder is None:
            raise HttpError(404, "fleet tree not found")
    try:
        fleets.add_rsa_key(holder, payload.rsa_public_jwk, user=request.user)
    except fleets.FleetRefused as exc:
        raise HttpError(422, str(exc)) from exc
    return fleet_out(_own_fleet_or_404(request, fleet_id))


@router.post("/{fleet_id}/rsa-key/approve", response=RunnerFleetOut,
             summary="Approve the RSA key your fleet added (browser session + passkey step-up)")
# its owner only (else 404), from a browser behind a fresh passkey, as approving the fleet
@gate("self", setting=True, step_up=True)
def approve_runner_fleet_rsa_key(request: HttpRequest, fleet_id: uuid.UUID):
    """The fleet's machines may receive vault keys wrapped to the RSA-4096 key its stack
    made beside its ECDH key (compare `rsa_fingerprint` with `fleet.sh`'s first). Every
    member carries it from now on; approving twice is a no-op."""
    fleet = _own_fleet_or_404(request, fleet_id)
    stepup.require_recent_step_up(request)
    try:
        fleets.approve_rsa_key(fleet, request.user)
    except fleets.FleetRefused as exc:
        raise HttpError(409, str(exc)) from exc
    return fleet_out(_own_fleet_or_404(request, fleet_id))


@router.put("/{fleet_id}/size", response=RunnerFleetOut, summary="Set the bounds a fleet scales between")
# its owner only
@gate("self", setting=True)
def set_runner_fleet_size(request: HttpRequest, fleet_id: uuid.UUID, payload: RunnerFleetSizeIn):
    """`min_members` stay in service however quiet it is (at least one: inbox
    polling and scheduled work need a box); the scaler never runs more than
    `max_members`. Takes effect on the scaler's next tick."""
    fleet = _own_fleet_or_404(request, fleet_id)
    if payload.min_members > payload.max_members:
        raise HttpError(422, "min_members must not be more than max_members")
    before = {"min_members": fleet.min_members, "max_members": fleet.max_members}
    after = {"min_members": payload.min_members, "max_members": payload.max_members}
    if before != after:
        fleet.min_members, fleet.max_members = payload.min_members, payload.max_members
        fleet.save(update_fields=["min_members", "max_members", "updated_at"])
    events_audit.note_change(scope=f"runner-fleet:{fleet.name}", before=before, after=after,
                             workspace=fleet.workspace)
    return fleet_out(fleet)


@router.put("/{fleet_id}/rotation", response=RunnerFleetOut, summary="Set when a fleet replaces its machines")
# its owner or one of its admins
@gate("self", setting=True)
def set_runner_fleet_rotation(request: HttpRequest, fleet_id: uuid.UUID, payload: RunnerFleetRotationIn):
    """A machine in service for `rotate_after_hours` is replaced: a clean one is started,
    the old one's sessions move to it, and the old one is deleted with its disk, one
    machine at a time. Null turns that off. `drain_minutes` is how long running work
    gets, on any machine being emptied, before it is stopped and carried on where it
    lands (0: no limit). The fleet's owner and its admins may set it."""
    fleet = _fleet_or_404(request, fleet_id)
    before = {"rotate_after_hours": fleet.rotate_after_hours, "drain_minutes": fleet.drain_minutes}
    after = {"rotate_after_hours": payload.rotate_after_hours, "drain_minutes": payload.drain_minutes}
    if before != after:
        fleet.rotate_after_hours, fleet.drain_minutes = payload.rotate_after_hours, payload.drain_minutes
        fleet.save(update_fields=["rotate_after_hours", "drain_minutes", "updated_at"])
    events_audit.note_change(scope=f"runner-fleet:{fleet.name}", before=before, after=after,
                             workspace=fleet.workspace)
    return fleet_out(fleet, viewer=request.user)


@router.put("/{fleet_id}/box-features", response=RunnerFleetOut,
            summary="Switch the shared toolchain or turn users on or off for a fleet's machines")
# its owner only
@gate("self", setting=True)
def set_runner_fleet_box_features(request: HttpRequest, fleet_id: uuid.UUID, payload: RunnerBoxFeaturesIn):
    """What `PUT /runners/{id}/box-features` switches on for one runner, for every runner of the
    fleet's own tree: a machine that joins later comes up with it. A runner with a setting of its
    own keeps that one, and with nothing set anywhere both are on. Each box applies it within a
    minute and checks itself."""
    fleet = _own_fleet_or_404(request, fleet_id)
    before = _save_box_features(fleet, payload)
    events_audit.note_change(scope=f"runner-fleet:{fleet.name}", before={"box_features": before},
                             after={"box_features": fleet.box_features}, workspace=fleet.workspace)
    return fleet_out(fleet)


@router.get("/{fleet_id}/machines", response=list[RunnerFleetMachineOut], summary="A runner fleet's machines")
@gate("fleet-admin")
def list_runner_fleet_machines(request: HttpRequest, fleet_id: uuid.UUID):
    """Each machine that has joined, longest in service first, then the spares: its age,
    its disk, and how many open sessions each tree's runner on it holds. One AWS is
    still starting is not here until it joins."""
    return fleet_replacements.machines_out(_fleet_or_404(request, fleet_id))


@router.get("/{fleet_id}/agents", response=list[RunnerFleetAgentOut],
            summary="The agents a runner fleet runs, and whether it can open their secrets")
@gate("self")  # its owner only
def list_runner_fleet_agents(request: HttpRequest, fleet_id: uuid.UUID):
    """Each agent whose work can reach the fleet's runners (its runner list, a runner
    rule, or the workspace runner order), for the organisations whose runners you own
    there. `status`: `ready` — every machine can open its secrets; `waiting` — wrap its
    vault key to `key` (one member) and every machine has it, now and after
    replacements; `needs_person` — someone else in its vault acts first (`detail`)."""
    return fleet_agents.agents_of(_own_fleet_or_404(request, fleet_id), request.user)


def _charter_fleet_or_404(request: HttpRequest, fleet_id: uuid.UUID) -> RunnerFleet:
    """A fleet the caller may see the charters of: its owner, or an admin of the root of a
    tree it serves (who may approve it for that organisation). Anyone else: `_fleet_refusal`."""
    fleet = RunnerFleet.objects.select_related("owner").filter(pk=fleet_id).first()
    if fleet is None:
        raise HttpError(404, "fleet not found")
    if fleet.owner_id == request.user.pk:
        return fleet
    roots = {fleet_charters.tree_root_of(h) for h in fleets._holders(fleet)}
    if request.user.is_active and any(perms.can(request.user, r, perms.RUNNERS_ROUTE) for r in roots):
        return fleet
    raise _fleet_refusal(request, fleet_id, charter=True)


@router.get("/{fleet_id}/charter", response=list[FleetCharterOfferOut],
            summary="What approving a runner fleet for your organisation's vaults signs")
@gate("self", "runners.route")  # the fleet's owner, or an admin of a tree it serves; else 404
def get_runner_fleet_charter(request: HttpRequest, fleet_id: uuid.UUID):
    """For each organisation the fleet serves: the statement an admin signs, the fleet
    key's fingerprint to compare with what `fleet.sh up` printed, and who already approved.
    One approval lets keepers give every vault of the organisation to the fleet's machines,
    agents made later included."""
    return fleet_charters.offers_for(_charter_fleet_or_404(request, fleet_id), request.user)


@router.post("/{fleet_id}/charter", response=list[FleetCharterOfferOut],
             summary="Approve a runner fleet for your organisation's vaults (browser + passkey)")
# an admin (runners.route) of the organisation's root, a person with a vault key, from a
# browser behind a fresh passkey; the signature is made in their browser with their vault
# key and every keeper checks it again. Changes which machines may open the organisation's
# vaults: a lifecycle act recorded as runner.fleet.chartered.
@gate("runners.route", kind="action", step_up=True)
def sign_runner_fleet_charter(request: HttpRequest, fleet_id: uuid.UUID, payload: FleetCharterIn):
    """Store your signature over the statement `GET …/charter` showed (its `issued_at`).
    Signing again replaces your earlier approval of the same key for the same organisation."""
    fleet = _charter_fleet_or_404(request, fleet_id)
    stepup.require_recent_step_up(request)
    holder = fleet_charters.holder_for(fleet, payload.tree)
    if holder is None:
        raise HttpError(404, "fleet tree not found")
    try:
        c = fleet_charters.sign(holder, request.user, issued_at=payload.issued_at, by_jkt=payload.by_jkt,
                                sig=payload.sig)
    except fleet_charters.CharterRefused as exc:
        raise HttpError(exc.status, str(exc)) from exc
    activity.emit(activity.RUNNER_FLEET_CHARTERED, workspace=c.tree_root, actor=request.user, surface="runner",
                  ref=str(c.pk), meta={"fleet": fleet.name, "tree": c.tree_root,
                                       "fingerprint": fleet_charters.fingerprint(c.ecdh_jkt)})
    return fleet_charters.offers_for(fleet, request.user)


@router.post("/{fleet_id}/charter/rsa", response=list[FleetCharterOfferOut],
             summary="Add a runner fleet's RSA key to your approval of it (browser + passkey)")
# As sign_runner_fleet_charter, and the caller's own live approval only: the same person, the
# same fleet, one more key of it. Recorded as runner.fleet.chartered.
@gate("runners.route", kind="action", step_up=True)
def sign_runner_fleet_charter_rsa(request: HttpRequest, fleet_id: uuid.UUID, payload: FleetCharterRsaIn):
    """Store your signature that your approval of this fleet also covers its RSA-4096 key.
    The approval itself is kept as it is. Keepers and approvers' browsers then use the RSA key
    for every agent of the organisation without asking about it."""
    fleet = _charter_fleet_or_404(request, fleet_id)
    stepup.require_recent_step_up(request)
    holder = fleet_charters.holder_for(fleet, payload.tree)
    if holder is None:
        raise HttpError(404, "fleet tree not found")
    try:
        c = fleet_charters.sign_rsa(holder, request.user, rsa_kid=payload.rsa_kid, by_jkt=payload.by_jkt,
                                    sig=payload.sig)
    except fleet_charters.CharterRefused as exc:
        raise HttpError(exc.status, str(exc)) from exc
    activity.emit(activity.RUNNER_FLEET_CHARTERED, workspace=c.tree_root, actor=request.user, surface="runner",
                  ref=str(c.pk), meta={"fleet": fleet.name, "tree": c.tree_root,
                                       "rsa_fingerprint": fleet_charters.fingerprint(c.rsa_kid)})
    return fleet_charters.offers_for(fleet, request.user)


@router.get("/{fleet_id}/charter/vaults", response=list[FleetCharterVaultOut],
            summary="The organisation's vaults an approval of this fleet is written into")
@gate("runners.route")  # an admin of the organisation's root, who may approve the fleet for it
def get_runner_fleet_charter_vaults(request: HttpRequest, fleet_id: uuid.UUID, tree: uuid.UUID | None = None):
    """Every vault of the organisation (agents' and workspace vaults) with a key: whether
    you are its owner or admin and hold a copy of its current key. Approving writes the
    approval into the signed record of each one you can open; the rest are listed so a
    person who can open them does it."""
    fleet = _charter_fleet_or_404(request, fleet_id)
    holder = fleet_charters.holder_for(fleet, tree)
    if holder is None:
        raise HttpError(404, "fleet tree not found")
    root = fleet_charters.tree_root_of(holder)
    if not fleet_charters.may_sign(request.user, root):
        raise HttpError(404, "fleet not found")
    return fleet_charters.vaults_for(request.user, root)


@router.post("/{fleet_id}/charter/withdraw", response=list[FleetCharterOfferOut],
             summary="Withdraw approvals of a runner fleet for an organisation's vaults")
# the signer, the fleet's owner, or an admin of the organisation's root: keepers stop giving
# its vaults to the fleet (runner.fleet.charter_withdrawn)
@gate("self", "runners.route", kind="action")
def withdraw_runner_fleet_charter(request: HttpRequest, fleet_id: uuid.UUID, payload: FleetCharterWithdrawIn):
    """Every live approval of this fleet's key for the organisation you may withdraw: yours,
    or all of them if you own the fleet or administer the organisation. Keepers stop giving
    vaults to the fleet on it, and give every vault of the organisation the fleet holds a
    copy of a fresh key without it."""
    fleet = _charter_fleet_or_404(request, fleet_id)
    holder = fleet_charters.holder_for(fleet, payload.tree)
    if holder is None:
        raise HttpError(404, "fleet tree not found")
    rows = [c for c in fleet_charters.of_holder(holder).select_related("fleet")
            if fleet_charters.may_withdraw(c, request.user)]
    if not rows:
        raise HttpError(404, "no approval of yours to withdraw")
    for c in rows:
        fleet_charters.withdraw(c, by=request.user, why="withdrawn")
        activity.emit(activity.RUNNER_FLEET_CHARTER_WITHDRAWN, workspace=c.tree_root, actor=request.user,
                      surface="runner", ref=str(c.pk), meta={"fleet": fleet.name, "tree": c.tree_root})
    return fleet_charters.offers_for(fleet, request.user)


@router.get("/{fleet_id}/report", response=RunnerFleetReportOut,
            summary="Whether a runner fleet has the right number and size of machines")
@gate("fleet-admin")
def get_runner_fleet_report(request: HttpRequest, fleet_id: uuid.UUID, hours: float = Query(168, gt=0, le=4320)):
    """Over the last `hours` (up to 180 days): how often no machine had room, how often one could
    have been done without, how long turns waited (`late_starts.longest` names the longest waits, to
    a reader who may read that turn's log), what a turn used, every change of size and
    why, and `shapes`: the same work replayed on machines of other sizes (from the machines'
    own minutes, kept 30 days)."""
    fleet = _fleet_or_404(request, fleet_id)
    now = timezone.now()
    return fleet_minutes.report(fleet, now - dt.timedelta(hours=hours), now, reader=request.user)


@router.get("/{fleet_id}/replacements", response=list[RunnerFleetReplacementOut],
            summary="The machines a fleet replaced or removed")
@gate("fleet-admin")
def list_runner_fleet_replacements(request: HttpRequest, fleet_id: uuid.UUID, limit: int = 50):
    """Newest first, the open ones included: why each went, how long its replacement took
    to be ready, what became of its sessions, and every problem it had."""
    fleet = _fleet_or_404(request, fleet_id)
    rows = list(fleet.replacements.select_related("fleet", "asked_by")[:max(1, min(limit, 200))])
    records = fleet_replacements.session_records(rows)
    _name_sessions(request, [s for recs in records.values() for s in recs])
    return [fleet_replacements.out(r, sessions=records[r.pk], viewer=request.user) for r in rows]


def _name_sessions(request: HttpRequest, sessions: list[dict]) -> None:
    """Each session's agent, who started it and its title, for those the asker may read
    (as a runner's leave names them): the fleet's owner empties machines that run other
    people's sessions without reading them. One query."""
    from apps.canopy_sessions import access  # noqa: PLC0415 — canopy_sessions imports harness
    from apps.canopy_sessions.session_names import person_name  # noqa: PLC0415 — same cycle

    readable = {str(s.pk): s for s in access.readable_sessions(request.user)
                .filter(pk__in=list({s["session_id"] for s in sessions}))
                .select_related("agent", "created_by")}
    for rec in sessions:
        if s := readable.get(rec["session_id"]):
            rec["agent"] = s.agent.display_name if s.agent_id else ""
            rec["person"] = person_name(s.created_by) if s.created_by_id else ""
            rec["title"] = s.title or ''


@router.post("/{fleet_id}/machines/{instance_id}/replace", response=RunnerFleetReplacementOut,
             summary="Replace a machine of a runner fleet now")
# queues a lifecycle act the scaler carries out (runner.fleet.replaced when done)
@gate("fleet-admin", kind="action")
def replace_runner_fleet_machine(request: HttpRequest, fleet_id: uuid.UUID, instance_id: str):
    """Start a clean machine, move this one's sessions to it, then delete this one with its
    disk. One machine is replaced at a time, so it may wait for another. Nothing is
    deleted while work is still on it; asking again for a machine being emptied tries
    again what could not move. 422 for a spare, which has never done work."""
    fleet = _fleet_or_404(request, fleet_id)
    try:
        return fleet_replacements.out(fleet_replacements.ask(fleet, instance_id, request.user), viewer=request.user)
    except fleet_replacements.ReplacementRefused as exc:
        raise HttpError(422, str(exc)) from exc


@router.post("/{fleet_id}/replacements/{replacement_id}/cancel", response=RunnerFleetReplacementOut,
             summary="Stop replacing a machine")
# the machine takes work again
@gate("fleet-admin", kind="action")
def cancel_runner_fleet_replacement(request: HttpRequest, fleet_id: uuid.UUID, replacement_id: uuid.UUID):
    """Keep this machine: it takes work again. Sessions that already moved stay where they
    are, and a run that was stopped to move its session carries on here. A machine kept
    this way is left alone for as long as the fleet's age. 409 once it is empty and being
    deleted; ending one that has ended changes nothing."""
    fleet = _fleet_or_404(request, fleet_id)
    row = RunnerFleetReplacement.objects.select_related("fleet", "asked_by").filter(pk=replacement_id, fleet=fleet).first()
    if row is None:
        raise HttpError(404, "replacement not found")
    try:
        return fleet_replacements.out(fleet_replacements.cancel(row), viewer=request.user)
    except fleet_replacements.ReplacementRefused as exc:
        raise HttpError(409, str(exc)) from exc


@router.post("/{fleet_id}/retire", response={200: RunnerFleetOut, **refusals(409)}, summary="Retire a runner fleet")
# its owner only; ends the fleet (no more joins, no more scaling) — a lifecycle act,
# not a setting a person tunes
@gate("self", kind="action")
def retire_runner_fleet(request: HttpRequest, fleet_id: uuid.UUID, accept_loss: bool = False):
    """No instance joins any more and canopy-web stops sizing its group. Members
    already running keep their work until their instances go (`fleet.sh down`
    sets the group to zero); each is retired then, and its chats move.

    409 `sole_holder`, changing nothing, while the fleet's machines alone can open a vault
    value or a lent token: `holdings` names them. `accept_loss=true` retires it anyway."""
    fleet = _own_fleet_or_404(request, fleet_id)
    # `members` is every tree's; a tree goes with its fleet.
    holders = [fleet, *fleet.trees.filter(status=RunnerFleetTree.ACTIVE)]
    lost = sole_holdings.refuse_loss(request.user, f"fleet {fleet.name}", _live_members(fleet), holders,
                                     accept_loss=accept_loss)
    fleets.retire(fleet)
    sole_holdings.record(lost, f"fleet {fleet.name}", by=request.user.email)
    fleet.refresh_from_db()
    return fleet_out(fleet)
