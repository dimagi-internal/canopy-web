"""Where a learner runs (`BrainTarget`), and how a target's schedule starts a run.

A target is a workspace (a run reads eligible sources of it and the workspaces below it), a workspace project (the
sessions `core`-tied to it, in its workspace's subtree) or a learning group (those of every project in it, `groups.py`). A
`system` learner takes a workspace or a project; a `project` learner a project or, when it learns, a group (what it makes
is for their readers); the per-person learners and the built-in project readers take none. A learner with no target never
runs.

Each target is run by ONE of its learner's operators, placed at the target's workspace or above it
(`registry.placed`): named when the target is added, else the nearest placed one (`registry.nearest`), and changed
with `set_operator`. Each target owns a normal canopy schedule on that operator (`harness.AgentSchedule`): its cron,
Run now and history are where the agent's other schedules are, and canopy's own clock fires it
(`harness.schedule_clock`, or a laptop runner reporting the slot). The fire does not enqueue a plain turn: the harness
asks this module's announcer (`harness.schedule_hooks`), which starts a brain run (`runs.start`) only when one may
start and there is something new for this target (`reading.candidates`), one per slot and one open per target. The
schedule is created by the learner's accountable admin's authority (`registry.accountable`), so it fires as their
standing request, like any schedule; whoever added the target is recorded on it and in the setting's audit.

Each target's runs, what they read and what they found are its own: a workspace target's run is about `system` and that
workspace, a project's or a group's about that, scoped to its workspace (`subject_of`)."""
from __future__ import annotations

import datetime as dt
import logging

from canopy_cron import validate_cron, validate_timezone
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.agents.models import Agent, AgentProject
from apps.events import services as events
from apps.events.models import Event
from apps.harness import schedule_hooks, schedule_turns, triggers
from apps.harness.models import AgentSchedule
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from . import budget, groups, lanes, modes, participants, readers, reading, registry, runs
from .models import BrainCapability, BrainRun, BrainRunRead, BrainTarget, LearningGroup

logger = logging.getLogger(__name__)

#: A new target's schedule when none is given: daily at 06:00 UTC.
DEFAULT_CRON, DEFAULT_TZ = "0 6 * * *", "UTC"
#: How long a run's turn may hold the operator before its schedule releases it (`AgentSchedule.grace_minutes`), as
#: long as a run may stay open (`runs.DEFAULT_TIMEOUT_SECONDS`).
GRACE_MINUTES = runs.DEFAULT_TIMEOUT_SECONDS // 60


#: Why a slot started no run when nothing was due to be read then.
NOTHING_NEW = "nothing new to learn from"


class TargetRefusedError(ValueError):
    """The target asked for may not be added (a 422 at the route), with the reason in words."""


#: What a target is aimed at beyond its workspace: a project, a learning group, an agent or a person (a user).
Subject = AgentProject | LearningGroup | Agent | object | None


def _where(workspace: str, subject) -> str:
    """A target's place in words that name no one: a person's target is "one person's", never their address."""
    if subject is None:
        return workspace
    if isinstance(subject, AgentProject | LearningGroup):
        return f"{workspace}/{subject.handle}"
    if isinstance(subject, Agent):
        return f"{workspace}, agent {subject.slug}"
    return f"{workspace}, one person"


def label(target: BrainTarget) -> str:
    return _where(target.workspace_id, subject_of(target)[0])


def subject_of(target: BrainTarget) -> tuple[Subject, str]:
    """`(subject, scope)` a run for this target is started with: the project, learning group, agent or person (or None
    for a workspace target) and the workspace it reads (with the ones below it)."""
    subject = (target.project if target.project_id else target.group if target.group_id
               else target.agent if target.agent_id else target.person if target.person_id else None)
    return subject, target.workspace_id


def kind_refusal(cap: BrainCapability, subject: Subject) -> str:
    """Why `cap` may not take this kind of target, or ""."""
    if cap.slug == readers.PROJECT_READERS:
        return "the project readers are built in and never run"
    return modes.refusal(cap, subject)


def _schedule_name(cap: BrainCapability, workspace: Workspace, subject: Subject) -> str:
    return f"Learning: {cap.name} for {_where(workspace.slug, subject)}"[:200]


def choose_operator(cap: BrainCapability, workspace: str, slug: str = ""):
    """The operator a target of `cap` at `workspace` is run by: the one named (`slug`), which must be one of its
    operators placed there or above, else the nearest placed one. Raises `TargetRefusedError` saying which to name."""
    if slug.strip():
        agent = cap.operators.filter(slug=slug.strip()).first()
        if agent is None:
            raise TargetRefusedError(f"{slug.strip()} is not an operator of {cap.slug}")
        why = registry.placement_refusal(cap, agent, workspace)
        if why:
            raise TargetRefusedError(why)
        return agent
    agent = registry.nearest(cap, workspace)
    if agent is not None:
        return agent
    found = registry.placed(cap, workspace)
    if not found:
        raise TargetRefusedError(f"{cap.slug} has no operator placed at {workspace} or above it; give it one first")
    raise TargetRefusedError(f"name the operator: {', '.join(a.slug for a in found)} may each run {cap.slug} here")


def add(cap: BrainCapability, *, workspace: Workspace, project: AgentProject | None = None,
        group: LearningGroup | None = None, agent: Agent | None = None, person=None, by, answers=None, cron: str = DEFAULT_CRON,
        tz: str = DEFAULT_TZ, operator: str = "") -> BrainTarget:
    """Aim `cap` at `workspace` (or at one thing in it: `project`, a workspace project of it; `group`, a learning group
    of it; `agent`, an agent of it or below it, for a system learner; `person`, a user, for a learner about one person)
    on a schedule of its own, run by `operator` (a slug; else the nearest operator placed there, `choose_operator`). The
    caller has already checked `by` (and `answers`, the person who answers for it when `by` is an agent's login) may manage learning there, and that only a person aims a learner at themselves
    (`api_manage`)."""
    named = [x for x in (project, group, agent, person) if x is not None]
    if len(named) > 1:
        raise TargetRefusedError("aim it at one thing: a project, a learning group, an agent or a person")
    subject = named[0] if named else None
    why = kind_refusal(cap, subject)
    if why:
        raise TargetRefusedError(why)
    if group is not None and group.workspace_id != workspace.slug:
        raise TargetRefusedError("aim it at a learning group of that workspace")
    if project is not None and (project.is_personal or project.workspace_id != workspace.slug):
        raise TargetRefusedError("aim it at a workspace project of that workspace")
    if agent is not None and agent.workspace_id not in {workspace.slug} | wsvc.descendant_slugs({workspace.slug}):
        raise TargetRefusedError("aim it at an agent of that workspace or one below it")
    runner = choose_operator(cap, workspace.slug, operator)
    owner = registry.accountable(cap)
    if owner is None:
        raise TargetRefusedError(f"nobody active answers for {cap.slug}; enable it first")
    try:
        cron, tz = validate_cron(cron.strip()), tz.strip() or DEFAULT_TZ
        validate_timezone(tz)
    except ValueError as e:
        raise TargetRefusedError(str(e)) from e
    a_day = modes.mode_of(cap).runs_a_day
    try:
        with transaction.atomic():
            schedule = AgentSchedule.objects.create(
                agent=runner, created_by=owner, updated_by=by, name=_schedule_name(cap, workspace, subject),
                prompt=cap.entry, cron=cron, timezone=tz, grace_minutes=GRACE_MINUTES, always_run=True)
            return BrainTarget.objects.create(capability=cap, workspace=workspace, project=project, group=group,
                                              agent=agent, person=person, schedule=schedule, created_by=by,
                                              created_for=answers or (None if participants.is_agent_login(by) else by),
                                              **({"max_runs_per_day": a_day} if a_day else {}))
    except IntegrityError as e:
        raise TargetRefusedError(f"{cap.slug} is already aimed there") from e


def set_budget(target: BrainTarget, **changes) -> BrainTarget:
    """Change the target's budget (`budget.FIELDS`) and window (`budget.WINDOW_FIELDS`); `max_tokens_per_day` None
    removes the token cap."""
    unknown = set(changes) - set(budget.FIELDS) - set(budget.WINDOW_FIELDS)
    if unknown:
        raise TargetRefusedError(f"no such budget: {', '.join(sorted(unknown))}")
    for field, value in changes.items():
        setattr(target, field, value)
    target.save(update_fields=list(changes))
    return target


def remove(target: BrainTarget) -> None:
    """Take the target away: its schedule goes with it (deleting either deletes both), and a run still open for it
    is left to finish."""
    AgentSchedule.objects.filter(pk=target.schedule_id).delete()


def set_operator(target: BrainTarget, slug: str) -> BrainTarget:
    """Hand the target to another of its learner's operators placed there or above (`choose_operator`): its schedule
    moves to that agent. A run still open finishes on the one it started with."""
    agent = choose_operator(target.capability, target.workspace_id, slug)
    AgentSchedule.objects.filter(pk=target.schedule_id).update(agent=agent, updated_at=timezone.now())
    target.schedule.agent = agent
    return target


def operator_refusal(cap: BrainCapability, operators) -> str:
    """Why `cap`'s operators may not become `operators`, or "": every agent that runs one of its targets stays one
    (hand the target to another operator first, `set_operator`)."""
    keep = {a.pk for a in operators}
    busy = sorted({(t.schedule.agent.slug, label(t)) for t in cap.targets.select_related("schedule__agent")
                   if t.schedule.agent_id not in keep})
    if not busy:
        return ""
    return "; ".join(f"{who} runs {cap.slug} for {where}" for who, where in busy) + (
        ": hand those targets to another operator, or take them away, first")


def follow(cap: BrainCapability) -> int:
    """The learner changed: its targets' schedules follow its entry, and fire as whoever now answers for it
    (`registry.accountable`), the authority its runs act with. Each keeps its own operator."""
    owner = registry.accountable(cap)
    fields = {"prompt": cap.entry, **({"created_by": owner} if owner else {})}
    return AgentSchedule.objects.filter(brain_target__capability=cap).update(**fields)


def no_start_was_lost(target: BrainTarget) -> bool:
    """Did the latest slot of the target's schedule (`last_slot`) start no run for a reason that stood then: nothing to
    read, a refusal (`why_not`), or its creator's right gone? Not when a start that should have worked did not."""
    if target.schedule.last_slot is not None and target.schedule.excused_slot == target.schedule.last_slot:
        return True
    # A slot from before `excused_slot` was kept: its event says, while it lasts.
    said = Event.objects.filter(workspace_id=target.workspace_id, source="brain.target",
                                key=f"brain-target:{target.pk}:target.skipped").only("summary", "payload").first()
    at, last = (said.payload or {}).get("slot") if said is not None else None, target.schedule.last_slot
    if not at or last is None or dt.datetime.fromisoformat(at) != last:
        return False
    return said.payload.get("lost") is False or said.summary.endswith(f"did not run: {NOTHING_NEW}")


def _record(target: BrainTarget, kind: str, summary: str, *, aside: bool = False, **payload) -> None:
    """One row per kind, or a second one for what is `aside` from its slots (Run now, an old slot reported again)."""
    try:
        events.record([{"source": "brain.target", "kind": kind, "summary": summary[:500],
                        "key": f"brain-target:{target.pk}:{kind}" + (":aside" if aside else ""),
                        "payload": {"target": target.pk, "capability": target.capability.slug, **payload}}],
                      workspace=target.workspace)
    except Exception:  # noqa: BLE001 — a log line never fails a fire
        logger.exception("could not record %s for target %s", kind, target.pk)


def run_place_refusal(cap: BrainCapability, ws: str, agent=None) -> str:
    """Why a run of `cap` cannot be started for `ws` by `agent` (else: by any operator of it) because of where it
    lives, or "": the operator must be one of the learner's and an agent of `ws` or of a workspace above it, so a run's
    conversation never holds a workspace's words in a sibling's, a sub-workspace's or another organisation's agent."""
    if agent is not None:
        return registry.placement_refusal(cap, agent, ws)
    if not cap.operators.exists() or registry.placed(cap, ws):
        return ""
    return f"no operator of {cap.slug} lives in {ws} or above it; it cannot read {ws}"


def why_not(target: BrainTarget, *, accountable=None) -> str:
    """Why a run for this target cannot start now, or "": the run's own refusals (learning reads, enabled, operator,
    entry, accountable, one open), where its operator lives, and its budget for the day (`budget.start_refusal`)."""
    cap = target.capability
    subject, scope = subject_of(target)
    if isinstance(subject, LearningGroup):
        if not groups.projects_of(subject):
            return f"{subject.handle} has fewer than {groups.LEAST} active projects to read together"
    elif isinstance(subject, AgentProject) and (subject.is_personal or subject.status != AgentProject.ACTIVE):
        return f"{subject.handle} is not an active workspace project"
    elif subject is not None and not isinstance(subject, LearningGroup | AgentProject | Agent) and not subject.is_active:
        return "the person it learns about is no longer active"
    return (kind_refusal(cap, subject) or run_place_refusal(cap, scope, target.operator)
            or runs.refusal(cap, subject, scope=scope, accountable=accountable, operator=target.operator)
            or budget.start_refusal(target))


def has_new(target: BrainTarget) -> bool:
    """Is there a source of this target due to be read: eligible, active in its window, and not yet learned (or grown
    since) — the same `reading.candidates` its run reads, so a target with only old unread sessions does not fire."""
    return reading.candidates(_probe(target)).exists()


def has_nothing_to_judge(target: BrainTarget) -> bool:
    """Does the target only sort a project's weakly tied sessions, with none left to sort (`reading.all_ties_settled`)?
    That is the judge done, not kept from reading."""
    return reading.all_ties_settled(_probe(target))


def _probe(target: BrainTarget) -> BrainRun:
    """The run `target` would start now, unsaved: what `reading.candidates` needs to say what is due."""
    cap = target.capability
    subject, scope = subject_of(target)
    subject_type, subject_id = runs.subject_of(cap, subject, scope)
    run = BrainRun(capability=cap, subject_type=subject_type, subject=subject_id, purpose=(cap.purposes or [""])[0],
                   scope=scope, target=target)
    run.lanes = lanes.choose(run)
    return run


def _accountable(target: BrainTarget):
    return target.schedule.created_by or registry.accountable(target.capability)


def start(target: BrainTarget, *, slot=None, accountable=None) -> tuple[BrainRun | None, str]:
    """Start a run for this target if one may start and there is something new: `(run, "")`, else `(None, why)`."""
    runs.abandon_stale()
    accountable = accountable or _accountable(target)
    why = why_not(target, accountable=accountable)
    if not why and not has_new(target):
        why = NOTHING_NEW
    if why:
        return None, why
    subject, scope = subject_of(target)
    try:
        return runs.start(target.capability, subject=subject, scope=scope, accountable=accountable, target=target,
                          slot=slot, operator=target.operator), ""
    except runs.StartRefusedError as e:
        return None, str(e)


def announce(schedule: AgentSchedule, slot, *, manual: bool = False) -> tuple[BrainRun | None, bool]:
    """The target's schedule fired (`slot`), or its Run now was pressed (`manual`). Consumes the slot whatever comes
    of it, so no firer reports it again; starts at most one run per slot."""
    target = (BrainTarget.objects.select_related("capability", "project", "group", "workspace", "schedule__agent",
                                                 "schedule__created_by").get(schedule=schedule))
    if not manual:
        with transaction.atomic():
            if schedule.last_slot is None or slot > schedule.last_slot:
                AgentSchedule.objects.filter(pk=schedule.pk).update(last_slot=slot, updated_at=timezone.now())
                schedule.last_slot = slot
        done = BrainRun.objects.filter(target=target, slot=slot).first()
        if done is not None:
            return done, False
    run, why = start(target, slot=None if manual else slot)
    if run is None:
        lost = why != NOTHING_NEW and not why_not(target, accountable=_accountable(target))
        if not manual and slot == schedule.last_slot:
            schedule.excused_slot = None if lost else slot
            AgentSchedule.objects.filter(pk=schedule.pk).update(excused_slot=schedule.excused_slot)
        _record(target, "target.skipped", f"{target.capability.slug} for {label(target)} did not run: {why}",
                aside=manual or (schedule.last_slot is not None and slot < schedule.last_slot),
                slot=slot.isoformat() if slot else None, manual=manual,
                lost=lost)
        return None, False
    _record(target, "target.run", f"{target.capability.slug} for {label(target)}: run {run.pk} started",
            run=run.pk, manual=manual)
    return run, True


#: How many sessions must still be due for a run to be followed at once: fewer wait for the target's next time, so a busy
#: workspace does not get a run for every session that ends.
CARRY_ON_LEAST = 5


def carry_on(run: BrainRun) -> BrainRun | None:
    """`run` ended cleanly: when sessions are still due, start its target's next run now instead of at its next time. One
    conversation holds about thirty pages, ten or so long sessions, so a run ends itself with the rest still due however large
    its budget; waiting for the clock between two such runs is what let hundreds go unread. Only after a run that got
    something read (one that could not would only fail again), and only while the target's schedule is on (and not
    paused until a date) and its day's budget lasts (`why_not`)."""
    target = (BrainTarget.objects.select_related("capability", "project", "group", "person", "agent", "workspace",
                                                 "schedule__agent", "schedule__created_by")
              .filter(pk=run.target_id, schedule__enabled=True).first())
    if target is None or schedule_turns.paused_until(target.schedule):
        return None
    if not BrainRunRead.objects.filter(run=run, received=True).exists():
        return None
    due = reading.candidates(_probe(target))[:CARRY_ON_LEAST].count()
    if due < CARRY_ON_LEAST:
        return None
    following, why = start(target)
    if following is None:
        _record(target, "target.skipped", f"{target.capability.slug} for {label(target)} did not carry on: {why}", after=run.pk)
        return None
    _record(target, "target.run", f"{target.capability.slug} for {label(target)}: run {following.pk} carries on from run "
            f"{run.pk}, with sessions still due", run=following.pk, after=run.pk)
    return following


def start_finished() -> int:
    """Start a run for every target whose mode reads a session as soon as it is finished (`modes`), where one is due and
    none is open. Called by canopy's clock every couple of minutes, because a session can be over with nothing happening
    to it (its box stopped naming it): the rule is asked (`staleness.finished_q`), no event is waited for. What finishes
    while a run is open waits for the next, so a busy place is read in batches. After a run that failed or got nothing read
    the target waits for its schedule's own time, or a fault would start one run after another. Returns how many started."""
    n = 0
    slugs = [c.slug for c in BrainCapability.objects.filter(enabled=True) if modes.mode_of(c).when_finished]
    for target in (BrainTarget.objects.filter(capability__slug__in=slugs, schedule__enabled=True)
                   .select_related("capability", "project", "group", "person", "agent", "workspace", "schedule__agent",
                                   "schedule__created_by").order_by("pk")):
        last = BrainRun.objects.filter(target=target).order_by("-pk").first()
        if schedule_turns.paused_until(target.schedule) or (last is not None and (
                last.state != BrainRun.DONE or not BrainRunRead.objects.filter(run=last, received=True).exists())):
            continue
        try:
            # What a removal asked to be read again waits for the schedule: read over and over, it would never let go.
            if not reading.new_to_it(reading.candidates(_probe(target))).exists():
                continue
            run, _why = start(target)
        except Exception:  # noqa: BLE001 — one target must not stop the rest
            logger.exception("could not start a run for target %s", target.pk)
            continue
        if run is not None:
            n += 1
            _record(target, "target.run", f"{target.capability.slug} for {label(target)}: run {run.pk} started, a session "
                    "is finished", run=run.pk)
    return n


def run_now(target: BrainTarget, *, by) -> BrainRun | None:
    """Run now from the brain page: the target's schedule's own Run now, as its creator's standing request with `by`
    recorded as who pressed it. Raises `TargetRefusedError` with why when no run starts."""
    runs.abandon_stale()                  # a hung run past its timeout no longer holds the target, as at a fire
    why = why_not(target, accountable=target.schedule.created_by)
    if why:
        raise TargetRefusedError(why)
    if not has_new(target):
        raise TargetRefusedError(NOTHING_NEW)
    try:
        schedule_turns.run_schedule_now(target.schedule, clicked_by=by)
    except triggers.TriggerRefused as e:
        raise TargetRefusedError(f"its schedule did not fire: {e.reason}") from e
    run = BrainRun.objects.filter(target=target).order_by("-pk").first()
    if run is None or run.state != BrainRun.OPEN:
        raise TargetRefusedError("the run did not start; the brain page's events say why")
    return run


class _Announcer:
    def owns(self, schedule) -> bool:
        return BrainTarget.objects.filter(schedule_id=schedule.pk).exists()

    def announce(self, schedule, slot, *, manual: bool = False):
        return announce(schedule, slot, manual=manual)

    def run_for(self, schedule, slot):
        return BrainRun.objects.filter(target__schedule=schedule, slot=slot).first()


def register() -> None:
    schedule_hooks.register(_Announcer())
