"""Moving an agent to another workspace — with its history.

`Agent.workspace` is one pointer, but an agent's history lives in many tables,
and several of them carry their OWN `workspace` FK: chat sessions, capability
grants and leases, agent-scoped admission and retention rules, origin issues,
and (in the mail app) threads, messages and routes. Changing the pointer alone
left all of that in the old tenant, where it was invisible from the new one or
404'd through the by-slug gates. A move is therefore one operation, `move()`,
that re-homes every agent-scoped row in ONE transaction or changes nothing.

**One code path for the dry run and the move.** Every table is handled by a
participant that both COUNTS and (when applying) WRITES, so what a dry run says
is what the move does — they cannot drift, because there is no second
implementation to drift.

**Participants are a registry** because some of the tables belong to product
apps (`mail`) and this module is framework tier: it may not import them. A
product app registers its participant from its `AppConfig.ready()`
(`apps/mail/apps.py`), exactly as the timeline registry lets product sources in.

What does NOT move, deliberately, and is reported as `left_behind`:
- **People records** (`contacts.PersonFact` the agent asserted, `Contact`) are
  the workspace's knowledge about people, not the agent's history. Copying them
  would put a person's facts in a tenant they never told anything; moving them
  would strip the old tenant of what it knows. They stay.
- **A person's grants** (`contacts.PersonGrant`) reach one workspace's entries,
  by the person's own act (HCP 4.1.6). Re-pointing one at a different
  workspace is a grant nobody gave, so they stay and stop applying (lookups key
  on `agent.workspace`); the person grants again in the new tenant.
- **Audit** (`events.Event`, `SettingChange`) stays where it happened.

What REFUSES the move: a project of ANOTHER workspace the agent leads (an org's
agent leading a division's project). It stays there, and its lead agent must be
in its workspace or one above it, so the move waits until each one is handed on.
A project it only WORKS on (a member agent) does not refuse the move: the ones it
could no longer join from its new home (not its own side of the tree, not shared
with it) are dropped and reported in `stops_working`, as a task it can no longer
hold is.

Tasks and projects are the workspace's, so they move only as the agent's board
did: the projects it leads there (with their tasks) and its own loose tasks,
re-homed under new keys (`_work`). What follows the agent with no write at all —
skills, schedules, runner assignments, turns (whose tenancy derives from
`agent.workspace`), session messages — is still COUNTED, so the dry run shows
the whole of what moves.
"""
from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from typing import Callable

from django.db import IntegrityError, transaction

from apps.admission.models import AdmissionRule
from apps.agents import services, work
from apps.agents.services import runner_may_hold_agent, stewarded_workspace_projects
from apps.canopy_sessions import filing
from apps.canopy_sessions.models import Message, Session
from apps.capabilities.models import CapabilityGrant, CapabilityLease
from apps.contacts.models import PersonFact, PersonGrant
from apps.events import services as events
from apps.harness import routing
from apps.harness.models import AgentSchedule, RunnerAssignment, Turn
from apps.issues.models import OriginIssue
from apps.retention.models import RetentionRule
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from . import roles, specialty_sharing
from .agent_login import follow_agent
from .models import (
    Agent,
    AgentAdmin,
    AgentGrant,
    AgentProject,
    AgentSkill,
    AgentTask,
    SpecialtyAdoption,
    SpecialtyGrant,
    Vault,
    VaultAttachment,
    VaultLink,
    VaultMember,
)

logger = logging.getLogger(__name__)


class MoveError(Exception):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


@dataclass
class Plan:
    """What a move carries, leaves, and breaks. Filled by the participants."""

    agent: object
    source: Workspace
    dest: Workspace
    by: object
    #: [{"table", "rows", "how"}] — every agent-scoped table, moved or following.
    tables: list[dict] = field(default_factory=list)
    #: [{"table", "rows", "why"}] — rows deliberately left in the source.
    left_behind: list[dict] = field(default_factory=list)
    #: [{"kind", "detail"}] — what will stop working, or change, after the move.
    stops_working: list[dict] = field(default_factory=list)

    def moves(self, table: str, rows: int, how: str) -> None:
        self.tables.append({"table": table, "rows": rows, "how": how})

    def leaves(self, table: str, rows: int, why: str) -> None:
        if rows:
            self.left_behind.append({"table": table, "rows": rows, "why": why})

    def breaks(self, kind: str, detail: str) -> None:
        self.stops_working.append({"kind": kind, "detail": detail})

    @property
    def counts(self) -> dict[str, int]:
        return {t["table"]: t["rows"] for t in self.tables}

    def as_dict(self, *, dry_run: bool) -> dict:
        return {
            "agent": self.agent.slug,
            "source": self.source.slug,
            "destination": self.dest.slug,
            "dry_run": dry_run,
            "moved": not dry_run,
            "tables": self.tables,
            "left_behind": self.left_behind,
            "stops_working": self.stops_working,
        }


#: (plan, apply) -> None. Counts into `plan`; when `apply`, also writes.
Participant = Callable[[Plan, bool], None]
_PARTICIPANTS: list[Participant] = []


def register(participant: Participant) -> Participant:
    """Add a table-owner's participant. Idempotent (an app's ready() may rerun)."""
    if participant not in _PARTICIPANTS:
        _PARTICIPANTS.append(participant)
    return participant


# ---- the gate ----------------------------------------------------------------

def check(agent, dest_slug: str, *, by) -> Workspace:
    """The destination, after the move gate — or a MoveError naming why not.

    Same gate the upsert's move has always had: the agent's admin where it is
    (moving re-decides every gate that hangs off its tenant, so an editor must
    not be able to carry an agent into a workspace they own), and editor or
    above in the destination. A missing destination and one the caller is not
    in answer the same 404, so this is no oracle over workspace names."""
    dest = Workspace.objects.filter(slug=(dest_slug or "").strip()).first()
    if dest is None or not wsvc.is_member(by, dest.slug):
        raise MoveError(f"workspace '{dest_slug}' not found", status=404)
    if not agent.is_admin(by):
        raise MoveError("moving an agent requires being its owner or one of its admins", status=403)
    if not perms.can(by, dest, perms.AGENT_WORK):
        raise MoveError("moving an agent requires the editor role or above in the destination "
                        "workspace", status=403)
    if dest.slug == agent.workspace_id:
        raise MoveError(f"{agent.slug} is already in '{dest.slug}'", status=422)

    stewarded = stewarded_workspace_projects(agent)
    if stewarded:
        # A workspace project stays in its workspace; its steward must be there too.
        raise MoveError(f"{agent.slug} leads project(s) {', '.join(stewarded)} of another workspace, "
                        f"which stay there; give each another lead agent first", status=409)
    # A project it leads moves with it, and a personal one only reaches its lead while
    # its lead is a member where it lives (`services.promote_project` refuses the rest).
    stranded = [p.address for p in AgentProject.objects.filter(agent=agent, workspace_id=agent.workspace_id,
                                                               visibility=AgentProject.PERSONAL)
                .select_related("owner_user") if not (p.owner_user_id and wsvc.is_member(p.owner_user, dest.slug))]
    if stranded:
        raise MoveError(f"{agent.slug} leads personal project(s) {', '.join(stranded)} whose lead is not a member "
                        f"of '{dest.slug}'; give each another lead agent first", status=409)
    return dest


# ---- the operation -----------------------------------------------------------

def plan(agent, dest: Workspace, *, by) -> Plan:
    """The dry run: what `move` would do, computed by the same participants."""
    p = Plan(agent=agent, source=agent.workspace, dest=dest, by=by)
    for participant in _PARTICIPANTS:
        participant(p, False)
    return p


def move(agent, dest: Workspace, *, by) -> Plan:
    """Re-home `agent` and every agent-scoped row in `dest`, atomically.

    Returns the plan it carried out. Raises MoveError (409) if a row cannot be
    re-homed — a unique constraint in the destination — and then nothing moved.
    Writes one `events.Event` in BOTH workspaces naming who moved what."""

    try:
        with transaction.atomic():
            locked = Agent.objects.select_for_update(of=("self",)).select_related("workspace").get(pk=agent.pk)
            if locked.workspace_id == dest.slug:
                raise MoveError(f"{agent.slug} is already in '{dest.slug}'", status=422)
            p = Plan(agent=locked, source=locked.workspace, dest=dest, by=by)
            for participant in _PARTICIPANTS:
                participant(p, True)
            locked.workspace = dest
            locked.save(update_fields=["workspace"])
            _record(p)
    except IntegrityError as exc:
        raise MoveError(f"cannot move {agent.slug}: a row would collide with one already in "
                        f"'{dest.slug}' ({exc}); nothing was moved", status=409) from None
    agent.workspace = dest
    agent.workspace_id = dest.slug
    logger.info("agent %s moved %s -> %s by user %s", agent.slug, p.source.slug, dest.slug,
                getattr(by, "pk", None))
    return p


def _record(p: Plan) -> None:
    """One audit event in each workspace: who moved what, with the counts."""

    who = getattr(p.by, "email", "") or "someone"
    payload = {"agent": p.agent.slug, "source": p.source.slug, "destination": p.dest.slug, "by": who,
               "counts": p.counts, "left_behind": p.left_behind,
               "stops_working": p.stops_working}
    for ws, kind, summary in (
        (p.source, "agent.moved_out", f"{who} moved agent {p.agent.slug} from here to '{p.dest.slug}'"),
        (p.dest, "agent.moved_in", f"{who} moved agent {p.agent.slug} here from '{p.source.slug}'"),
    ):
        events.record([{"source": "agents.move", "kind": kind, "level": "info",
                        "summary": summary[:500], "payload": payload}], workspace=ws)


# ---- participants (framework tables) ------------------------------------------
# Each counts its rows into the plan and, when `apply`, writes them. Order is the
# order the dry run lists them in.

def _rehome(qs, dest, apply: bool) -> int:
    """Rows in `qs` not already in `dest`; re-homed when applying."""
    qs = qs.exclude(workspace_id=dest.slug)
    return qs.update(workspace=dest) if apply else qs.count()


@register
def _turns(p: Plan, apply: bool) -> None:

    turns = Turn.objects.filter(agent=p.agent)
    total = turns.count()
    # An agent turn derives its tenant from agent.workspace; a few older rows
    # carry their own FK as well, and those are rewritten so nothing disagrees.
    own = _rehome(turns.filter(workspace__isnull=False), p.dest, apply)
    p.moves("harness.Turn", total, "follows the agent" + (f"; {own} carrying their own "
                                                           "workspace rewritten" if own else ""))
    live = turns.filter(status__in=[Turn.CLAIMED, Turn.RUNNING, Turn.NEEDS_HUMAN]).count()
    if live:
        p.breaks("turns_in_flight", f"{live} turn(s) are running or waiting on a human now; they "
                                    f"finish, and read as '{p.dest.slug}' from the move on")


@register
def _sessions(p: Plan, apply: bool) -> None:

    sessions = Session.objects.filter(agent=p.agent)
    moved, dropped = filing.rehome_agent_sessions(sessions, p.dest, apply=apply)
    p.moves("canopy_sessions.Session", moved, "re-homed")
    p.moves("canopy_sessions.Message", Message.objects.filter(session__agent=p.agent).count(),
            "follows its session")
    if dropped:
        p.breaks("chat_participants",
                 f"{dropped} chat participant(s) are not members of '{p.dest.slug}' and lose "
                 "access to those chats (a chat is readable only inside its workspace)")


@register
def _capabilities(p: Plan, apply: bool) -> None:

    p.moves("capabilities.CapabilityGrant",
            _rehome(CapabilityGrant.objects.filter(agent=p.agent), p.dest, apply), "re-homed")
    p.moves("capabilities.CapabilityLease",
            _rehome(CapabilityLease.objects.filter(agent=p.agent), p.dest, apply), "re-homed")


@register
def _policy(p: Plan, apply: bool) -> None:

    p.moves("admission.AdmissionRule",
            _rehome(AdmissionRule.objects.filter(agent=p.agent), p.dest, apply),
            "re-homed (rules scoped to this agent)")
    p.moves("retention.RetentionRule",
            _rehome(RetentionRule.objects.filter(agent=p.agent), p.dest, apply),
            "re-homed (rules scoped to this agent)")
    # Workspace-wide rules are the TENANT's, so they do not travel; the agent
    # leaves one set and comes under another, which an owner should see.
    src = AdmissionRule.objects.filter(workspace=p.source, agent__isnull=True).count()
    dst = AdmissionRule.objects.filter(workspace=p.dest, agent__isnull=True).count()
    if src or dst:
        p.breaks("admission_rules",
                 f"{src} workspace-wide admission rule(s) in '{p.source.slug}' stop applying to "
                 f"{p.agent.slug}; {dst} in '{p.dest.slug}' start applying")


@register
def _origin_issues(p: Plan, apply: bool) -> None:

    p.moves("issues.OriginIssue",
            _rehome(OriginIssue.objects.filter(agent=p.agent.slug), p.dest, apply), "re-homed")


@register
def _vault(p: Plan, apply: bool) -> None:
    """The agent's own vault lives in its workspace and goes with it; its links
    follow the vault. A person added by name who is not in the destination keeps
    the row but can no longer reach the vault there (`vault_members.add_member`
    asks for workspace membership only when adding)."""

    p.moves("agents.Vault", _rehome(Vault.objects.filter(agent=p.agent), p.dest, apply),
            "re-homed (the agent's own vault)")
    p.moves("agents.VaultLink", VaultLink.objects.filter(vault__agent=p.agent).count(), "follows its vault")
    direct = VaultMember.objects.filter(vault__agent=p.agent).select_related("user")
    outside = [m.user.email for m in direct if wsvc.membership(m.user, p.dest) is None]
    if outside:
        p.breaks("vault_members", f"{len(outside)} person(s) added to {p.agent.slug}'s vault by name are not "
                                  f"members of '{p.dest.slug}' and cannot reach it there: {', '.join(outside)}")


@register
def _vault_attachments(p: Plan, apply: bool) -> None:
    """Workspace vaults attached to this agent serve it only inside their own tree: an
    attachment whose vault's tree does not hold the destination is dropped. One attached to
    a project it works on is reported the same way (it stops by itself)."""

    rows = list(VaultAttachment.objects.filter(agent=p.agent).select_related("vault"))
    gone = [a for a in rows
            if p.dest.slug not in {a.vault.workspace_id} | wsvc.descendant_slugs({a.vault.workspace_id})]
    p.moves("agents.VaultAttachment", len(rows) - len(gone), "follows the agent")
    if gone:
        p.breaks("workspace_vaults", f"{len(gone)} workspace vault(s) stop serving {p.agent.slug}: "
                                     + ", ".join(f"{a.vault.workspace_id}/{a.vault.name}" for a in gone))
        if apply:
            VaultAttachment.objects.filter(pk__in=[a.pk for a in gone]).delete()
    # A vault attached to a project it works on serves it while it is a member and in the
    # vault's tree. Nothing is stored for it, so there is nothing to delete: it simply stops.
    through = [a for a in (VaultAttachment.objects.filter(project__member_agents=p.agent)
                           .select_related("vault", "project"))
               if p.dest.slug not in {a.vault.workspace_id} | wsvc.descendant_slugs({a.vault.workspace_id})]
    if through:
        p.breaks("workspace_vaults_through_projects",
                 f"{len(through)} workspace vault(s) stop serving {p.agent.slug} through the project(s) it works on: "
                 + ", ".join(f"{a.vault.workspace_id}/{a.vault.name} (via {a.project.address})" for a in through))


@register
def _work(p: Plan, apply: bool) -> None:
    """Tasks and projects are the workspace's, so they move only as the agent's
    board did: the projects it leads in its old workspace (with every task in
    them), and its own tasks there in no project. A task it is assigned in a
    project that stays is unassigned when the agent could no longer work there."""

    source, agent = p.source.slug, p.agent
    projects = list(AgentProject.objects.filter(agent=agent, workspace_id=source))
    loose = AgentTask.objects.filter(services.agent_tasks_q(agent), workspace_id=source, project__isnull=True)
    p.moves("agents.AgentProject", len(projects), "re-homed: the projects it leads, with their tasks")
    p.moves("agents.AgentTask", loose.count() + sum(pr.tasks.count() for pr in projects),
            "re-homed under new keys (their old keys still find them)")
    staying = (AgentTask.objects.filter(agent=agent, workspace_id=source, project__isnull=False)
               .exclude(project__in=projects))
    # A task it keeps is one in a project it can still join from the new home
    # (its own side of the tree, or a workspace the project is shared with).
    after = _as_moved(agent, p.dest)
    cannot = [pr for pr in AgentProject.objects.filter(pk__in=staying.values("project_id"))
              if not services.may_join_workspace_project(after, pr)]
    staying = staying.filter(project__in=cannot)
    if staying.exists():
        p.breaks("tasks_unassigned", f"{staying.count()} task(s) it is assigned in projects that stay in "
                                     f"'{source}' are unassigned: it can no longer work there")
    if not apply:
        return
    for project in projects:
        services.promote_project(project, project.handle if not AgentProject.objects.filter(
            workspace_id=p.dest.slug, handle=project.handle).exists() else services.free_handle(
            p.dest.slug, project.name), p.dest.slug)
    for task in loose:
        work.rehome(task, p.dest.slug)
    staying.update(agent=None)


def _as_moved(agent, dest):
    """A copy of `agent` as it will be once in `dest`, for asking what it may do there."""
    after = copy.copy(agent)
    after.workspace, after.workspace_id = dest, dest.slug
    return after


@register
def _project_memberships(p: Plan, apply: bool) -> None:
    """Projects it WORKS on (never leads: those block the move or move with it) that it
    could no longer join from the new home are dropped, and reported, rather than left
    as a membership the rules no longer allow. Same as a task it can no longer hold
    (`_work`) and a vault attachment (`_vault_attachments`): the move goes ahead and
    says what stopped working. A project shared with the new home keeps it."""

    agent = p.agent
    after = _as_moved(agent, p.dest)
    gone = [pr for pr in (AgentProject.objects.filter(member_agents=agent).exclude(agent=agent)
                          .select_related("workspace", "agent"))
            if not services.may_join_workspace_project(after, pr)]
    if gone:
        p.breaks("project_memberships",
                 f"{agent.slug} stops working on {len(gone)} project(s) it cannot join from "
                 f"'{p.dest.slug}': " + ", ".join(pr.address for pr in gone))
        if apply:
            for pr in gone:
                pr.member_agents.remove(agent)


@register
def _specialty_adoptions(p: Plan, apply: bool) -> None:
    """Specialties it works from by use given to a workspace (`SpecialtyGrant`) that does not
    reach the new home stop, and are reported. Use given to the agent itself follows it."""
    after = _as_moved(p.agent, p.dest)
    gone = [a for a in SpecialtyAdoption.objects.filter(agent=p.agent).select_related("grant__project")
            if not specialty_sharing.covers(a.grant, after)]
    if gone:
        p.breaks("specialty_adoptions", f"{p.agent.slug} stops working from {len(gone)} specialty(ies) given to "
                 f"'{p.source.slug}': " + ", ".join(a.grant.project.address for a in gone))
        if apply:
            for a in gone:
                a.delete()


@register
def _follows(p: Plan, apply: bool) -> None:
    """Agent-keyed tables with no workspace FK: they move by moving the agent."""

    for model in (AgentSkill, AgentSchedule, RunnerAssignment, SpecialtyGrant):
        p.moves(model._meta.label, model.objects.filter(agent=p.agent).count(), "follows the agent")


@register
def _people(p: Plan, apply: bool) -> None:

    p.leaves("contacts.PersonFact",
             PersonFact.objects.filter(asserted_by_agent=p.agent, workspace=p.source).count(),
             "facts about people belong to the workspace that learned them")
    grants = PersonGrant.objects.filter(agent=p.agent, workspace=p.source,
                                        status=PersonGrant.ACTIVE).count()
    p.leaves("contacts.PersonGrant", grants,
             "a person's grant reaches one workspace's entries, by their own act")
    if grants:
        p.breaks("person_grants",
                 f"{grants} active person grant(s) to {p.agent.slug} reach '{p.source.slug}' "
                 f"and stop applying; each person grants again in '{p.dest.slug}'")


def _carry_roles(p: Plan, own, apply: bool) -> None:
    """A line holds its role's ROW. A row defined outside the destination's chain would go on being
    edited by another workspace's admins, so each such line is re-pointed to the destination's role of the
    same key when it allows exactly the same, and otherwise the move is refused (naming the lines)."""
    from . import rolecatalog  # noqa: PLC0415 — the catalog reads agent models

    chain = set(rolecatalog.chain_of(p.dest.slug))
    stranded, repoint = [], []
    for line in own.exclude(role_def__isnull=True).select_related("role_def"):
        if line.role_def.workspace_id in chain:
            continue
        there = rolecatalog.find(p.dest.slug, line.role)
        if there is not None and roles.ROLES.close(there.permissions) == roles.ROLES.close(line.role_def.permissions):
            repoint.append((line, there))
        else:
            stranded.append(line)
    if stranded:
        keys = sorted({ln.role for ln in stranded})
        detail = (f"{len(stranded)} access-list line(s) hold the role(s) {', '.join(keys)}, which '{p.dest.slug}' "
                  "does not have (or has with a different meaning); give the line(s) a role it has first")
        p.breaks("access_list_roles", detail)
        if apply:
            raise MoveError(f"cannot move {p.agent.slug}: {detail}", status=409)
    if apply:
        for line, there in repoint:
            line.role_def = there
            line.save(update_fields=["role_def"])


@register
def _access_list(p: Plan, apply: bool) -> None:
    """The agent's access list. Its own lines are keyed by the agent, so they go with it
    unchanged — but what they NAME does not: a line for "everyone in <source>" names
    people in the old home, and the defaults it inherits are the new workspace's."""

    own = AgentGrant.objects.filter(agent=p.agent)
    p.moves("agents.AgentGrant", own.count(),
            "the agent's own access-list lines stay on the agent; the workspace defaults it "
            "inherits are the destination's from now on")
    _carry_roles(p, own, apply)
    naming_source = own.filter(kind=AgentGrant.WORKSPACE, subject_workspace=p.source).count()
    if naming_source:
        p.breaks("access_list",
                 f"{naming_source} access-list line(s) name everyone in '{p.source.slug}', which is no "
                 f"longer the agent's home; review them on the agent's access list")


@register
def _identity(p: Plan, apply: bool) -> None:
    """Who holds the agent after the move — `Agent.is_admin` is decided in its
    workspace — and the agent's own canopy login."""

    agent, dest = p.agent, p.dest
    if agent.owner_id and not wsvc.is_member(agent.owner, dest.slug):
        p.breaks("owner", f"the agent's owner {agent.owner.email} is not a member of "
                          f"'{dest.slug}' and stops being its admin")
    lost = [a.user.email for a in AgentAdmin.objects.filter(agent=agent).select_related("user")
            if not wsvc.is_member(a.user, dest.slug)]
    if lost:
        p.breaks("admins", f"admin(s) {', '.join(sorted(lost))} are not members of '{dest.slug}' "
                           "and stop being its admins")
    login = agent.user
    if login is not None and not wsvc.is_member(login, dest.slug):
        if perms.can(p.by, dest, perms.MEMBERS_MANAGE):
            # The agent's own login is part of the agent: it joins the new home
            # through the path that made it a member at home (`agent_login`),
            # and only when the mover could add a member there anyway.
            if apply:

                follow_agent(agent, p.by, dest)
            p.moves("workspaces.WorkspaceMembership", 1,
                    f"the agent's own login {login.email} joins '{dest.slug}'")
        else:
            p.breaks("agent_login",
                     f"the agent's own login {login.email} is not a member of '{dest.slug}', "
                     "so its PAT cannot reach the agent there until a workspace admin adds it")


@register
def _runtime(p: Plan, apply: bool) -> None:
    """Runner routing and the shared vault — re-decided by the new tenant. (Slack's part is
    `slack.agent_move`, registered from its `ready()`.)"""

    agent, dest = p.agent, p.dest
    after = copy.copy(agent)
    after.workspace, after.workspace_id = dest, dest.slug
    runners = {a.runner for a in RunnerAssignment.objects.filter(agent=agent).select_related(
        "runner", "runner__owner") if a.runner is not None}
    for r in sorted(runners, key=lambda r: r.name):
        if dest.slug not in routing.runner_tenant_slugs(r):
            p.breaks("runner", f"runner {r.name} does not serve '{dest.slug}' (its owner's "
                               "workspaces it is enrolled in), so it stops taking this agent's turns")
        elif not runner_may_hold_agent(r, after):
            p.breaks("runner", f"runner {r.name}'s owner is not one of {agent.slug}'s admins in "
                               f"'{dest.slug}', so it stops taking this agent's turns")
    if not runners:
        p.breaks("runner_order", f"{agent.slug} has no runner list of its own; it runs on "
                                 f"'{dest.slug}''s default runner order from now on")


def _vault_name(ws) -> str:
    return f"'{ws.slug}'" if ws is not None else "no workspace (the box's built-in default)"
