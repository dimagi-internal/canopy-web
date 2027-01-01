"""Managing canopy learning in a workspace, from its brain page (`/w/<ws>/brain`): "Learning reads" and its learners.

Each route is PINNED (`/api/w/<ws>/brain/…`) and is the workspace's owners' and admins' (`perms.BRAIN_MANAGE`; an
ancestor's owner or admin holds it below, never a sub-workspace's or a sibling's), or a canopy admin's, asked by ONE
rule (`actor.of`): the person as themselves, or an admin agent's own login inside its own running turn whose
accountable person manages there too; never a learning run's own turn, an OAuth, delegated, act-as or caller token,
a runner or a guest. A project target is also its project's admins' (`may_manage_target`). Each is an MCP tool (an
agent reaches canopy through MCP) and each is a setting (`@gate(..., setting=True)`): every change is a
`SettingChange`, from one plumbing, naming the agent, its turn and the person it acted for (`actor.note`).

A learner (`BrainCapability`) is canopy-wide and has a set of operators, each operating where it lives and below
(`registry.placed`). Configuring one here is bounded by where those agents live: a workspace's managers set which
agents of their workspace and below operate it (`operators`; those elsewhere are kept and never shown), and change
what is the learner's everywhere (`enabled`, `entry`, and `scope`, which may only narrow) only when every operator it
has lives here or below (`whole_learner_refusal`), so one organisation never switches another's learning. A canopy
admin registers learners and changes what people agreed to (its class, purposes, audience) through
`/api/brain/capabilities/`. Only a project or system learner: a per-person learner (coaching, memory) and the
built-in project readers are canopy-wide, never a workspace's.

Where a learner runs is its targets (`targets.py`): a workspace's owners and admins (or an ancestor's) aim a learner
at their workspace, one below it or a workspace project there, and take a target away, never above their own
workspace; each target is run by one of the learner's operators placed there or above (named, else the nearest),
its schedule is a normal canopy schedule on that operator, and Run now on the page is that schedule's own Run now."""
from __future__ import annotations

import uuid

from django.contrib.auth import get_user_model
from django.db.models import Max
from django.http import HttpRequest
from ninja import Router, Status

from apps.agents import member_roles, project_members
from apps.agents.models import Agent, AgentProject
from apps.api.auth import session_auth
from apps.api.errors import TYPE_FORBIDDEN, TYPE_NOT_FOUND, TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate
from apps.canopy_sessions import access
from apps.canopy_sessions.models import Session
from apps.events import audit
from apps.events.models import SettingChange
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace, WorkspaceMembership

from . import actor as actor_mod
from . import (
    alerts_removal,
    budget,
    consent,
    eligibility,
    groups,
    learning_reads,
    modes,
    pace,
    participants,
    readers,
    registry,
    runs,
    sources,
    targets,
)
from .api_admin import _cap_out, autonomy_out
from .models import ABOUT_A_PERSON, BrainCapability, BrainRun, BrainRunArtifact, BrainTarget, agrees
from .schemas import (
    BrainAutonomyOut,
    BrainPaceIn,
    BrainRunRereadIn,
    BrainRunRereadOut,
    BrainRunState,
    BrainTargetBudgetIn,
    BrainTargetIn,
    BrainTargetOperatorIn,
    BrainTargetOut,
    BrainWhyOut,
    CapabilityOut,
    ConsentPersonOut,
    LearnerConfigIn,
    LearningOptInIn,
    LearningReadsIn,
    LearningReadsOut,
    OptInPersonOut,
)

router = Router(auth=session_auth, tags=["brain"])

#: How many of the latest changes of "Learning reads" the page shows.
CHANGES_SHOWN = 10
SET_READS_OP = "set_learning_reads"


#: May `user` manage learning at `ws` (`actor.may_manage`): a canopy admin, or an owner or admin there or above.
may_manage = actor_mod.may_manage


def _can(who, ws: str) -> bool:
    """`may_manage` for a user, or for an `Actor` (both its sides)."""
    return who.may_manage(ws) if isinstance(who, actor_mod.Actor) else may_manage(who, ws)


def _project_admin(user, project) -> bool:
    m = project_members.members(project).get(getattr(user, "pk", None))
    return m is not None and member_roles.is_admin(m.role)


def may_manage_target(actor: actor_mod.Actor, ws: str, project=None) -> bool:
    """May `actor` change a target at `ws` (of `project`): it manages learning there, or the target is a project's and
    it is that project's lead or admin; an agent, a member agent of the project whose turn answers to its lead or an
    admin of it."""
    if actor.may_manage(ws):
        return True
    return project is not None and _manages_project(actor, project)


def _manages_project(who, project) -> bool:
    """Is `who` (a person, or an `Actor`) this project's lead or admin, or a member agent of it working for one."""
    if not isinstance(who, actor_mod.Actor):
        return _project_admin(who, project)
    actor = who
    if not actor.is_agent:
        return _project_admin(actor.user, project)
    return (wsvc.is_member(actor.user, project.workspace_id)
            and project.member_agents.filter(pk=actor.agent.pk).exists() and _project_admin(actor.person, project))


def _subtree(ws: str) -> set[str]:
    return {ws} | wsvc.descendant_slugs({ws})


def learner_refusal(user, ws: str, cap: BrainCapability) -> str:
    """Why `user` may not configure `cap` at `ws`, or ""."""
    if cap.slug == readers.PROJECT_READERS:
        return "the project readers are built in: canopy's, never a workspace's to configure"
    if cap.purpose_class in ABOUT_A_PERSON:
        return f"{cap.slug} learns about one person wherever they work: a canopy admin configures it"
    if not _can(user, ws):
        return f"only {ws}'s owners and admins (or an ancestor's) configure its learners"
    return ""


def _canopy_admin(who) -> bool:
    if isinstance(who, actor_mod.Actor):
        return not who.is_agent and bool(getattr(who.person, "is_superuser", False))
    return bool(getattr(who, "is_superuser", False))


def whole_learner_refusal(who, ws: str, cap: BrainCapability) -> str:
    """Why `who` may not change what is `cap`'s everywhere (whether it is on, its entry, its scope) from `ws`, or "":
    every operator it has must live in `ws` or below, else it runs for another workspace too and only a canopy admin
    changes it. Never names an operator of another organisation."""
    if _canopy_admin(who):
        return ""
    if any(a.workspace_id not in _subtree(ws) for a in cap.operators.all()):
        return (f"{cap.slug} also has operators outside {ws}: whether it is on, its entry and its scope are changed "
                "by a canopy admin, or from a workspace all its operators are in")
    return ""


def _pinned(request: HttpRequest) -> str:
    ws = getattr(request, "workspace_slug", None)
    if not ws:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                           detail="name the workspace: call it under /api/w/<workspace>/")
    return ws


def _changes(ws: str) -> list[dict]:
    rows = SettingChange.objects.filter(workspace_id=ws, operation=SET_READS_OP).order_by("-created_at", "-pk")
    out = []
    for r in rows[:CHANGES_SHOWN]:
        note = next((c for c in r.changes or [] if str(c.get("scope", "")).endswith("/learning_reads")), None)
        if note is None:
            continue
        before, after = note.get("before") or {}, note.get("after") or {}
        acting = r.acting or {}
        by = f"{acting['agent']} for {acting.get('for', '')}" if acting.get("agent") else r.actor_email
        out.append({"at": r.created_at, "by": by, "before": before.get("own"), "after": after.get("own"),
                    "was_on": bool(before.get("on")), "now_on": bool(after.get("on"))})
    return out


def reads_out(user, ws: str) -> dict:
    """"Learning reads" at `ws` as the page shows it; its changes only to those who may edit it."""
    eff = learning_reads.effective(ws)
    can = _can(user, ws)
    return {"workspace": ws, "on": eff.on, "own": eff.own, "source": eff.source, "can_edit": can,
            "changes": _changes(ws) if can else []}


def _state(e: learning_reads.Effective) -> dict:
    return {"own": e.own, "on": e.on, "from": e.source}


def _word(v: bool | None) -> str:
    return "inherit" if v is None else ("on" if v else "off")


@router.put("/brain/learning-reads", response={200: LearningReadsOut, **refusals(403, 422)},
            summary="Turn learning reads on or off for a workspace (its owners and admins)")
@gate("brain.manage", setting=True)  # an owner or admin here or above, or a canopy admin; a person or an admin agent
def set_learning_reads(request: HttpRequest, payload: LearningReadsIn) -> dict:
    """Whether learners may read the sessions of the workspace the request is pinned to (`/api/w/<ws>/…`): on, off,
    or null to inherit from the nearest workspace above that sets it (none: off). Its workspaces below inherit it
    unless they set their own. On, a session is still read only when everyone in it agreed. Every change is
    audited and listed on the brain page."""
    actor = actor_mod.of(request)
    ws = _pinned(request)
    if not actor.may_manage(ws):
        raise ProblemError(403, f"Only {ws}'s owners and admins (or an ancestor's) change its learning reads",
                           type_=TYPE_FORBIDDEN)
    workspace = Workspace.objects.get(slug=ws)
    before, after = learning_reads.set_reads(workspace, payload.on, by=actor.user)
    actor_mod.note(request, actor)
    audit.note_change(scope=f"workspace:{ws}/learning_reads", before=_state(before), after=_state(after),
                      workspace=workspace,
                      summary=(f"{actor.label} set learning reads in {ws} from {_word(before.own)} to "
                               f"{_word(after.own)} (in effect: {'on' if after.on else 'off'})"))
    return reads_out(actor, ws)


@router.put("/brain/autonomy/level", response={200: BrainAutonomyOut, **refusals(403, 422)},
            summary="Choose how hard learning works in a workspace (its owners and admins)")
@gate("brain.manage", setting=True)  # an owner or admin here or above, or a canopy admin; a person or an admin agent
def set_autonomy(request: HttpRequest, payload: BrainPaceIn) -> dict:
    """Choose the level learning works at in the workspace the request is pinned to, and below it, for `days` from now;
    after that the level its fixes earn is back, as it is at once with an empty `level`. A level says which findings an
    operator agent works with nobody asked, never how many. At Maximum it works every low-stakes finding that has not
    faded, checking first that the problem is still there, and learners read until they have caught up, whatever their runs and outputs a day (a target's token cap still holds).
    High stakes stay a person's at every level, and learning whose fixes fail more than they hold stays stopped."""
    actor = actor_mod.of(request)
    ws = _pinned(request)
    if not actor.may_manage(ws):
        raise ProblemError(403, f"Only {ws}'s owners and admins (or an ancestor's) choose how hard learning works there",
                           type_=TYPE_FORBIDDEN)
    workspace = Workspace.objects.get(slug=ws)
    before = pace.chosen(ws)
    before = {"level": before.level, "until": before.until.isoformat()} if before else None
    after = pace.choose(workspace, payload.level, days=payload.days, by=actor.user)
    after = {"level": after.level, "until": after.until.isoformat()} if after else None
    actor_mod.note(request, actor)
    audit.note_change(scope=f"workspace:{ws}/brain_pace", before=before, after=after, workspace=workspace,
                      summary=(f"{actor.label} set how hard learning works in {ws} to {payload.level} for {payload.days} days"
                               if payload.level else f"{actor.label} set how hard learning works in {ws} back to what its "
                               "fixes earn"))
    return autonomy_out(request)


@router.patch("/brain/learners/{slug}/", response={200: CapabilityOut, **refusals(403, 404, 422)},
              summary="Enable or configure a learner from a workspace (its owners and admins)")
@gate("brain.manage", setting=True)  # an owner or admin here or above, or a canopy admin; a person or an admin agent
def configure_learner(request: HttpRequest, slug: str, payload: LearnerConfigIn) -> dict:
    """From the workspace the request is pinned to: set which agents of it and below may operate a learner
    (`operators`; operators elsewhere are kept, and one still running a target stays until the target is handed on),
    and enable or disable it, set the plugin command a run starts with, or narrow how much of a session it reads, when
    every operator it has lives here or below. Enabling one that nobody active answers for makes you its accountable
    admin: its targets' schedules act for you (an agent's turn: the person it answers to). What it may learn and who
    sees it (its class, purposes, audience) are a canopy admin's, at its registration."""
    actor = actor_mod.of(request)
    ws = _pinned(request)
    cap = BrainCapability.objects.filter(slug=slug).prefetch_related("operators").first()
    if cap is None:
        raise ProblemError(404, "No such learner", type_=TYPE_NOT_FOUND)
    why = learner_refusal(actor, ws, cap)
    if why:
        raise ProblemError(403, why, type_=TYPE_FORBIDDEN)
    changes = payload.model_dump(exclude_unset=True)
    whole = {k for k in ("enabled", "entry", "scope") if changes.get(k) is not None}
    why = whole_learner_refusal(actor, ws, cap) if whole else ""
    if why:
        raise ProblemError(403, why, type_=TYPE_FORBIDDEN)
    if "operators" in changes:
        here = _subtree(ws)
        names = sorted({n.strip() for n in changes.pop("operators") or [] if n.strip()})
        agents = {a.slug: a for a in Agent.objects.filter(slug__in=names, workspace_id__in=here)}
        missing = [n for n in names if n not in agents]
        if missing:
            raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                               detail=f"no agent {', '.join(missing)} in {ws} or a workspace below it")
        kept = [a for a in cap.operators.all() if a.workspace_id not in here]    # another workspace's: untouched
        changes["operators"] = kept + [agents[n] for n in names]
        why = targets.operator_refusal(cap, changes["operators"])
        if why:
            raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=why)
    changes = {k: v for k, v in changes.items() if v is not None}
    actor_mod.note(request, actor)
    try:
        # A learner nobody answers for becomes the PERSON's: an agent never answers for a learner.
        cap = registry.update(cap, by=actor.person, **changes)
    except registry.RefusedError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    targets.follow(cap)
    return _cap_out(cap, actor.person)


# ---- what a removal could not undo ---------------------------------------------------------------------------

def flags_out(user, ws: str, slugs) -> list[dict]:
    """Flagged artifacts at `ws` and below that `user` (or an `Actor`) sees: in a workspace they manage, or raised to
    them."""
    where = set(slugs) & _subtree(ws)
    if isinstance(user, actor_mod.Actor):
        managed, sup, user = user.managed(where), False, user.user
    else:
        managed = perms.slugs_with(user, perms.BRAIN_MANAGE, within=where)
        sup = bool(getattr(user, "is_superuser", False))
    qs = (BrainRunArtifact.objects.filter(state=BrainRunArtifact.FLAGGED, workspace_id__in=where)
          .select_related("run__capability", "owner").order_by("-changed_at", "-pk"))
    return [{"id": a.pk, "kind": a.kind, "ref": a.ref, "workspace": a.workspace_id, "run": a.run_id,
             "learner": a.run.capability.slug, "owner": getattr(a.owner, "email", "") or "", "reason": a.reason,
             "changed_at": a.changed_at, "acknowledged": a.acknowledged_at is not None}
            for a in qs[:200] if sup or a.workspace_id in managed or a.owner_id == user.pk]


@router.post("/brain/flags/{flag_id}/acknowledge", response={204: None, **refusals(403, 404)},
             summary="Acknowledge something a removal could not undo (its owner or the workspace's managers)")
@gate("brain.manage", "self", kind="action")  # its owner, or a manager of its workspace; a person or an admin agent
def acknowledge_learning_flag(request: HttpRequest, flag_id: int):
    """You have seen what a learning run made that canopy could not take back after a session it came from was
    removed, and decided what to do with it: the alert raised to its owner closes."""
    actor = actor_mod.of(request)
    ws = _pinned(request)
    art = BrainRunArtifact.objects.filter(pk=flag_id, state=BrainRunArtifact.FLAGGED,
                                          workspace_id__in=_subtree(ws)).first()
    if art is None:
        raise ProblemError(404, "No such flag here", type_=TYPE_NOT_FOUND)
    allowed = actor.may_manage(art.workspace_id) if actor.is_agent else alerts_removal.may_acknowledge(actor.user, art)
    if not allowed:
        raise ProblemError(403, "Only its owner or the workspace's managers acknowledge it", type_=TYPE_FORBIDDEN)
    alerts_removal.acknowledge(art, actor.user)
    actor_mod.event(actor, kind="flag.acknowledged", summary=f"acknowledged learning flag {art.pk}",
                    workspace=art.workspace, payload={"flag": art.pk})
    return Status(204, None)


# ---- targets ------------------------------------------------------------------------------------------------

def _visible_targets(ws: str):
    """The targets in `ws` and the workspaces below it."""
    return (BrainTarget.objects.filter(workspace_id__in=_subtree(ws))
            .select_related("capability", "project", "group", "schedule").order_by("capability__slug", "workspace_id", "pk"))


def target_out(t: BrainTarget, *, can_manage: bool, last=None) -> dict:
    s = t.schedule
    return {"budget": budget.out(t), "id": t.pk, "learner": t.capability.slug, "workspace": t.workspace_id,
            "project": t.project.handle if t.project_id else "", "label": targets.label(t),
            "people_only": bool(t.project_id and t.project.learning_people_only),
            "group": t.group.handle if t.group_id else "",
            # What it learns about, beyond its place: an agent by slug; a person only as "person", never named here.
            "about": ("agent" if t.agent_id else "person" if t.person_id else ""),
            "about_agent": t.agent.slug if t.agent_id else "",
            "schedule_id": s.pk, "agent": s.agent.slug, "cron": s.cron, "timezone": s.timezone, "enabled": s.enabled,
            "created_by": getattr(t.created_by, "email", "") or "", "created_at": t.created_at,
            "last_run": ({"id": last.pk, "state": last.state, "created_at": last.created_at} if last else None),
            "can_manage": can_manage}


def targets_out(user, ws: str) -> list[dict]:
    """Every target at `ws` and below, with its schedule and last run; `can_manage` where the viewer manages it."""
    acting = user
    rows = list(_visible_targets(ws).select_related("schedule__agent", "created_by"))
    newest = BrainRun.objects.filter(target__in=rows).values("target_id").annotate(pk=Max("pk")).values("pk")
    last = {r.target_id: r for r in BrainRun.objects.filter(pk__in=newest).only("pk", "target_id", "state", "created_at")}
    where = {t.workspace_id for t in rows}
    if isinstance(user, actor_mod.Actor):
        managed, sup = user.managed(where), False
    else:
        managed = perms.slugs_with(user, perms.BRAIN_MANAGE, within=where)
        sup = bool(getattr(user, "is_superuser", False))
    return [target_out(t, can_manage=sup or t.workspace_id in managed or _manages_subject(acting, t), last=last.get(t.pk)) for t in rows]


def _manages_subject(who, t: BrainTarget) -> bool:
    """Is `who` (a person, or an `Actor`) one of those who manage the project or learning group `t` is aimed at."""
    if t.project_id is not None:
        return _manages_project(who, t.project)
    return t.group_id is not None and manages_group(who, t.group)


def manages_group(who, group) -> bool:
    """Does `who` (a person, or an `Actor`) manage a project in `group`, and read all of it (`groups.readable`)."""
    user = who.user if isinstance(who, actor_mod.Actor) else who
    return (groups.readable(user).filter(pk=group.pk).exists()
            and any(_manages_project(who, p) for p in groups.current(group)))


def may_change_target(actor: actor_mod.Actor, t: BrainTarget) -> bool:
    """May `actor` change, run or take away `t`: it manages learning in its workspace, or what it is aimed at."""
    return actor.may_manage(t.workspace_id) or _manages_subject(actor, t)


def _target_or_404(ws: str, target_id: int) -> BrainTarget:
    t = _visible_targets(ws).filter(pk=target_id).first()
    if t is None:
        raise ProblemError(404, "No such target here", type_=TYPE_NOT_FOUND)
    return t


@router.post("/brain/targets", response={200: BrainTargetOut, **refusals(403, 404, 422)},
             summary="Aim a learner at a workspace or a project (its owners and admins)")
@gate("brain.manage", setting=True)  # a manager of its workspace or above, or the project's (actor.of)
def add_learning_target(request: HttpRequest, payload: BrainTargetIn) -> dict:
    """Aim a learner at the workspace the request is pinned to or one below it (`workspace`, default the pinned one), or
    at a workspace project there (`project`, a handle). Its runs then read only there, on a schedule of their own: a
    normal canopy schedule on the operator that runs it (`operator`: one of the learner's operators living in that
    workspace or above; empty for the nearest one), with `cron` and `timezone` (daily at 06:00 UTC by default), listed
    beside the agent's other schedules, firing as its accountable admin's standing request. A system learner takes a
    workspace or a project, a project learner a project. Refused when no operator of it lives in that workspace or above
    (or several are as near and none is named), nobody answers for it, or it is aimed there already. `group`
    aims it at a learning group instead (`create_learning_group`): its runs read the sessions of every project in it, to
    find what spans them."""
    actor = actor_mod.of(request)
    # Unpinned, the body's `workspace` is where it acts: it is also the MCP tool's routing argument, so the tool
    # reaches this route unpinned. The same rule then holds, with that workspace as the pin.
    if not getattr(request, "workspace_slug", None) and payload.workspace.strip():
        request.workspace_slug = payload.workspace.strip().lower()
    ws = _pinned(request)
    cap = BrainCapability.objects.filter(slug=payload.learner).prefetch_related("operators").first()
    if cap is None:
        raise ProblemError(404, "No such learner", type_=TYPE_NOT_FOUND)
    where = (payload.workspace or ws).strip().lower()
    refused = ProblemError(403, f"Only the owners and admins of {where} (or an ancestor's), or of the project, aim a "
                           f"learner there, from {where} or above", type_=TYPE_FORBIDDEN)
    if where not in _subtree(ws) or not Workspace.objects.filter(slug=where).exists():
        raise refused
    person = _person_aimed_at(actor, cap, where, payload.about_person) if payload.about_person.strip() else None
    if not (payload.project.strip() or payload.group.strip() or person is not None) and not actor.may_manage(where):
        raise refused
    workspace = Workspace.objects.get(slug=where)
    agent = None
    if payload.about_agent.strip():
        agent = Agent.objects.filter(slug=payload.about_agent.strip().lower(), workspace_id__in=_subtree(where)).first()
        if agent is None:
            raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                               detail=f"no agent {payload.about_agent!r} in {where} or below it")
    project = None
    if payload.project.strip():
        project = AgentProject.objects.filter(workspace=workspace, handle=payload.project.strip().lower(),
                                              visibility=AgentProject.WORKSPACE).first()
        if project is None:
            raise (refused if not actor.may_manage(where) else
                   ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                                detail=f"no workspace project {payload.project!r} in {where}"))
        if not may_manage_target(actor, where, project):
            raise refused
    group = None
    if payload.group.strip():
        group = groups.readable(actor.user).filter(workspace=workspace, handle=payload.group.strip().lower()).first()
        if group is None:
            raise (refused if not actor.may_manage(where) else
                   ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                                detail=f"no learning group {payload.group!r} in {where}"))
        if not (actor.may_manage(where) or manages_group(actor, group)):
            raise refused
    try:
        actor_mod.note(request, actor)
        t = targets.add(cap, workspace=workspace, project=project, by=actor.user, operator=payload.operator,
                        answers=actor.person if actor.is_agent else None,
                        cron=payload.cron or targets.DEFAULT_CRON, tz=payload.timezone or targets.DEFAULT_TZ, group=group,
                        agent=agent, person=person)
    except targets.TargetRefusedError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    return target_out(t, can_manage=True)


def _person_aimed_at(actor, cap: BrainCapability, where: str, email: str):
    """The person a learner about one person is aimed at: the person asking, for themselves, or a member of `where` a
    manager there names. Either way they must already agree to the learner's class there (`consent`): a target never
    makes anyone learned from, it only says which consenting person's runs to start. Refused alike when the address is
    no member, so the route does not tell who is one."""
    User = get_user_model()
    person = User.objects.filter(email__iexact=email.strip()).first()
    themselves = person is not None and not actor.is_agent and person.pk == actor.user.pk
    no = ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                      detail=f"{email.strip()} is not a member of {where} who agrees to {cap.purpose_class} learning there")
    if not (themselves or actor.may_manage(where)):
        raise ProblemError(403, f"Only that person, or the owners and admins of {where}, aim a learner at a person",
                           type_=TYPE_FORBIDDEN)
    if person is None:
        raise no
    member = WorkspaceMembership.objects.filter(user=person, workspace_id__in=wsvc.with_ancestors({where})).exists()
    row = consent.live(person)
    agreed = row is not None and agrees(row.classes, cap.purpose_class) and eligibility.covers(row, where)
    if not (member and agreed):
        raise no
    return person


@router.delete("/brain/targets/{target_id}", response={204: None, **refusals(403, 404)},
               summary="Take a learner's target away (its owners and admins)")
@gate("brain.manage", setting=True)  # a manager of its workspace or above, or the project's (actor.of)
def remove_learning_target(request: HttpRequest, target_id: int):
    """The learner stops running there; its schedule goes too. A run still open for it finishes; what was found stays."""
    actor = actor_mod.of(request)
    t = _target_or_404(_pinned(request), target_id)
    if not may_change_target(actor, t):
        raise ProblemError(403, f"Only the owners and admins of {t.workspace_id} (or an ancestor's) change its targets",
                           type_=TYPE_FORBIDDEN)
    actor_mod.note(request, actor)
    audit.note_change(scope=f"brain-target:{t.pk}", before=target_out(t, can_manage=True) | {"created_at": str(
        t.created_at)}, after=None, workspace=t.workspace,
        summary=f"{actor.label} took {t.capability.slug}'s target {targets.label(t)} away")
    targets.remove(t)
    return Status(204, None)


@router.put("/brain/targets/{target_id}/operator", response={200: BrainTargetOut, **refusals(403, 404, 422)},
            summary="Hand a learner's target to another of its operators (its owners and admins)")
@gate("brain.manage", setting=True)  # a manager of its workspace or above, or the project's (actor.of)
def set_target_operator(request: HttpRequest, target_id: int, payload: BrainTargetOperatorIn) -> dict:
    """Which of the learner's operators runs this target: one living in the target's workspace or above. Its schedule
    moves to that agent; a run still open finishes on the one it started with."""
    actor = actor_mod.of(request)
    t = _target_or_404(_pinned(request), target_id)
    if not may_change_target(actor, t):
        raise ProblemError(403, f"Only the owners and admins of {t.workspace_id} (or an ancestor's) change its targets",
                           type_=TYPE_FORBIDDEN)
    before = t.schedule.agent.slug
    try:
        t = targets.set_operator(t, payload.operator)
    except targets.TargetRefusedError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    actor_mod.note(request, actor)
    audit.note_change(scope=f"brain-target:{t.pk}/operator", before={"operator": before},
                      after={"operator": t.schedule.agent.slug}, workspace=t.workspace,
                      summary=f"{actor.label} handed {t.capability.slug}'s target {targets.label(t)} from {before} to "
                              f"{t.schedule.agent.slug}")
    return target_out(t, can_manage=True)


@router.post("/brain/targets/{target_id}/runs", response={200: BrainRunState, **refusals(403, 404, 422)},
             summary="Run a learner's target now (its owners and admins)")
@gate("brain.manage", kind="turn")  # a manager of its workspace or above, or the project's (actor.of)
def run_learning_target(request: HttpRequest, target_id: int) -> dict:
    """The target's schedule's own Run now: one run, now, for this target, answering to the schedule's creator (the
    learner's accountable admin), with you recorded as who pressed it. Refused with the reason when it cannot start
    (learning reads off there, the learner disabled or without an operator or entry, a run still open, nothing new)."""
    actor = actor_mod.of(request)
    t = _target_or_404(_pinned(request), target_id)
    if not may_change_target(actor, t):
        raise ProblemError(403, f"Only the owners and admins of {t.workspace_id} (or an ancestor's) run it",
                           type_=TYPE_FORBIDDEN)
    try:
        run = targets.run_now(t, by=actor.user)
    except targets.TargetRefusedError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    actor_mod.event(actor, kind="target.run_now", summary=f"ran {t.capability.slug}'s target {targets.label(t)} now",
                    workspace=t.workspace, payload={"target": t.pk, "run": run.pk})
    subject = (t.project.handle if t.project_id else t.group.handle if t.group_id else t.agent.slug if t.agent_id
               else "one person" if t.person_id else "system")
    return {"id": run.pk, "learner": t.capability.slug, "purpose": run.purpose, "subject_type": run.subject_type,
            "subject": subject, "scope": run.scope, "state": run.state, "created_at": run.created_at,
            "finished_at": None, "reads": 0, "sessions": [], "hidden": 0}


@router.post("/brain/runs/{run_id}/reread", response={200: BrainRunRereadOut, **refusals(403, 404)},
             summary="Have a run's reads read again (its target's owners and admins)")
@gate("brain.manage", kind="action")  # a manager of its target's workspace or above, or the project's (actor.of)
def reread_run(request: HttpRequest, run_id: int, payload: BrainRunRereadIn) -> dict:
    """When a run was served sessions it never got to read (its answers lost on the way), its reads still count as
    learned and later runs skip those sessions. This marks them not read, so the next run of the same learner reads
    them again, whole. By default every read of the run that none of its outputs cites; `sources` names them instead."""
    actor = actor_mod.of(request)
    ws = _pinned(request)
    run = BrainRun.objects.filter(pk=run_id, target__isnull=False).select_related("target", "capability").first()
    t = _target_or_404(ws, run.target_id) if run is not None else None
    if run is None or t is None:
        raise ProblemError(404, "No such run here", type_=TYPE_NOT_FOUND)
    if not may_change_target(actor, t):
        raise ProblemError(403, f"Only the owners and admins of {t.workspace_id} (or an ancestor's) have it read again",
                           type_=TYPE_FORBIDDEN)
    actor_mod.note(request, actor)
    n = runs.reread(run, sources=payload.sources)
    actor_mod.event(actor, kind="brain.run_reread", summary=f"had {n} reads of {run.capability.slug}'s run {run.pk} "
                    "read again", workspace=t.workspace, payload={"run": run.pk, "unread": n,
                                                                    "sources": payload.sources})
    return {"run": run.pk, "unread": n}


@router.patch("/brain/targets/{target_id}/budget", response={200: BrainTargetOut, **refusals(403, 404, 422)},
              summary="Change a target's budget (its owners and admins)")
@gate("brain.manage", setting=True)  # a manager of its workspace or above, or the project's (actor.of)
def set_target_budget(request: HttpRequest, target_id: int, payload: BrainTargetBudgetIn) -> dict:
    """How much one run of this target may read (sessions) and write (outputs), and how many runs, outputs and tokens
    it may spend in a UTC day, how far back its runs read (`lookback_days`: only sessions active that recently), how
    long an open finding nobody re-sees stays fresh (`fade_days`, and by its type, `fade_days_by_type`) and how long a
    dismissed finding takes its repeats in and stays dismissed (`dismiss_cooldown_days`). A run stops cleanly at a cap:
    nothing more is read or written, and a fire past a daily cap starts nothing and says why. Fields left out keep their
    value; `clear_tokens` removes the token cap."""
    actor = actor_mod.of(request)
    t = _target_or_404(_pinned(request), target_id)
    if not may_change_target(actor, t):
        raise ProblemError(403, f"Only the owners and admins of {t.workspace_id} (or an ancestor's) change its budget",
                           type_=TYPE_FORBIDDEN)
    actor_mod.note(request, actor)
    fields = (*budget.FIELDS, *budget.WINDOW_FIELDS)
    changes = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None and k in fields}
    if payload.clear_tokens:
        changes["max_tokens_per_day"] = None
    if "fade_days_by_type" in changes:
        changes["fade_days_by_type"] = _fade_by_type(changes["fade_days_by_type"])
    before = budget.out(t)
    targets.set_budget(t, **changes)
    after = budget.out(t)
    audit.note_change(scope=f"brain-target:{t.pk}/budget", before={k: before[k] for k in fields},
                      after={k: after[k] for k in fields}, workspace=t.workspace,
                      summary=f"{actor.label} changed the budget of {t.capability.slug}'s target {targets.label(t)}")
    return target_out(t, can_manage=True)


def _fade_by_type(got: dict) -> dict:
    """A target's fade windows by type, checked: a short lowercase word to a whole number of days from 1 to 365."""
    out = {}
    for k, v in (got or {}).items():
        word = str(k).strip().lower()
        if not word or len(word) > 40 or not all(c.isalnum() or c == "_" for c in word):
            raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                               detail=f"a finding type is a short word (letters, digits, `_`), not {k!r}")
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 365:
            raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                               detail=f"the fade window of {word!r} is a whole number of days from 1 to 365")
        out[word] = v
    return out


# ---- why a session is not read ------------------------------------------------------------------------------

#: What each reason of `eligibility.explain` means, in words; a reason naming a person says "you" or "someone in it".
WHY = {
    "no_source": "canopy has not looked at this session yet (it does within minutes of it changing)",
    "withdrawn": "its words were deleted, or it was taken out of learning for good",
    "sealed:sensitive": "it is a sensitive conversation: no learning ever reads it",
    "sealed:contact": "it is a conversation with someone outside canopy: no learning reads it",
    "sealed:words_deleted": "its words were deleted",
    "sealed:brain_run": "it is a learning run's own conversation: learning never learns from itself",
    "about_another_organisation": "it worked on an app, project or task of another organisation, so this one's "
                                  "learning does not read it",
    "learning_reads_off": "learning reads are off in its workspace (its owners and admins turn them on here)",
    "capability_not_enabled": "that learner is not enabled",
    "purpose_not_declared": "that learner does not read for this purpose",
    "source_kind_not_declared": "that learner does not read sessions",
    "subject_not_a_participant": "you are not in it, and this learner learns about one person from their own words",
    "contact_in_source": "someone outside canopy is in it, so no shared learning reads it",
    "no_human_participant": "nobody is recorded as in it",
    "excluded": "{who} took it out of learning",
    "no_consent": "{who} has not agreed to canopy learning",
    "class_not_consented": "{who} has not agreed to this kind of learning",
    "outside_workspaces": "{who} agreed to learning only in other workspaces",
    "standing_rule": "a rule {who} set refuses this learner",
    "not_a_member": "{who} is not a member of its workspace",
}


def _said(reason: str, user) -> tuple[str, str]:
    """`reason` for the person asking: their own id as `you`, anyone else's as `someone`, never a name."""
    code, _, who = reason.partition(":")
    if code in ("sealed",):
        return reason, WHY.get(reason, reason)
    if who:
        mine = who == str(user.pk)
        words = WHY.get(code, code).format(who="you" if mine else "someone in it")
        return f"{code}:{'you' if mine else 'someone'}", words[0].upper() + words[1:]
    words = WHY.get(code, code)
    return code, words[0].upper() + words[1:]


@router.get("/brain/why/{session_id}", response={200: BrainWhyOut, **refusals(403, 404, 422)},
            summary="Why a learner may or may not read a session (yours, or one you read)")
@gate("session-acl")  # a session you are in or read yourself (an admin agent: one its login reads); names only you
def why_not_read(request: HttpRequest, session_id: uuid.UUID, learner: str = readers.PROJECT_READERS) -> dict:
    """Whether `learner` (default: a project's readers) may read this session now, and if not, why, by the same rule
    every learning read asks (`eligibility.explain`). Only for a session in this workspace or below that you are in or
    read yourself (an admin agent here: one its own login reads). A reason about a person says whether it is you or
    "someone in it", never who."""
    actor = actor_mod.of(request)
    user = actor.user
    ws = _pinned(request)
    if actor.is_agent and not actor.may_manage(ws):
        raise ProblemError(403, f"Only {ws}'s owners and admins (or an ancestor's) ask this as an agent",
                           type_=TYPE_FORBIDDEN)
    session = Session.objects.filter(pk=session_id, workspace_id__in=_subtree(ws)).first()
    in_it = session is not None and any(u == user.pk for _h, u, _c in participants.people_of(session))
    if session is None or not (in_it or access.readable_ids(user, [session.pk])):
        raise ProblemError(404, "No such session here", type_=TYPE_NOT_FOUND)
    cap = BrainCapability.objects.filter(slug=learner).first()
    if cap is None:
        raise ProblemError(404, "No such learner", type_=TYPE_NOT_FOUND)
    source = sources.existing(session)
    subject = user.pk if cap.purpose_class in ABOUT_A_PERSON else None
    # A learner that asks others' questions may read what any of those may, unless someone's rule stops it by name.
    asked = list(BrainCapability.objects.filter(slug__in=modes.mode_of(cap).asks).order_by("slug")) if cap.enabled else []
    verdict = eligibility.Eligibility(False, "no_source")
    for c in (asked or [cap]) if source is not None else []:
        verdict = eligibility.explain(source, c, (c.purposes or [""])[0], subject,
                                      reader=(cap.slug, (cap.purposes or [""])[0]) if asked else None)
        if verdict.ok:
            break
    reason, words = _said(verdict.reason, user) if not verdict.ok else ("", "")
    return {"session_id": str(session.pk), "learner": cap.slug, "eligible": verdict.ok, "reason": reason,
            "explanation": words}


# ---- consent, on an admin's word ---------------------------------------------------------------------------------

def _members(ws: str) -> dict[int, object]:
    """The people (never an agent's login, never a guest) who are members of `ws` or a workspace below it."""
    ids = (WorkspaceMembership.objects.filter(workspace_id__in=_subtree(ws))
           .exclude(role=WorkspaceMembership.GUEST).values_list("user_id", flat=True))
    agents = set(Agent.objects.exclude(user_id=None).values_list("user_id", flat=True))
    return {u.pk: u for u in get_user_model().objects.filter(pk__in=set(ids) - agents, is_active=True)}


def _managing(request: HttpRequest):
    actor = actor_mod.of(request)
    ws = _pinned(request)
    if not actor.may_manage(ws):
        raise ProblemError(403, f"Only {ws}'s owners and admins (or an ancestor's) opt its people in",
                           type_=TYPE_FORBIDDEN)
    return actor, ws


@router.get("/brain/consent", response={200: list[ConsentPersonOut], **refusals(403, 422)},
            summary="Who here has agreed to which learning (its owners and admins)")
@gate("brain.manage")  # an owner or admin here or above, or a canopy admin; a person or an admin agent
def list_consent(request: HttpRequest) -> list[dict]:
    """Every member of the pinned workspace and those below it who has agreed to any learning, with their classes
    and the workspaces it covers (empty: all of theirs)."""
    _actor, ws = _managing(request)
    people = _members(ws)
    rows = consent.LearningConsent.objects.filter(user_id__in=people, revoked_at__isnull=True)
    here = _subtree(ws)  # a person's consent may name workspaces of other organisations: never shown here
    out = []
    for r in rows.order_by("user__email"):
        named = [w for w in (r.workspaces or []) if w in here]
        if r.workspaces and not named:
            continue  # it covers none of these workspaces (empty would read as "all of theirs")
        out.append({"email": people[r.user_id].email, "name": people[r.user_id].get_full_name(),
                    "classes": list(r.classes), "workspaces": named})
    return out


@router.post("/brain/consent", response={200: list[OptInPersonOut], **refusals(403, 422)},
             summary="Opt people in to learning (its owners and admins)")
@gate("brain.manage", setting=True)  # an owner or admin here or above, or a canopy admin; a person or an admin agent
def opt_people_in(request: HttpRequest, payload: LearningOptInIn) -> list[dict]:
    """Add learning classes to the consent of members of the pinned workspace or below: those named (`people`, by
    email) and, with `already_agreed`, everyone there who agreed to any class already. It only adds: taking a class
    away, narrowing and withdrawing a session stay each person's own, in Settings → Learning, where the change shows
    as made by you. A person with no consent gets one covering only their workspaces you manage; one whose consent
    reaches a workspace you do not manage is refused (`refused`). Each person's change is on their own audit log."""
    actor, ws = _managing(request)
    people = _members(ws)
    by_email = {u.email.lower(): u for u in people.values()}
    unknown = sorted({e.strip().lower() for e in payload.people} - set(by_email))
    if unknown:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                           detail=f"not a member of {ws} or below: {', '.join(unknown)}")
    chosen = {by_email[e.strip().lower()].pk for e in payload.people}
    if payload.already_agreed:
        chosen |= set(consent.LearningConsent.objects.filter(user_id__in=people, revoked_at__isnull=True)
                      .values_list("user_id", flat=True))
    if not chosen:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail="name someone to opt in")
    managed = actor.managed(wsvc.descendant_slugs({ws}) | {ws} | {s for u in chosen
                                                                  for s in wsvc.user_workspace_slugs(people[u])})
    out = []
    for pk in sorted(chosen, key=lambda k: people[k].email):
        u = people[pk]
        try:
            row, added = consent.admin_opt_in(u, classes=payload.classes, managed=managed, by=actor.label,
                                              by_user=actor.person)
        except consent.RefusedError as e:
            raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
        except consent.OptInRefusedError as e:
            live = consent.live(u)
            out.append({"email": u.email, "added": [], "classes": list(live.classes) if live else [],
                        "refused": str(e)})
            continue
        out.append({"email": u.email, "added": added, "classes": list(row.classes)})
    actor_mod.note(request, actor)
    workspace = Workspace.objects.get(slug=ws)
    audit.note_change(scope=f"workspace:{ws}/learning_consent", before={}, after={"people": out},
                      workspace=workspace,
                      summary=f"{actor.label} opted {sum(1 for o in out if o['added'])} people in to "
                              f"{', '.join(sorted(set(payload.classes)))} learning in {ws}")
    return out
