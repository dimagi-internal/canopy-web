"""Brain by level (`GET /api/w/<ws>/brain/levels`): is anything learning at each level, and how well.

Brain learns at several levels: the system, each workspace, each project, the agents and apps (repos) its system
findings name, each person, and teams. This module answers, per level and honestly, for the workspace a learning
manager pins and the workspaces below it they manage:

* **learning**: which learners serve the level, whether each is switched on, its targets and operators; a row with
  nothing learning says why in words (`GAP_*`), and shows no activity figures (never zeros standing in for "nothing");
* **coverage**: sessions the learning runs read in the window and the people whose words were in them, as a count and
  as the effective number (1 / sum of squared shares: 1 when Brain learns from one person), and how many people agreed
  to the class. A count of people below `SMALL` is null (as the brain page hides it), and so is the effective number
  then, so a small workspace's few are never named by elimination;
* **output**: what was raised in the window, and every live output by kind;
* **loop**: decided and done in the window (first decisions and fixes, from Brain's record, `facts`), open now and
  open past `STALE_DAYS`, and the median days to decide and to fix;
* **quality**, where it exists: predictions checked and held, and how many findings a random audit found right.

The agent and app levels have no learner of their own: they are system findings grouped by what the finding says the
fix belongs to (`body.fix_belongs.agent` / `.repo`), each name folded conservatively (`agent_of`, `repo_of`). Teams
have no learner at all.

What is counted is never wider than what the caller already reads: outputs through `outputs.visible_to` (so system
findings only where the caller may read system findings), sessions only as counts over runs started in the caller's
managed subtree, projects named only when the caller may read them (`project_read_q`). Every figure comes from a fixed
handful of grouped reads, however many workspaces, agents or projects (`tests/test_brain_levels.py` pins it)."""
from __future__ import annotations

import datetime as dt
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from django.db.models import Count, Q
from django.utils import timezone

from apps.agents.models import Agent, AgentProject
from apps.agents.services.projects import project_read_q
from apps.events import activity
from apps.events.models import Activity
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from . import findings, groups, learning_reads, modes, outputs, readers, registry
from .eligibility import covers
from .models import (
    AGGREGATE,
    INDIVIDUAL,
    MEMORY,
    PROJECT,
    SYSTEM,
    BrainCapability,
    BrainRun,
    BrainRunRead,
    BrainTarget,
    LearningConsent,
    SourceLink,
    SourceParticipant,
    agrees,
)
from .state import SMALL

#: The default window, in days, and the longest one asked.
WINDOW_DAYS = 28
MAX_WINDOW_DAYS = 365
#: An output still undecided this long after it was raised is stale (the Learning lens's measure).
STALE_DAYS = 21

GAP_OFF = "Not learning: learner switched off"
GAP_NO_TARGET = "Not learning: no target aimed here"
GAP_READS_OFF = "Not learning: Learning reads is off"
GAP_NO_LEARNER = "Not learning: no learner exists"
GAP_NO_PROJECT_LEARNER = "Not learning: no project learner is aimed at these projects"
GAP_NOT_NAMED = "Nothing learned: no system finding names it"
GAP_NOT_READABLE = "Learning, but you do not read this project: its outputs are not counted"

#: The name a finding gives no agent or repo, and the bucket for one that names something unclear.
NONE_NAMED = "(none named)"
OTHER = "other"

LEVELS = (
    ("system", "System", "Does canopy learn where its agents and tools fail?"),
    ("workspace", "Workspace", "Is each workspace's system learning reading its sessions?"),
    ("project", "Project", "Does each project's learning produce outputs anyone decides?"),
    ("agent", "Agent", "Which agents do system findings say a fix belongs to, and do those get fixed?"),
    ("app", "App / repo", "Which repos do system findings say a fix belongs to, and do those get fixed?"),
    ("person", "Person", "Does Brain learn about individuals (coaching, personal memory)?"),
    ("team", "Team", "Does Brain learn how a project's people and agents work together?"),
)

_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]*")
_OWNER_REPO = re.compile(r"[a-z0-9][a-z0-9-]*/([a-z0-9][a-z0-9._-]*)")
_TRAILING_NOTE = re.compile(r"(.+?)\s*\(([^()]*)\)")
#: A parenthetical that names more than one thing ("x (and y)") is not a note about one repo.
_SEVERAL = re.compile(r"\band\b|&|,|;|\+")


def repo_of(value) -> str:
    """A finding's `fix_belongs.repo`, folded conservatively: case, surrounding space, a GitHub URL, an `owner/`
    prefix, a `.git` suffix and one trailing note in brackets ("canopy (gdrive tooling)") are obvious variants of one
    repo; anything naming several things or not shaped like a repo is `OTHER`. Nothing named is `NONE_NAMED`."""
    if not isinstance(value, str) or not value.strip():
        return NONE_NAMED
    s = value.strip().lower()
    s = re.sub(r"^(https?://)?(www\.)?github\.com/", "", s).removesuffix("/").removesuffix(".git")
    if (m := _TRAILING_NOTE.fullmatch(s)) and not _SEVERAL.search(m.group(2)):
        s = m.group(1).strip()
    if m := _OWNER_REPO.fullmatch(s):
        s = m.group(1)
    return s if _SLUG.fullmatch(s) else OTHER


def agent_of(value) -> str:
    """A finding's `fix_belongs.agent`: a slug as written (case and space folded), else `NONE_NAMED` or `OTHER`."""
    if not isinstance(value, str) or not value.strip():
        return NONE_NAMED
    s = value.strip().lower()
    return s if _SLUG.fullmatch(s) else OTHER


def hide_small(n: int) -> int | None:
    return n if n >= SMALL else None


def effective(per_person: dict) -> float | None:
    """1 / sum of each person's squared share of the sessions read (Pulse's measure); null under `SMALL` people."""
    total = sum(per_person.values())
    if len(per_person) < SMALL or not total:
        return None
    return round(1 / sum((n / total) ** 2 for n in per_person.values()), 1)


def _median(values) -> float | None:
    return round(float(statistics.median(values)), 1) if values else None


def _output_id(ref: str) -> int | None:
    parts = (ref or "").split(":")
    return int(parts[1]) if len(parts) > 1 and parts[0] == "brain-output" and parts[1].isdecimal() else None


@dataclass
class _Out:
    pk: int
    cap: int
    kind: str
    workspace: str
    subject_type: str
    subject: str
    status: str
    created_at: dt.datetime
    fix_belongs: dict


@dataclass
class _World:
    """Everything the levels are counted from, read once."""

    now: dt.datetime
    since: dt.datetime
    scope: list[str]
    names: dict[str, str]
    parents: dict[str, str | None]
    caps: list[BrainCapability]
    shown: set[int]
    operators: dict[int, list[str]]
    targets: list[BrainTarget]
    on: set[str]
    run_cap: dict[int, int] = field(default_factory=dict)
    run_target: dict[int, int | None] = field(default_factory=dict)
    run_sources: dict[int, set[int]] = field(default_factory=dict)
    source_ws: dict[int, str] = field(default_factory=dict)
    source_people: dict[int, set[int]] = field(default_factory=dict)
    outs: list[_Out] = field(default_factory=list)
    decided_age: dict[int, int] = field(default_factory=dict)
    done_age: dict[int, int] = field(default_factory=dict)
    predictions: dict[int, list[bool]] = field(default_factory=dict)
    audits: list[dict] = field(default_factory=list)
    members: dict[str, set[int]] = field(default_factory=dict)
    consents: dict[int, LearningConsent] = field(default_factory=dict)
    agents: list[str] = field(default_factory=list)
    projects: dict[str, AgentProject] = field(default_factory=dict)
    readable_groups: set[str] = field(default_factory=set)
    judged: dict[str, int] = field(default_factory=dict)


def _read(user, scope: set[str], *, as_person: bool, acting, days: int, now) -> _World:
    now = now or timezone.now()
    since = now - dt.timedelta(days=days)
    rows = list(Workspace.objects.filter(slug__in=scope).values_list("slug", "display_name", "parent_id"))
    caps = list(BrainCapability.objects.select_related("registered_by").prefetch_related("operators__workspace")
                .exclude(slug=readers.PROJECT_READERS).order_by("slug"))
    shown = registry.shown_to(user, caps)
    w = _World(now=now, since=since, scope=sorted(scope), names={s: n or s for s, n, _p in rows},
               parents={s: p for s, _n, p in rows}, caps=caps, shown=shown,
               operators={c.pk: registry.operators_shown(user, c) if c.pk in shown else [] for c in caps},
               targets=list(BrainTarget.objects.filter(workspace_id__in=scope)
                            .select_related("project", "group", "agent", "schedule__agent").order_by("workspace_id", "pk")),
               on=learning_reads.on_slugs() & scope)

    for pk, cap_id, target_id in (BrainRun.objects.filter(state=BrainRun.DONE, finished_at__gte=since)
                                  .filter(Q(scope__in=scope) | Q(target__workspace_id__in=scope))
                                  .values_list("pk", "capability_id", "target_id")):
        w.run_cap[pk], w.run_target[pk], w.run_sources[pk] = cap_id, target_id, set()
    for run_id, source_id, ws in (BrainRunRead.objects.filter(run_id__in=list(w.run_cap), received=True)
                                  .values_list("run_id", "source_id", "source__workspace_id")):
        w.run_sources[run_id].add(source_id)
        w.source_ws[source_id] = ws
    for source_id, uid in (SourceParticipant.objects.filter(source_id__in=list(w.source_ws), user__isnull=False)
                           .values_list("source_id", "user_id")):
        w.source_people.setdefault(source_id, set()).add(uid)

    for row in (findings.current(outputs.visible_to(user, as_person=as_person, acting=acting))
                .filter(workspace_id__in=scope).exclude(status=findings.DUPLICATE).order_by()
                .values_list("pk", "capability_id", "kind", "workspace_id", "subject_type", "subject", "status",
                             "created_at", "body__fix_belongs")):
        *head, fb = row
        w.outs.append(_Out(*head, fix_belongs=fb if isinstance(fb, dict) else {}))

    kinds = (activity.BRAIN_FINDING_DECIDED, activity.BRAIN_FINDING_DONE, activity.BRAIN_PREDICTION_CHECKED,
             activity.BRAIN_AUDIT_LABELLED)
    for kind, ref, meta, at in (Activity.objects.filter(workspace_id__in=scope, kind__in=kinds, at__gte=since)
                                .order_by("at").values_list("kind", "ref", "meta", "at")):
        meta = meta if isinstance(meta, dict) else {}
        if kind == activity.BRAIN_AUDIT_LABELLED:
            w.audits.append(meta)
            continue
        pk = _output_id(ref)
        if pk is None:
            continue
        age = meta.get("age_days")
        if kind == activity.BRAIN_FINDING_DECIDED and isinstance(age, int):
            w.decided_age.setdefault(pk, age)
        elif kind == activity.BRAIN_FINDING_DONE and isinstance(age, int):
            w.done_age.setdefault(pk, age)
        elif kind == activity.BRAIN_PREDICTION_CHECKED:
            w.predictions.setdefault(pk, []).append(bool(meta.get("held")))

    agent_logins = set(Agent.objects.exclude(user_id=None).values_list("user_id", flat=True))
    for slug, rows_ in wsvc.effective_memberships_of(w.scope).items():
        w.members[slug] = {m.user_id for m in rows_} - agent_logins
    everyone = set().union(*w.members.values()) if w.members else set()
    w.consents = {c.user_id: c for c in LearningConsent.objects.filter(user_id__in=everyone, revoked_at__isnull=True)}
    w.agents = sorted(Agent.objects.filter(workspace_id__in=scope).values_list("slug", flat=True))
    w.projects = {str(p.pk): p for p in AgentProject.objects.filter(project_read_q(user), workspace_id__in=scope)}
    w.readable_groups = {str(pk) for pk in groups.readable(user).filter(workspace_id__in=scope)
                         .values_list("pk", flat=True)}
    keys = list(w.projects)
    w.judged = dict(SourceLink.objects.filter(how=SourceLink.JUDGED, subject_type=SourceLink.PROJECT_SUBJECT,
                                              subject__in=keys).values_list("subject").annotate(n=Count("pk"))
                    .order_by()) if keys else {}
    return w


# ---- the figures of one row -------------------------------------------------------------------------------------

def _below(w: _World, ws: str) -> set[str]:
    """`ws` and the workspaces of the scope below it (the parent links read once)."""
    out, changed = {ws}, True
    while changed:
        more = {s for s, p in w.parents.items() if p in out} - out
        changed = bool(more)
        out |= more
    return out


def _chain(w: _World, ws: str) -> list[str]:
    """`ws` and its ancestors inside the scope, nearest first."""
    out, cur = [], ws
    while cur in w.parents and cur not in out:
        out.append(cur)
        cur = w.parents[cur]
    return out


def _consent(w: _World, cls: str, workspaces) -> int | None:
    """People who agreed to `cls` for one of `workspaces` they are a member of; null under `SMALL`."""
    agreed = {uid for ws in workspaces for uid in w.members.get(ws, ())
              if (c := w.consents.get(uid)) is not None and agrees(c.classes, cls) and covers(c, ws)}
    return hide_small(len(agreed))


def _coverage(w: _World, runs, *, cls: str, consent_in, source_in=None) -> dict:
    sources = {s for r in runs for s in w.run_sources.get(r, ())
               if source_in is None or w.source_ws.get(s) in source_in}
    per_person: Counter = Counter()
    for s in sources:
        for uid in w.source_people.get(s, ()):
            per_person[uid] += 1
    return {"sessions_read": len(sources), "people": hide_small(len(per_person)),
            "effective_people": effective(per_person), "consent_class": cls,
            "consented": _consent(w, cls, consent_in)}


def _consent_only(w: _World, cls: str, consent_in) -> dict:
    return {"sessions_read": None, "people": None, "effective_people": None, "consent_class": cls,
            "consented": _consent(w, cls, consent_in)}


def _output(w: _World, rows: list[_Out]) -> dict:
    return {"raised": sum(1 for o in rows if o.created_at >= w.since),
            "by_kind": dict(sorted(Counter(o.kind for o in rows).items()))}


def _loop(w: _World, rows: list[_Out]) -> dict:
    stale_before = w.now - dt.timedelta(days=STALE_DAYS)
    decided = [w.decided_age[o.pk] for o in rows if o.pk in w.decided_age]
    done = [w.done_age[o.pk] for o in rows if o.pk in w.done_age]
    return {"total": len(rows), "decided": len(decided), "done": len(done),
            "open": sum(1 for o in rows if o.status == findings.OPEN),
            "open_stale": sum(1 for o in rows if o.status == findings.OPEN and o.created_at < stale_before),
            "median_days_to_decide": _median(decided), "median_days_to_fix": _median(done),
            "ever_decided": any(o.status != findings.OPEN for o in rows)}


def _quality(w: _World, cap: BrainCapability, rows: list[_Out]) -> dict:
    held = [h for o in rows for h in w.predictions.get(o.pk, ())]
    right = wrong = 0.0
    labelled = 0
    for a in w.audits:
        if a.get("learner") == cap.slug and a.get("kind") == "finding" and a.get("verdict") in ("right", "wrong"):
            weight = float(a.get("weight") or 1.0)
            labelled += 1
            right += weight * (a["verdict"] == "right")
            wrong += weight * (a["verdict"] == "wrong")
    return {"predictions_checked": len(held), "predictions_held": sum(held), "audits_labelled": labelled,
            "audit_precision": round(right / (right + wrong), 3) if right + wrong else None}


def _learner(w: _World, cap: BrainCapability, targets: list[BrainTarget]) -> dict:
    return {"slug": cap.slug, "name": cap.name, "purpose_class": cap.purpose_class, "enabled": cap.enabled,
            "targets": len(targets), "operators": w.operators.get(cap.pk, []),
            "target_operators": sorted({t.schedule.agent.slug for t in targets})}


def _row(key: str, label: str, *, gap: str = "", learners=(), coverage=None, output=None, loop=None, quality=None,
         note: str = "") -> dict:
    return {"key": key, "label": label, "learning": not gap, "gap": gap, "learners": list(learners),
            "coverage": coverage, "output": output, "loop": loop, "quality": quality, "note": note}


def _gap_of(w: _World, cap: BrainCapability | None, targets: list[BrainTarget]) -> str:
    """Why `cap`, aimed at `targets`, learns nothing here, or "" when it does."""
    if cap is None:
        return GAP_NO_LEARNER
    if not cap.enabled:
        return GAP_OFF
    if not targets:
        return GAP_NO_TARGET
    if not any(_below(w, t.workspace_id) & w.on for t in targets):
        return GAP_READS_OFF
    return ""


def _runs_of(w: _World, cap: BrainCapability, targets=None) -> list[int]:
    ids = None if targets is None else {t.pk for t in targets}
    return [r for r, c in w.run_cap.items() if c == cap.pk and (ids is None or w.run_target[r] in ids)]


def _of(w: _World, caps) -> list[_Out]:
    ids = {c.pk for c in caps}
    return [o for o in w.outs if o.cap in ids]


# ---- the levels ---------------------------------------------------------------------------------------------------

def _system(w: _World) -> list[dict]:
    caps = [c for c in w.caps if c.purpose_class in (SYSTEM, AGGREGATE)]
    if not caps:
        return [_row("system", "System learning", gap=GAP_NO_LEARNER)]
    out = []
    for cap in caps:
        aimed = [t for t in w.targets if t.capability_id == cap.pk]
        gap, rows = _gap_of(w, cap, aimed), _of(w, [cap])
        if gap:
            out.append(_row(cap.slug, cap.name, gap=gap, learners=[_learner(w, cap, aimed)],
                            coverage=_consent_only(w, cap.purpose_class, w.scope)))
            continue
        out.append(_row(cap.slug, cap.name, learners=[_learner(w, cap, aimed)],
                        coverage=_coverage(w, _runs_of(w, cap), cls=cap.purpose_class, consent_in=w.scope),
                        output=_output(w, rows), loop=_loop(w, rows), quality=_quality(w, cap, rows)))
    return out


def _workspace(w: _World) -> list[dict]:
    caps = [c for c in w.caps if c.purpose_class == SYSTEM]
    on_caps = [c for c in caps if c.enabled]
    out = []
    for ws in w.scope:
        chain = set(_chain(w, ws))
        aimed = [t for t in w.targets if t.capability_id in {c.pk for c in caps} and t.workspace_id in chain]
        learners = [_learner(w, c, [t for t in aimed if t.capability_id == c.pk]) for c in caps]
        live = [t for t in aimed if t.capability_id in {c.pk for c in on_caps}]
        gap = (GAP_NO_LEARNER if not caps else GAP_OFF if not on_caps else GAP_NO_TARGET if not live
               else GAP_READS_OFF if ws not in w.on else "")
        label = w.names.get(ws, ws)
        if gap:
            out.append(_row(ws, label, gap=gap, learners=learners, coverage=_consent_only(w, SYSTEM, [ws])))
            continue
        runs = [r for c in on_caps for r in _runs_of(w, c, live)]
        rows = [o for o in _of(w, on_caps) if o.workspace == ws]
        via = sorted({t.workspace_id for t in live} - {ws})
        out.append(_row(ws, label, learners=learners,
                        coverage=_coverage(w, runs, cls=SYSTEM, consent_in=[ws], source_in={ws}),
                        output=_output(w, rows), loop=_loop(w, rows),
                        note=f"Read by the target at {', '.join(via)}; its findings are recorded there" if via else ""))
    return out


#: The team level's learner: a `project` learner whose purpose is how a project's people and agents work together.
TEAM = modes.TEAM


def _is_team(cap: BrainCapability) -> bool:
    return cap.purpose_class == PROJECT and TEAM in (cap.purposes or [])


def _project(w: _World) -> list[dict]:
    caps = [c for c in w.caps if c.purpose_class == PROJECT and not _is_team(c)]
    if not caps:
        return [_row("project", "Project learning", gap=GAP_NO_LEARNER)]
    return _aimed_at_projects(w, caps, others=True)


def _aimed_at_projects(w: _World, caps: list[BrainCapability], *, others: bool) -> list[dict]:
    """One row per project (or group) target of each learner in `caps`; `others` adds the projects none is aimed at."""
    out, learning_projects = [], set()
    for cap in caps:
        aimed = [t for t in w.targets if t.capability_id == cap.pk]
        if not aimed:
            out.append(_row(cap.slug, cap.name, gap=GAP_OFF if not cap.enabled else GAP_NO_TARGET,
                            learners=[_learner(w, cap, [])], coverage=_consent_only(w, PROJECT, w.scope)))
            continue
        for t in aimed:
            subject_type, subject = ("group", str(t.group_id)) if t.group_id else ("project", str(t.project_id or ""))
            handle = t.group.handle if t.group_id else (t.project.handle if t.project_id else t.workspace_id)
            label = (t.group.name if t.group_id else t.project.name if t.project_id else w.names.get(t.workspace_id,
                                                                                                    t.workspace_id))
            readable = subject in (w.readable_groups if t.group_id else w.projects)
            if t.project_id:
                learning_projects.add(subject)
            key, learners = f"{cap.slug}:{t.workspace_id}/{handle}", [_learner(w, cap, [t])]
            consent_in = _below(w, t.workspace_id)
            gap = _gap_of(w, cap, [t])
            if gap:
                out.append(_row(key, label, gap=gap, learners=learners,
                                coverage=_consent_only(w, PROJECT, consent_in)))
                continue
            if not readable:
                out.append(_row(key, label, learners=learners, note=GAP_NOT_READABLE,
                                coverage=_consent_only(w, PROJECT, consent_in)))
                continue
            rows = [o for o in _of(w, [cap]) if o.subject_type == subject_type and o.subject == subject]
            output = _output(w, rows)
            if cap.slug == "project-link-judge" and subject in w.judged:
                output["by_kind"] = {**output["by_kind"], "judged_link": w.judged[subject]}
            loop = _loop(w, rows)
            note = (f"Nobody has decided any of its {loop['total']} outputs" if rows and not loop["ever_decided"]
                    else "")
            out.append(_row(key, label, learners=learners, note=note,
                            coverage=_coverage(w, _runs_of(w, cap, [t]), cls=PROJECT, consent_in=consent_in),
                            output=output, loop=loop, quality=_quality(w, cap, rows)))
    rest = sorted(p.handle for k, p in w.projects.items() if k not in learning_projects) if others else []
    if rest:
        shown = ", ".join(rest[:12]) + (f" and {len(rest) - 12} more" if len(rest) > 12 else "")
        out.append(_row("unaimed", f"{len(rest)} other project{'s' if len(rest) != 1 else ''}",
                        gap=GAP_NO_PROJECT_LEARNER, note=shown))
    return out


def _system_findings(w: _World) -> tuple[list[_Out], str, list[dict]]:
    caps = [c for c in w.caps if c.purpose_class == SYSTEM]
    aimed = [t for t in w.targets if t.capability_id in {c.pk for c in caps}]
    gaps = [_gap_of(w, c, [t for t in aimed if t.capability_id == c.pk]) for c in caps]
    gap = "" if any(not g for g in gaps) else (gaps[0] if gaps else GAP_NO_LEARNER)
    learners = [_learner(w, c, [t for t in aimed if t.capability_id == c.pk]) for c in caps]
    return [o for o in _of(w, caps) if o.kind == findings.FINDING], gap, learners


def _grouped(w: _World, key_of, names: list[str]) -> list[dict]:
    rows, gap, learners = _system_findings(w)
    by: dict[str, list[_Out]] = defaultdict(list)
    for o in rows:
        by[key_of(o)].append(o)
    if gap and not by:
        return [_row("all", "All", gap=gap, learners=learners)]
    out = []
    for key in sorted(by, key=lambda k: (k in (NONE_NAMED, OTHER), -len(by[k]), k)):
        group = by[key]
        out.append(_row(key, key, gap=gap, learners=learners, output=_output(w, group), loop=_loop(w, group)))
    out += [_row(n, n, gap=GAP_NOT_NAMED, learners=learners) for n in names if n not in by]
    return out


def _agent_key(w: _World):
    """Which agent a finding is about: the agent a target learned about directly (`subject_type` agent), else the one
    its fix belongs to."""
    aimed = {str(t.agent_id): t.agent.slug for t in w.targets if t.agent_id}

    def key(o: _Out) -> str:
        if o.subject_type == "agent" and o.subject in aimed:
            return aimed[o.subject]
        return agent_of(o.fix_belongs.get("agent"))
    return key


def _person(w: _World) -> list[dict]:
    caps = [c for c in w.caps if c.purpose_class in (INDIVIDUAL, MEMORY)]
    if not caps:
        return [_row("person", "Learning about a person", gap=GAP_NO_LEARNER)]
    out = []
    for cap in caps:
        aimed = [t for t in w.targets if t.capability_id == cap.pk]
        gap = _gap_of(w, cap, aimed)
        rows = _of(w, [cap])
        note = "" if gap else (f"Aimed at {len(aimed)} {'person' if len(aimed) == 1 else 'people'}, each on their own "
                               "consent; outputs are counted only where you may read them")
        out.append(_row(cap.slug, cap.name, gap=gap, learners=[_learner(w, cap, aimed)],
                        coverage=(_consent_only(w, cap.purpose_class, w.scope) if gap else
                                  _coverage(w, _runs_of(w, cap, aimed), cls=cap.purpose_class, consent_in=w.scope)),
                        output=None if gap else _output(w, rows), loop=None if gap else _loop(w, rows), note=note))
    return out


def _team(w: _World) -> list[dict]:
    """Teams, projects first: how a project's people and agents work together (`team-learning`, aimed at projects).
    Named canopy Teams are not learned about yet."""
    caps = [c for c in w.caps if _is_team(c)]
    if not caps:
        return [_row("team", "Teams", gap=GAP_NO_LEARNER)]
    if not any(t.capability_id in {c.pk for c in caps} for t in w.targets):
        return [_row(c.slug, c.name, gap=GAP_OFF if not c.enabled else GAP_NO_TARGET, learners=[_learner(w, c, [])],
                     coverage=_consent_only(w, PROJECT, w.scope)) for c in caps]
    return _aimed_at_projects(w, caps, others=False)


def levels(user, scope, pin: str, *, as_person: bool, acting=None, days: int = WINDOW_DAYS, now=None) -> dict:
    """Every level for `scope` (the pin and the workspaces below it the caller manages, decided by the route before
    anything is counted), over the outputs `user` may read."""
    days = max(1, min(int(days), MAX_WINDOW_DAYS))
    w = _read(user, set(scope), as_person=as_person, acting=acting, days=days, now=now)
    rows = {"system": _system(w), "workspace": _workspace(w), "project": _project(w),
            "agent": _grouped(w, _agent_key(w), w.agents),
            "app": _grouped(w, lambda o: repo_of(o.fix_belongs.get("repo")), []),
            "person": _person(w), "team": _team(w)}
    return {"workspace": pin, "workspaces": w.scope, "days": days, "since": w.since, "small": SMALL,
            "stale_days": STALE_DAYS,
            "levels": [{"level": key, "title": title, "question": question, "rows": rows[key],
                        "learning": any(r["learning"] for r in rows[key])} for key, title, question in LEVELS]}

