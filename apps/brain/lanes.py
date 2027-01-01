"""The lanes of a run: the questions it asks, each seen as a run of the learner whose question it is.

A run of a learner that asks its own questions is its only lane. A run in a mode that asks several learners'
(`modes.Mode.asks`) has one lane for each learner and subject it may file under: the system learner for a workspace, the
project learner for a project. A lane is that run with the learner, purpose, subject and scope of the one it files for:
findings, folding, predictions and lineage are handed the lane and work as they do for that learner's own run. It is
never saved.

**Nothing is asked that was not agreed to.** One conversation holds everything a run read, so a run reads only sessions
that may ALL be asked ALL of its lanes' questions (`reading.eligible_for`), and no others that could be asked more
(`reading.candidates`): the lanes are chosen when the run starts, for the sessions most worth reading (`choose`), and kept
on it (`BrainRun.lanes`). Sessions people agreed to differently, or of other projects, are another run's.

A project gets a lane only when it already has project learning on, or is what the run is aimed at; aimed at one
project, a run files for no other. **No lane gives a run a list its own people could not aim the learner at**: the run's
agent must be one of that learner's operators placed there, and a workspace's system list also needs whoever aimed the
run to manage learning in that workspace now (`may_file`). And a run is told only of findings that rest on sessions
every one of its lanes may read, and that everyone who reads any of its lanes reads too (`alike.tellable`)."""
from __future__ import annotations

import copy
from collections import defaultdict

from apps.agents.models import AgentProject
from apps.workspaces import services as wsvc

from . import modes, registry
from .models import PROJECT, BrainCapability, BrainOutput, BrainRun, BrainTarget, LearningGroupMember


def reader_of(run: BrainRun) -> BrainRun:
    """The run itself, given one of its lanes."""
    return getattr(run, "_reader", None) or run


def is_lane(run: BrainRun) -> bool:
    return getattr(run, "_reader", None) is not None


def asks_many(run: BrainRun) -> bool:
    """Does the run ask other learners' questions, each in a lane of its own? Never true of a lane."""
    return not is_lane(run) and bool(modes.mode_of(run.capability).asks)


def _lane(run: BrainRun, cap: BrainCapability, subject_type: str, subject: str, scope: str, purpose: str = "") -> BrainRun:
    lane = copy.copy(run)
    lane.capability, lane.purpose = cap, purpose or (cap.purposes or [""])[0]
    lane.subject_type, lane.subject, lane.scope = subject_type, subject, scope
    lane._reader = run
    return lane


def spec(lane: BrainRun) -> dict:
    """How a lane is kept on its run (`BrainRun.lanes`)."""
    return {"learner": lane.capability.slug, "purpose": lane.purpose, "subject_type": lane.subject_type,
            "subject": lane.subject, "scope": lane.scope}


def name(lane: BrainRun) -> str:
    """What a run calls a lane: the learner, and for a project which one (`project-learning:16`)."""
    return lane.capability.slug + (f":{lane.subject}" if lane.subject_type == "project" else "")


def of(run: BrainRun) -> list[BrainRun]:
    """The run's lanes; the run itself when it asks its own learner's questions."""
    if not asks_many(run):
        return [run]
    caps = {c.slug: c for c in BrainCapability.objects.filter(slug__in={s["learner"] for s in run.lanes or []})}
    return [_lane(run, caps[s["learner"]], s["subject_type"], s["subject"], s["scope"], s["purpose"])
            for s in run.lanes or [] if s["learner"] in caps]


def _operates(run: BrainRun, cap: BrainCapability, at: str) -> bool:
    """May the agent that runs `run` operate `cap` at the workspace `at`: one of its operators, placed there or above?"""
    return run.target is not None and not registry.placement_refusal(cap, run.target.operator, at)


def may_file(run: BrainRun, cap: BrainCapability, subject_type: str, at: str) -> bool:
    """May `run` file for `cap` at the workspace `at`, asked now: its agent is one of `cap`'s operators there, and for a
    workspace's own list whoever aimed it manages learning there, and where an agent did, the person it did it for too."""
    from . import actor, participants  # noqa: PLC0415 — cycle: actor -> lineage -> lanes

    if not _operates(run, cap, at):
        return False
    if subject_type != "system":
        return True
    by, answers = run.target.created_by, run.target.created_for
    if answers is None and participants.is_agent_login(by):
        return False
    return all(u is not None and u.is_active and actor.may_manage(u, at) for u in [by, *([answers] if answers else [])])


def now(run: BrainRun) -> list[BrainRun]:
    """The lanes of `run` it may still file in and be told of: `of`, less any that is no longer its to (`may_file`)."""
    if not asks_many(run):
        return [run]
    return [x for x in of(run) if may_file(run, x.capability, x.subject_type, x.scope)]


def read_by_every_lane(lane: BrainRun) -> bool:
    """Does everyone who reads what any other lane of its run makes read `lane`'s findings too? Only then may the run be
    told of them, for what it is told it may repeat in any lane. True of a run's only lane; else only of a project whose
    learning its whole workspace reads, beside lanes of that workspace or of the people who manage learning."""
    rest = [x for x in of(reader_of(lane)) if name(x) != name(lane)]
    if not rest:
        return True
    return (lane.subject_type == "project" and "project_readers" in (lane.capability.audience or [])
            and all(x.scope == lane.scope for x in rest if x.subject_type == "project")
            and AgentProject.objects.filter(pk=lane.subject, visibility=AgentProject.WORKSPACE,
                                            learning_people_only=False).exists())


def possible(run: BrainRun) -> list[BrainRun]:
    """Every lane a run of this learner, subject and scope could have, whatever its sessions agreed to."""
    caps = {c.slug: c for c in BrainCapability.objects.filter(slug__in=modes.mode_of(run.capability).asks, enabled=True)}
    out = []
    for cap in (caps[s] for s in modes.mode_of(run.capability).asks if s in caps):
        if cap.purpose_class == PROJECT:
            out += [_lane(run, cap, "project", str(p.pk), p.workspace_id) for p in _projects(run, cap)
                    if may_file(run, cap, "project", p.workspace_id)]
        elif at := _system_at(run, cap):
            out.append(_lane(run, cap, "system", at, at))
    return out


def _system_at(run: BrainRun, cap: BrainCapability) -> str:
    """The workspace a system finding goes to: the nearest one at or above the run's that `cap` is already aimed at, so
    there is one list, not two. With none, the run's own when it is aimed at the whole workspace; a run about one project
    then asks no system question. That list is read by the people who manage learning there, and the run is told of it
    and adds to it, so whoever aimed the run must be one of them today, and its agent an operator of `cap` there."""
    aimed = set(BrainTarget.objects.filter(capability=cap, project=None, group=None, agent=None, person=None)
                .values_list("workspace_id", flat=True))
    near = next((ws for ws in registry.chain(run.scope) if ws in aimed), "") if run.scope else ""
    at = near or (run.scope if run.subject_type == "system" else "")
    return at if at and may_file(run, cap, "system", at) else ""


def _projects(run: BrainRun, cap: BrainCapability) -> list[AgentProject]:
    shared = AgentProject.objects.filter(status=AgentProject.ACTIVE, visibility=AgentProject.WORKSPACE).order_by("pk")
    if run.subject_type == "project":
        return list(shared.filter(pk=run.subject))
    aimed = BrainTarget.objects.filter(capability__in=[cap, run.capability])
    grouped = LearningGroupMember.objects.filter(left_at__isnull=True, group__in=aimed.exclude(group=None).values("group"))
    on = {*aimed.exclude(project=None).values_list("project_id", flat=True), *grouped.values_list("project_id", flat=True)}
    return list(shared.filter(pk__in=on, workspace_id__in={run.scope} | wsvc.descendant_slugs({run.scope})))


def choose(run: BrainRun) -> list[dict]:
    """The lanes `run` (not started yet) is to have: of the sessions in its place, grouped by exactly which lanes each
    may be asked, the group holding the one most worth reading now (`reading.verdicts`), then the larger. Empty for a run
    with its own learner's questions, and when nothing is due."""
    from . import reading  # noqa: PLC0415 — cycle: reading -> lanes

    if not asks_many(run):
        return []
    lanes = possible(run)
    may: dict[int, set[int]] = defaultdict(set)
    for i, lane in enumerate(lanes):
        for pk in reading.eligible_for(lane, within=reading.in_place(run)).values_list("pk", flat=True):
            may[pk].add(i)
    best, chosen = None, []
    for group in {frozenset(s) for s in may.values()}:
        probe = copy.copy(run)
        probe.lanes = [spec(lanes[i]) for i in sorted(group)]
        due = reading.candidates(probe)
        n = due.count()
        if not n:
            continue
        found = reading.verdicts(probe, due)
        rank = (found[0].score if found else 0, n, sorted(group))
        if best is None or rank > best:
            best, chosen = rank, probe.lanes
    return chosen


class NoSuchLaneError(ValueError):
    """The lane named is not one of this run's."""


def named(run: BrainRun, lane: str) -> BrainRun:
    """The lane of `run` called `lane`; a run with its own learner's questions takes no name."""
    if not asks_many(run):
        if lane:
            raise NoSuchLaneError("this run asks its own learner's questions: leave `lane` out")
        return run
    found = {name(x): x for x in now(run)}
    if lane not in found:
        raise NoSuchLaneError(f"say whose finding this is: `lane` is one of {', '.join(found) or 'none'}")
    return found[lane]


def reading_for(lane: BrainRun) -> tuple[str, str] | None:
    """The learner that does a lane's reading and its purpose, for a person's rule that stops that one
    (`eligibility.eligible_sources`); None for a run that is no lane."""
    return (reader_of(lane).capability.slug, reader_of(lane).purpose) if is_lane(lane) else None


def holding(run: BrainRun, output_id: int) -> BrainRun:
    """The lane an existing output belongs to (the run itself, when it is no lane's: what follows then refuses it)."""
    out = BrainOutput.objects.filter(pk=output_id).first()
    if out is None:
        return run
    return next((x for x in now(run) if (x.capability_id, x.subject_type, x.subject)
                 == (out.capability_id, out.subject_type, out.subject)), run)


def purpose_of(out: BrainOutput) -> str:
    """The purpose `out`'s own learner made it for: its run's, or its lane's in a run that filed it for that learner."""
    if not out.run_id:
        return ""
    if out.run.capability_id == out.capability_id:
        return out.run.purpose
    mine = (out.capability.slug, out.subject_type, out.subject)
    return next((s["purpose"] for s in out.run.lanes or [] if (s["learner"], s["subject_type"], s["subject"]) == mine),
                (out.capability.purposes or [""])[0])
