"""Which project a source belongs to: `SourceLink`s, made in layers, strongest wins.

1. **Dispatched** (certain): a turn raised from a task of the project ran in this session
   (`Turn.raised_from_task`, the session from `Turn.canopy_session` or `chat_session`: what
   `contacts.hcp.consent.project_of` reads).
2. **Signals**: the session's recorded activity (`canopy_sessions.activity`) against the project: its
   `ProjectSignature` (repos, edited paths, PRs, MCP tool calls, branches; `classify` is the classifier of
   `project_history` in the canopy repo, ported: strong signals make `core`, a lone owned PR makes `adjacent`,
   weak ones a `candidate`), and the canopy objects the session operated on through canopy's own tools
   (`operated`: a task of the project or the project itself, written to, is `core`; read, `adjacent`).
3. **Judged**: a model's ruling on candidates, made by a judge run (`schedule.py`, `emit._emit_link`). The judge is
   a learning run, so it reads only sessions its learner may (`eligibility.eligible_sources`).
4. **Declared**: an agent at close-out or a person. Overrides all; a PERSON's rejection sticks.

Linking is how canopy works, not a learning use: layers 1 and 2 and the signature seeds look at every session that
is not shut to them (`may_look`: sealed, withdrawn, or taken out of learning by someone in it), whether or not the
people in it agreed to learning. Everything here reads stored metadata, never a message. A link is metadata and
confers no read by itself: every USE of a link (the project read leg, a project run's sources, the judge) asks
learning consent itself (`readers.project_q`, `reading.eligible_for`).

`run_due` is the one worker: the off-request tick (`apps/common/ticks.py`) calls it, and an
activity fold only marks the source due (`schedule`), debounced, so a burst of folds is one look. It also seeds a
signature for projects that have none (`seed_missing`), a few per pass."""
from __future__ import annotations

import datetime as dt
import fnmatch
import logging
import re
from collections import Counter
from dataclasses import dataclass

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.agents.models import AgentProject, AgentTask
from apps.canopy_sessions import activity as session_activity
from apps.canopy_sessions.models import Session
from apps.harness.models import Turn

from . import participants, sources
from .models import BRAIN_RUN_KEY, BrainSource, ProjectSignature, SourceExclusion, SourceLink

logger = logging.getLogger(__name__)

#: How long after an activity fold the source is looked at, so many folds are one look.
DEBOUNCE = dt.timedelta(minutes=5)
#: Sources one `run_due` pass takes, and sessions it makes a source for.
BATCH = 200
#: Projects with no signature one `run_due` pass seeds (`seed_missing`).
SEED_BATCH = 20
#: A session that wrote to more of a workspace's projects than this was sweeping the board, not working on one:
#: its writes make `adjacent` and its reads nothing (`operated`).
SPREAD = 3
#: Tiers by strength, for merging what two signals say about one project.
_STRENGTH = {SourceLink.CORE: 3, SourceLink.ADJACENT: 2, SourceLink.CANDIDATE: 1, "": 0}


# ---- the classifier (ported from canopy's project_history) ---------------------------------------

def strip_repo(key: str, repo: str) -> str | None:
    """Activity path keys look like `connect-labs:connect_labs/x`; a key for ANOTHER repo is not a
    project path. A bare key passes through."""
    if ":" in key and not key.startswith("/"):
        r, rest = key.split(":", 1)
        if repo and r and r != repo:
            return None
        return rest
    return key


_LEADING = re.compile(r"^(?:\.{0,2}/)+")


def path_matches(path: str, specs) -> bool:
    """True when `path` lies inside one of `specs` (repo-relative directories). Accepts an absolute
    path, a repo-relative one, or one relative to a parent of the spec directory (activity records
    some directories relative to where the edit ran: `supply_chain/stock` for
    `connect_labs/supply_chain`). Whole path segments only: `connect_labs/supply` never matches
    `connect_labs/supply_chain`."""
    p = _LEADING.sub("", path.strip())      # "./x", "../x" and "/x", never the dot of ".github"
    if not p:
        return False
    padded = "/" + p.strip("/") + "/"
    for spec in specs:
        s = spec.strip("/")
        if not s:
            continue
        if "/" + s + "/" in padded:
            return True
        if path.startswith("/"):
            continue  # an absolute path must contain the whole spec
        segs = s.split("/")
        for k in range(1, len(segs)):
            suffix = "/".join(segs[k:])
            if p == suffix or p.startswith(suffix + "/"):
                return True
    return False


def classify(strong: list[str], weak: list[str], *, owned: int, edits: int, mcp: int, excluded_edits: int,
             mcp_min: int) -> tuple[str, list[str]]:
    """Tier from signals. Strong (did project work) is `core`; a lone owned PR with nothing else is
    `adjacent` (it touched the project once on its way to something else); weak-only is a
    `candidate`; edits only in excluded paths, or nothing at all, is no link ("")."""
    if strong:
        lone_pr = owned == 1 and edits == 0 and mcp < mcp_min
        return (SourceLink.ADJACENT if lone_pr else SourceLink.CORE), strong + weak
    if excluded_edits:
        return "", [f"edits only excluded paths ({excluded_edits})"] + weak
    if weak:
        return SourceLink.CANDIDATE, weak
    return "", []


def signals_of(activity: dict, sig: ProjectSignature) -> dict:
    """What a session's `activity` says about one project: PRs it created that are the project's
    (split into own and cross-cutting), project edits, excluded edits, project MCP calls."""
    own, cross = [], []
    for pr in activity.get("prs") or []:
        key = f"{pr.get('repo') or ''}#{pr.get('number')}"
        info = (sig.prs or {}).get(key)
        if info is not None and "created" in (pr.get("actions") or []):
            (cross if info.get("cross_cutting") else own).append(key)
    edits = excluded = 0
    for key, n in (activity.get("paths") or {}).items():
        rel = strip_repo(key, sig.repo)
        if rel is None:
            continue
        if path_matches(rel, sig.paths or []) and not path_matches(rel, sig.exclude_paths or []):
            edits += int(n or 0)
        elif sig.exclude_paths and path_matches(rel, sig.exclude_paths):
            excluded += int(n or 0)
    mcp = sum(int(n or 0) for tool, n in (activity.get("mcp_tools") or {}).items()
              if any(tool.split("__", 2)[-1].startswith(px) for px in (sig.mcp_prefixes or [])))
    return {"own": sorted(set(own)), "cross": sorted(set(cross)), "edits": edits, "excluded": excluded, "mcp": mcp}


def named(term: str, text: str) -> bool:
    """Is `term` in `text` (both lower case) as whole words: `kc` is in `ada/kc-pulse`, never in `backcheck`."""
    return bool(term) and re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text) is not None


def weak_hits(session, sig: ProjectSignature) -> list[str]:
    """Name terms in the session's title, branches and working folders, and branch patterns: the
    weak signals. Never a message."""
    act = session.activity or {}
    branches = list(act.get("branches") or [])
    hay = " ".join([session.title or "", *branches, *(act.get("cwds") or [])]).lower()
    hits = [t for t in (sig.name_terms or []) if named((t or "").lower(), hay)]
    hits += [f"branch matches {pat}" for pat in (sig.branch_patterns or [])
             if any(fnmatch.fnmatch(b, pat) for b in branches)]
    return hits


def evaluate(session, sig: ProjectSignature) -> tuple[str, list[str]]:
    """`(tier, evidence)` for one session against one project's signature; tier "" means no link."""
    s = signals_of(session.activity or {}, sig)
    strong = []
    if s["own"]:
        strong.append(f"owns {len(s['own'])} project PR(s)")
    if s["edits"]:
        strong.append(f"edits project paths ({s['edits']})")
    if s["mcp"] >= sig.mcp_min:
        strong.append(f"calls project MCP tools ({s['mcp']})")
    weak = weak_hits(session, sig) + ([f"owns {len(s['cross'])} cross-cutting PR(s)"] if s["cross"] else [])
    return classify(strong, weak, owned=len(s["own"]), edits=s["edits"], mcp=s["mcp"],
                    excluded_edits=s["excluded"], mcp_min=sig.mcp_min)


# ---- writing links: one row per (source, project), the strongest layer wins -----------------------

def rank(link: SourceLink) -> int:
    """Declared by a person beats declared by an agent beats dispatched beats judged beats signals; a
    person's own rejection beats everything, which is what makes it stick."""
    if link.how == SourceLink.DECLARED:
        if link.by_id is not None:
            return 5 if link.tier == SourceLink.REJECTED else 4
        return 3
    return {SourceLink.DISPATCHED: 2, SourceLink.JUDGED: 1, SourceLink.SIGNALS: 0}[link.how]


def outranks(row: SourceLink | None, new: SourceLink) -> bool:
    """Does the stored link `row` hold its place against `new`: it outranks it, or is a declaration of equal
    rank by someone else (a person's rejection stays until that same person undoes it)."""
    if row is None:
        return False
    same_hand = (new.how == SourceLink.DECLARED and row.how == SourceLink.DECLARED
                 and row.by_id == getattr(new, "by_id", None))
    return not same_hand and (rank(row) > rank(new) or (rank(row) == rank(new) and new.how == SourceLink.DECLARED))


def put(source: BrainSource, project: AgentProject, *, how: str, tier: str, evidence=(), confidence=None,
        model: str = "", by=None, by_agent=None) -> SourceLink:
    """Make or update the link, unless the one there outranks it, or is a person's rejection and this
    is not that same person undoing it (`outranks`). Returns the row as it stands."""
    new = SourceLink(source=source, subject_type=SourceLink.PROJECT_SUBJECT, subject=str(project.pk), how=how,
                     tier=tier, evidence=list(evidence), confidence=confidence, model=model, by=by,
                     by_agent=by_agent)
    with transaction.atomic():
        row = (SourceLink.objects.select_for_update()
               .filter(source=source, subject_type=SourceLink.PROJECT_SUBJECT, subject=str(project.pk)).first())
        if row is None:
            new.save()
            return new
        if outranks(row, new):
            if _another_rejection(row, new) and new.by_id not in (row.rejected_by or []):
                row.rejected_by = [*(row.rejected_by or []), new.by_id]     # theirs sticks too
                row.save(update_fields=["rejected_by", "updated_at"])
            return row
        for field in ("how", "tier", "evidence", "confidence", "model", "by", "by_agent"):
            setattr(row, field, getattr(new, field))
        row.save()
        return row


def _another_rejection(row: SourceLink, new: SourceLink) -> bool:
    """`new` is a second person's rejection of a link a person already rejected."""
    rejects = (SourceLink.DECLARED, SourceLink.REJECTED)
    return ((row.how, row.tier) == rejects == (new.how, new.tier) and row.by_id is not None
            and new.by_id is not None and new.by_id != row.by_id)


def rejects(link: SourceLink, user) -> bool:
    """Has `user` rejected this link: the person holding the rejection, or another who rejected it too."""
    uid = getattr(user, "pk", user)
    return (link.how, link.tier) == (SourceLink.DECLARED, SourceLink.REJECTED) and (
        link.by_id == uid or uid in (link.rejected_by or []))


def declare(source: BrainSource, project: AgentProject, *, tier: str, by=None, by_agent=None) -> SourceLink:
    """Layer 4. Exactly one of `by` (a person) and `by_agent`. Returns the row as it stands, which is
    the earlier one when it outranks this (a person's rejection, an earlier person's own call)."""
    assert (by is None) != (by_agent is None)
    return put(source, project, how=SourceLink.DECLARED, tier=tier, by=by, by_agent=by_agent,
               evidence=["declared by a person" if by is not None else f"declared by {by_agent.slug}"])


def undeclare(source: BrainSource, project: AgentProject, *, by) -> bool:
    """A person withdraws their own declaration; the automatic layers look again straight away. A rejection someone
    else also made stays theirs: it passes to the next of them (`rejected_by`)."""
    with transaction.atomic():
        row = (SourceLink.objects.select_for_update()
               .filter(source=source, subject_type=SourceLink.PROJECT_SUBJECT, subject=str(project.pk)).first())
        if row is None:
            return False
        others = [u for u in (row.rejected_by or []) if u != by.pk]
        if row.how == SourceLink.DECLARED and row.by_id != by.pk and by.pk in (row.rejected_by or []):
            row.rejected_by = others                                  # one of the others takes theirs back
            row.save(update_fields=["rejected_by", "updated_at"])
            return True
        if row.how != SourceLink.DECLARED or row.by_id != by.pk:
            return False
        if row.tier == SourceLink.REJECTED and others:
            row.by_id, row.rejected_by = others[0], others[1:]       # the next person's rejection holds the place
            row.save(update_fields=["by", "rejected_by", "updated_at"])
            return True
        row.delete()
    associate(source)  # at once: the row held the place of whatever the layers had found
    return True


# ---- the layers ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Proposal:
    """A link an automatic layer would make: computed, not stored. `tier` "" is a signals link that no
    longer holds (the writer deletes a signals link there, never a stronger one)."""

    project: AgentProject
    how: str
    tier: str
    evidence: tuple = ()


def _candidate_projects(workspace_id):
    """Workspace projects of the source's own workspace: a link never crosses a workspace, so a
    project's readers can never be handed a session of another tenant."""
    return AgentProject.objects.filter(workspace_id=workspace_id, visibility=AgentProject.WORKSPACE)


def propose_dispatched(session, workspace_id) -> list[Proposal]:
    """Layer 1, computed: one `core` link per project a turn raised from one of its tasks ran in `session`."""
    turns = (Turn.objects.filter(Q(canopy_session=session) | Q(chat_session=session), raised_from_task__isnull=False)
             .select_related("raised_from_task__project"))
    out, made = [], set()
    for turn in turns:
        task = turn.raised_from_task
        project = task.project if task is not None else None
        if project is None or project.is_personal or project.workspace_id != workspace_id or project.pk in made:
            continue
        made.add(project.pk)
        out.append(Proposal(project, SourceLink.DISPATCHED, SourceLink.CORE, (f"task:{task.pk}",)))
    return out


def _signature_proposals(session, sigs) -> list[Proposal]:
    out = []
    for sig in sigs:
        tier, evidence = evaluate(session, sig)
        out.append(Proposal(sig.project, SourceLink.SIGNALS, tier, tuple(evidence)))
    return out


def operated(sessions) -> dict:
    """The canopy objects each session operated on (`Session.activity["canopy"]`, ids its calls to canopy's own tools
    named), as `{session id: [Proposal]}` of the projects they belong to: a task of the project, or the project
    itself (by address, or a bare handle of the session's workspace). Written to makes `core`, read makes `adjacent`;
    a session that wrote to more than `SPREAD` projects makes `adjacent` of its writes and nothing of its reads. Only
    workspace projects of the session's own workspace. Two queries whatever the number of sessions."""
    sessions = list(sessions)
    acts = {s.pk: (s.activity or {}).get("canopy") or {} for s in sessions}
    keys = {k for a in acts.values() for k in (a.get("tasks") or {})}
    tasks = {t.key: t.project for t in AgentTask.objects.filter(key__in=keys, project__isnull=False)
             .select_related("project")} if keys else {}
    wanted: set = set()
    for s in sessions:
        for ref in acts[s.pk].get("projects") or {}:
            ws, _, handle = ref.rpartition("/")
            wanted.add((ws or s.workspace_id, handle))
    projects = {}
    if wanted:
        q = Q()
        for ws, handle in wanted:
            q |= Q(workspace_id=ws, handle=handle)
        projects = {(p.workspace_id, p.handle): p for p in AgentProject.objects.filter(q)}
    out: dict = {}
    for s in sessions:
        seen: dict = {}                                     # project pk -> (project, mode, evidence)
        act = acts[s.pk]

        def note(project, mode, why, *, s=s, seen=seen):
            if project is None or project.visibility != AgentProject.WORKSPACE or project.workspace_id != s.workspace_id:
                return
            _p, was, ev = seen.get(project.pk, (project, session_activity.READ, []))
            seen[project.pk] = (project, session_activity.WRITE if session_activity.WRITE in (mode, was) else was,
                                [*ev, why])
        for key, mode in sorted((act.get("tasks") or {}).items()):
            note(tasks.get(key), mode, f"{'changed' if mode == session_activity.WRITE else 'read'} task {key}")
        for ref, mode in sorted((act.get("projects") or {}).items()):
            ws, _, handle = ref.rpartition("/")
            note(projects.get((ws or s.workspace_id, handle)), mode,
                 f"{'changed' if mode == session_activity.WRITE else 'read'} the project through canopy")
        written = sum(1 for _p, mode, _e in seen.values() if mode == session_activity.WRITE)
        props = []
        for pk in sorted(seen):
            project, mode, evidence = seen[pk]
            if mode == session_activity.WRITE:
                tier = SourceLink.CORE if written <= SPREAD else SourceLink.ADJACENT
            else:
                tier = SourceLink.ADJACENT if written <= SPREAD and len(seen) <= SPREAD else ""
            if tier:
                props.append(Proposal(project, SourceLink.SIGNALS, tier, tuple(evidence)))
        out[s.pk] = props
    return out


def _merge(by_signature: list[Proposal], by_operating: list[Proposal]) -> list[Proposal]:
    """One signals proposal per project: the stronger tier of the two, with the evidence of both."""
    by = {p.project.pk: p for p in by_signature}
    for o in by_operating:
        p = by.get(o.project.pk)
        if p is None:
            by[o.project.pk] = o
            continue
        tier = o.tier if _STRENGTH[o.tier] > _STRENGTH[p.tier] else p.tier
        by[o.project.pk] = Proposal(p.project, SourceLink.SIGNALS, tier, tuple(p.evidence) + tuple(o.evidence))
    return list(by.values())


def propose_signals(session, workspace_id) -> list[Proposal]:
    """Layer 2, computed: every project of the workspace that has a signature, judged on `session`'s activity, and the
    projects whose canopy objects it operated on (`operated`)."""
    sigs = ProjectSignature.objects.filter(project__in=_candidate_projects(workspace_id)).select_related("project")
    return _merge(_signature_proposals(session, sigs), operated([session]).get(session.pk, []))


def propose(session, workspace_id) -> list[Proposal]:
    """What layers 1 and 2 would make for `session` (a `tier` of "" proposes nothing), stored nowhere: what
    `associate` writes and the graph's proposed links show. It asks nothing of who may be looked at: the writer asks
    that first (`may_look`)."""
    return propose_dispatched(session, workspace_id) + propose_signals(session, workspace_id)


def propose_many(sessions) -> dict:
    """`propose` for many sessions at once, each in its own workspace: `{session id: [Proposal]}`, in a few
    queries whatever their number (the turns raised from tasks, the signatures of their workspaces, the canopy objects
    they operated on). The same rules as `propose_dispatched` and `propose_signals`, which `tests/test_brain_graph.py`
    holds equal. Reads only."""
    sessions = list(sessions)
    out: dict = {s.pk: [] for s in sessions}
    if not sessions:
        return out
    home = {s.pk: s.workspace_id for s in sessions}
    made: set = set()
    turns = (Turn.objects.filter(Q(canopy_session_id__in=home) | Q(chat_session_id__in=home),
                                 raised_from_task__isnull=False)
             .select_related("raised_from_task__project").order_by("created_at", "pk"))
    for turn in turns:
        sid = turn.canopy_session_id if turn.canopy_session_id in home else turn.chat_session_id
        task = turn.raised_from_task
        project = task.project if task is not None else None
        if project is None or project.is_personal or project.workspace_id != home[sid] or (sid, project.pk) in made:
            continue
        made.add((sid, project.pk))
        out[sid].append(Proposal(project, SourceLink.DISPATCHED, SourceLink.CORE, (f"task:{task.pk}",)))
    sigs: dict = {}
    for sig in ProjectSignature.objects.filter(project__workspace_id__in=set(home.values()),
                                               project__visibility=AgentProject.WORKSPACE).select_related("project"):
        sigs.setdefault(sig.project.workspace_id, []).append(sig)
    ops = operated(sessions)
    for s in sessions:
        out[s.pk] += _merge(_signature_proposals(s, sigs.get(s.workspace_id, ())), ops.get(s.pk, []))
    return out


def link_dispatched(source: BrainSource, session) -> int:
    """Layer 1: write what `propose_dispatched` computes."""
    made = propose_dispatched(session, source.workspace_id)
    for p in made:
        put(source, p.project, how=p.how, tier=p.tier, evidence=p.evidence)
    return len(made)


def link_signals(source: BrainSource, session) -> int:
    """Layer 2: write what `propose_signals` computes."""
    n = 0
    for p in propose_signals(session, source.workspace_id):
        if p.tier:
            row = put(source, p.project, how=p.how, tier=p.tier, evidence=p.evidence)
            n += row.how == SourceLink.SIGNALS
        else:  # what it looked like it was no longer holds: a signals link only, never a stronger one
            SourceLink.objects.filter(source=source, subject_type=SourceLink.PROJECT_SUBJECT,
                                      subject=str(p.project.pk), how=SourceLink.SIGNALS).delete()
    return n


def shut_reason(source: BrainSource | None, session) -> str:
    """Why the automatic layers may not look at this session at all, or "": it has no source or no session, is sealed
    (sensitive, a contact's, words deleted, a Brain run's own conversation: `participants.sealed_reason`), its source
    is withdrawn, or someone in it took it out of learning (`consent.exclude`). Learning consent is not asked: a link
    is not a learning use."""
    if source is None or session is None:
        return "no source"
    sealed = participants.sealed_reason(session)
    if sealed:
        return f"sealed:{sealed}"
    if source.state != BrainSource.OPEN:
        return "withdrawn"
    if SourceExclusion.objects.filter(source=source).exists():
        return "excluded"
    return ""


def may_look(source: BrainSource | None, session) -> bool:
    """May the automatic layers look at this session (`shut_reason` is empty)? What `associate` asks before it writes,
    what a signature seed asks of each session it reads, and what the graph's proposed links ask (`proposals_for`)."""
    return not shut_reason(source, session)


def proposals_for(sessions) -> dict:
    """What `associate` would make for these sessions, stored nowhere: `propose_many` over the ones it may look at
    (`may_look`, asked for all of them at once: open sources nobody took out, unsealed sessions); the rest propose
    nothing, and so does a session with no source yet (`run_due` makes it first; this writes nothing). The graph's
    would-be links are this."""
    sessions = list(sessions)
    lookable = set(BrainSource.objects.filter(kind=BrainSource.SESSION, state=BrainSource.OPEN,
                                              session_id__in=[s.pk for s in sessions])
                   .exclude(pk__in=SourceExclusion.objects.values("source_id"))
                   .values_list("session_id", flat=True))                  # `may_look` for the lot, in one query
    looked = [s for s in sessions if s.pk in lookable and not participants.sealed_reason(s)]
    out = {s.pk: [] for s in sessions}
    out.update(propose_many(looked))
    return out


def _held(now: dt.datetime) -> Q:
    """Due later than any fold makes it (`DEBOUNCE`): a migration left it to the release after this one
    (`apps.common.rollout.after_rollout`), and nothing here takes it early."""
    return Q(associate_due_at__gt=now + DEBOUNCE)


def _looked(source: BrainSource, now: dt.datetime) -> None:
    row = BrainSource.objects.filter(pk=source.pk)
    row.update(associated_at=now)
    row.exclude(_held(now), associate_due_at__isnull=False).update(associate_due_at=None)


def associate(source: BrainSource) -> bool:
    """Look at one source: refresh who is in it, then layer 1, then layer 2. False when the layers may not look at
    it (`shut_reason`: sealed, withdrawn, taken out of learning, no session); a person's own declaration still works
    there."""
    session = source.session
    now = timezone.now()
    if session is not None:
        sources.refresh(source, session)
    if not may_look(source, session):
        _looked(source, now)
        return False
    link_dispatched(source, session)
    link_signals(source, session)
    _looked(source, now)
    return True


def due_again(**where) -> int:
    """Look again at the open sources matching `where`: what the automatic layers look for changed (a signature
    seeded or named), or what made them skip a source did (a person let a session back in). One a migration
    holds for the next release (`_held`) keeps its time, an hour at most."""
    now = timezone.now()
    return (BrainSource.objects.filter(kind=BrainSource.SESSION, state=BrainSource.OPEN, **where)
            .filter(Q(associate_due_at__isnull=True) | Q(associate_due_at__gt=now) & ~_held(now))
            .update(associate_due_at=now))


def schedule(session_id, *, delay: dt.timedelta = DEBOUNCE) -> int:
    """An activity fold changed this session: look at it after `delay`. A source already due keeps its
    earlier time, which is the debounce."""
    return BrainSource.objects.filter(kind=BrainSource.SESSION, ref=str(session_id),
                                      associate_due_at__isnull=True).update(
        associate_due_at=timezone.now() + delay)


def run_due(limit: int = BATCH) -> dict:
    """One pass: make a source for sessions that have none, then look at the sources never looked at
    or now due. Safe to run from any number of workers; a second look is a no-op."""
    made = 0
    # A learning run's own conversation is never a source (`participants.sealed_reason`): none is made for it.
    fresh = Session.objects.filter(brain_sources__isnull=True).exclude(metadata__has_key=BRAIN_RUN_KEY)
    for session in fresh.order_by("-updated_at")[:limit]:
        try:
            sources.for_session(session)
            made += 1
        except Exception:  # noqa: BLE001 — one bad session (a race on its source) must not stop the pass
            logger.exception("could not make a source for session %s", session.pk)
    now = timezone.now()
    # A source is due from when it is made (`BrainSource.associate_due_at`'s default): one indexed column says it all.
    due = list(BrainSource.objects.filter(kind=BrainSource.SESSION, state=BrainSource.OPEN, associate_due_at__lte=now)
               .select_related("session").order_by("associate_due_at", "pk")[:limit])
    looked = 0
    for source in due:
        try:
            looked += associate(source)
        except Exception:  # noqa: BLE001 — one bad session must not stop the pass; it is looked at again
            logger.exception("could not associate source %s", source.pk)
    return {"made": made, "looked": looked, "seeded": seed_missing()}


# ---- seeding a signature from the sessions certainly on the project ------------------------------

#: Servers whose tools every session calls: no signal about any one project.
_GENERIC_SERVERS = ("canopy",)
_STOP_TERMS = frozenset({"project", "the", "and", "for", "new", "test", "app", "web", "data"})
#: Names of the product and its home workspaces: in nearly every session's title or folder, so a project named after
#: one is never marked by its name alone (a person may still name it so, `set_names`).
_SEED_STOP = frozenset({"canopy", "canopy-web", "dimagi", "connect", "commcare"})


def _mcp_prefix(tool: str) -> str:
    parts = tool.split("__", 2)
    if len(parts) < 3 or any(g in parts[1] for g in _GENERIC_SERVERS):
        return ""
    words = parts[2].split("_")
    return "_".join(words[:2]) + "_" if len(words) > 2 else ""


def set_names(project: AgentProject, names) -> ProjectSignature:
    """The words that mark a session as maybe this project's (`weak_hits`), as its people give them, and another look
    at the workspace's sources. A word makes a `candidate` only: the judge, or a person, makes it `core`."""
    sig, _ = ProjectSignature.objects.get_or_create(project=project)
    sig.name_terms = sorted(set(names))
    sig.save(update_fields=["name_terms", "updated_at"])
    due_again(session__workspace_id=project.workspace_id)
    return sig


def seed_signature(project: AgentProject, *, min_sessions: int = 2) -> ProjectSignature:
    """Make or widen the project's signature from its `core` links that are certain (dispatched or
    declared by someone, never from signals: a signal-made link must not feed back into the signal).
    Never removes anything, so a hand-added entry stays."""
    certain = (SourceLink.objects.filter(subject_type=SourceLink.PROJECT_SUBJECT, subject=str(project.pk),
                                         tier=SourceLink.CORE, how__in=[SourceLink.DISPATCHED, SourceLink.DECLARED])
               .values_list("source__session_id", flat=True))
    # Only sessions the automatic layers may look at (`may_look`): a signature is an automatic layer too.
    sessions = [s for s in Session.objects.filter(pk__in=list(certain)) if may_look(sources.existing(s), s)]
    sig, _ = ProjectSignature.objects.get_or_create(project=project)
    need = max(min_sessions, -(-len(sessions) * 2 // 5))  # a directory or tool in two of five at least
    repos, remotes, dirs, prefixes = Counter(), Counter(), Counter(), Counter()
    prs: dict[str, dict] = dict(sig.prs or {})
    for s in sessions:
        act = s.activity or {}
        repos.update(set(act.get("repos") or []))
        remotes.update(set(act.get("remotes") or []))
        seen_dirs = {rel for key in (act.get("paths") or {}) if (rel := strip_repo(key, "")) and "/" in rel}
        dirs.update(seen_dirs)
        prefixes.update({p for t in (act.get("mcp_tools") or {}) if (p := _mcp_prefix(t))})
        for pr in act.get("prs") or []:
            if "created" in (pr.get("actions") or []):
                prs.setdefault(f"{pr.get('repo') or ''}#{pr.get('number')}", {"cross_cutting": False})
    if sessions:
        if not sig.repo and repos:
            sig.repo = repos.most_common(1)[0][0]
        if not sig.remote and remotes:
            sig.remote = remotes.most_common(1)[0][0]
    terms = set(_names(project))
    sig.paths = sorted({*(sig.paths or []), *(d for d, n in dirs.items() if n >= need)})
    sig.mcp_prefixes = sorted({*(sig.mcp_prefixes or []), *(p for p, n in prefixes.items() if n >= need)})
    sig.name_terms = sorted({*(sig.name_terms or []), *terms})
    sig.prs = prs
    sig.seeded_at = timezone.now()
    sig.save()
    return sig


def _names(project: AgentProject) -> list[str]:
    """The project's handle and name, lower case, as weak name terms: never a stop word, the product's own name
    (`_SEED_STOP`) or one under three letters."""
    terms = {" ".join((t or "").lower().split()) for t in (project.handle, project.name)}
    return sorted(t for t in terms if len(t) >= 3 and t not in _STOP_TERMS and t not in _SEED_STOP)


_GITHUB_REPO = re.compile(r"github\.com/(?P<owner>[\w.-]+)/(?P<name>[\w.-]+?)(?:\.git)?(?:/|$|[?#])")
_GITHUB_PR = re.compile(r"github\.com/(?P<owner>[\w.-]+)/(?P<name>[\w.-]+)/pull/(?P<num>\d+)")


def repo_of(project: AgentProject) -> tuple[str, str]:
    """`(repo, remote)` the project names: its `repo_slug` (`owner/name` or a bare name), else the one GitHub repo its
    links point at. `("", "")` when it names none, or several."""
    slug = (project.repo_slug or "").strip().lower().removesuffix(".git")
    if "/" in slug:
        owner, _, name = slug.partition("/")
        if owner and name and "/" not in name:
            return name, slug
    elif slug:
        return slug, ""
    found = {f"{m.group('owner')}/{m.group('name')}".lower()
             for link in (project.links or []) if isinstance(link, dict)
             if (m := _GITHUB_REPO.search(str(link.get("url") or "")))}
    if len(found) == 1:
        remote = found.pop()
        return remote.split("/", 1)[1], remote
    return "", ""


def _created_prs(session) -> set[str]:
    return {f"{pr.get('repo') or ''}#{pr.get('number')}" for pr in (session.activity or {}).get("prs") or []
            if "created" in (pr.get("actions") or []) and pr.get("repo") and pr.get("number")}


def own_prs(project: AgentProject, repo: str, remote: str) -> set[str]:
    """The project's own PRs, as `<owner/name>#<number>`: those its tasks' links point at, those created in sessions a
    turn raised from one of its tasks ran in, and, in the project's own repo (one no other project of its workspace
    names), those its member agents' sessions created there. Sessions the automatic layers may not look at are
    skipped."""
    out = {f"{m.group('owner')}/{m.group('name')}#{m.group('num')}".lower()
           for links in project.tasks.exclude(links=[]).values_list("links", flat=True)[:500]
           for link in links or [] if isinstance(link, dict)
           if (m := _GITHUB_PR.search(str(link.get("url") or "")))}
    turns = Turn.objects.filter(raised_from_task__project=project).values_list("canopy_session_id", "chat_session_id")
    ids = {sid for pair in turns[:1000] for sid in pair if sid is not None}
    for s in Session.objects.filter(pk__in=ids, workspace_id=project.workspace_id):
        if may_look(sources.existing(s), s):
            out |= _created_prs(s)
    others = AgentProject.objects.filter(workspace_id=project.workspace_id).exclude(pk=project.pk)
    shared = any(repo_of(p)[0] == repo for p in others.exclude(repo_slug="", links=[]).only("repo_slug", "links"))
    if repo and not shared:
        agents = project.member_agents.values("pk")
        for s in (Session.objects.filter(agent__in=agents, workspace_id=project.workspace_id,
                                         activity_keys__contains=f"\nrepo:{repo}\n").order_by("-updated_at")[:500]):
            if may_look(sources.existing(s), s):
                out |= {k for k in _created_prs(s)
                        if k.split("#", 1)[0] == remote or k.split("#", 1)[0].split("/")[-1] == repo}
    return out


def seed_from_project(project: AgentProject) -> ProjectSignature:
    """A signature for a project from what the project itself names, deterministically: its repo and remote
    (`repo_of`), its own PRs (`own_prs`), its handle and name as weak name terms, then whatever its certain sessions
    show (`seed_signature`: directories, MCP prefixes). Only ever adds: a value a person set is kept. Then the
    sessions of its workspace are looked at again (`due_again`)."""
    sig, _ = ProjectSignature.objects.get_or_create(project=project)
    repo, remote = repo_of(project)
    if not sig.repo and repo:
        sig.repo = repo
    if not sig.remote and remote:
        sig.remote = remote
    prs = dict(sig.prs or {})
    for key in sorted(own_prs(project, sig.repo, sig.remote)):
        prs.setdefault(key, {"cross_cutting": False})
    sig.prs = prs
    sig.save()
    sig = seed_signature(project, min_sessions=2)
    due_again(session__workspace_id=project.workspace_id)
    return sig


def seed_missing(limit: int = SEED_BATCH) -> int:
    """Seed a signature for up to `limit` workspace projects that have none (`seed_from_project`), most recently
    changed first. Each runs once: afterwards the project has a signature, which only its people and its certain
    sessions widen."""
    n = 0
    for project in (AgentProject.objects.filter(visibility=AgentProject.WORKSPACE, brain_signature__isnull=True)
                    .order_by("-updated_at", "pk")[:limit]):
        try:
            seed_from_project(project)
            n += 1
        except Exception:  # noqa: BLE001 — one bad project must not stop the pass
            logger.exception("could not seed a signature for project %s", project.pk)
    return n


def compare(project: AgentProject, truth, *, tiers=(SourceLink.CORE,), how: str = "") -> dict:
    """Precision and recall of the project's stored links (those made `how`, when named) against a hand-checked
    set of session ids: how a signature, or a judge, is validated before it is trusted."""
    truth = {str(t) for t in truth}
    links = SourceLink.objects.filter(subject_type=SourceLink.PROJECT_SUBJECT, subject=str(project.pk),
                                      tier__in=list(tiers))
    if how:
        links = links.filter(how=how)
    chosen = set(links.values_list("source__ref", flat=True))
    hits = chosen & truth
    return {"selected": len(chosen), "truth": len(truth), "hits": len(hits),
            "precision": round(len(hits) / len(chosen), 3) if chosen else None,
            "recall": round(len(hits) / len(truth), 3) if truth else None,
            "extra": sorted(chosen - truth), "missed": sorted(truth - chosen)}
