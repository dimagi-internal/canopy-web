"""What a brain run reads (`brain_read`): the sources `eligible_sources` allows, scrubbed, once each.

A run walks its feature's eligible sources best first (`triage`: a cheap, explainable verdict on each, counts of
friction and of what is new; ties, and anything past what it triaged, most recently active first by `activity`: the
session's last activity, the rule its list shows), a few at a time, or any one due source it names (`source`),
leaving out what it already read and what a clean run of the same feature read for the same subject, a workspace and an
agent of it counting as one (`ONE_READING`; unless a removal
asked for it to be derived again, or the session grew by `REREAD_ROWS` rows since: then it is due again and served
from where that read stopped). A target's run reads only sessions active in its
window (`budget.lookback_days`): an older one is never read, and nothing walks back through a backlog. A session
that holds no row is not due (`has_rows`).
Each source comes through the core read (`transcript_read.read`) in the feature's `scope` (the whole session unless
narrowed: every row, tool calls and results included), secrets scrubbed by `common.redact`, never a sensitive or a
contact's conversation (those are not eligible). A session shared by several people comes whole: consent decides
WHICH sessions a learner reads, never which lines of one. A source comes as a digest (`digest`: every row, a tool's
payload only its head, each cut row marked `clipped`); `read_whole` serves rows of one already read whole. One call
serves at most `MAX_CHARS` (an answer must fit in one tool result of the client: `CLIENT_RESULT_CHARS`) and never
splits a source that fits in a call; one larger than a call pages across calls (`next_index`), never splitting a row.
Serving is not reading: a read counts as learned only once the run shows it arrived (`acknowledge`: the next call
carries the position that page handed out, or an emit quotes it), and `done` comes only on an answer serving nothing,
so the last page is acknowledged too. Every
source served is recorded (`BrainRunRead`, and a `brain.read` event) and the directives of the people in it travel
with it; the sources removed since the feature learned from them for this subject are named (`revoked`). Nothing is
read in a workspace whose "Learning reads" is off (`eligibility.explain`). A run reads at most its target's budget of
sessions (`budget`): past it, nothing more is served and the answer says so (`done`, `budget.stopped`)."""
from __future__ import annotations

import datetime as dt
import json
from itertools import islice

from django.db import transaction
from django.db.models import CharField, Exists, F, Max, OuterRef, Q, Subquery
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone

from apps.agents.models import AgentProject, AgentTask
from apps.canopy_sessions import provenance, staleness, transcript_read
from apps.canopy_sessions.models import Message, Session
from apps.common import redact
from apps.workspaces import services as wsvc

from . import budget, concerns, groups, lanes, learning_reads, modes, readers, triage
from .eligibility import eligible_sources
from .models import (
    PROJECT,
    SYSTEM,
    BrainRun,
    BrainRunRead,
    BrainSource,
    LearningConsent,
    LearningGroup,
    OutputLineage,
    RederiveRequest,
    RevocationNotice,
    SourceLink,
    agrees,
)

#: The answer a client takes in one tool result, in characters of the SERIALIZED answer: Claude Code saves a longer MCP
#: result to a file under `~/.claude/projects`, which canopy's transcript rail (rightly) will not let the agent open,
#: so a page over it is served and never seen (its docs: "MCP output limits and warnings").
CLIENT_RESULT_CHARS = 50_000
#: Sources one `brain_read` serves at most, and what their rows may come to, each counted as it is sent (`sent_size`:
#: its JSON, escapes and keys included). The rest of `CLIENT_RESULT_CHARS` is for what travels beside the rows
#: (titles, directives, a judge's project, the budget).
MAX_SOURCES, MAX_CHARS = 5, 40_000
#: The digest a learner reads (`digest`): every row, in order, but a tool call or result shows only its head (an
#: error result more of it) and a very long line of a person or agent is cut, each marked `clipped` with its full
#: length. A learner looks for what happened between people and agents; a tool's raw payload is mostly bulk, and a
#: whole one is a `whole` read away. Any row, `whole` too, is cut to what one call may send (`_fit`), so none overflows.
TOOL_CLIP, ERROR_CLIP, TEXT_CLIP = 500, 2_000, 20_000
#: The subjects one learner reads a session once for: how canopy works, over a workspace or for one agent of it.
ONE_READING = ("system", "agent")
#: The purpose of a run that decides which project sessions belong to (layer 3 of `associate`): it is served
#: the title and the person's opening lines only (the core read's `opening` view), and the project's outcome and
#: open tasks beside them.
JUDGE = modes.JUDGE
JUDGE_LINES, JUDGE_LINE_CHARS = transcript_read.OPENING_LINES, transcript_read.OPENING_LINE_CHARS
#: How many rows a session must have grown past where a clean read of it stopped before it is due again (a few turns
#: of work): a session that keeps going is learned from again, from there on, and one that ticked is not re-read.
#: Rows are counted, never taken from `turn_index`: a runner's session numbers its rows `BLOCK_STRIDE` apart.
REREAD_ROWS = 50
#: Of the sessions a run is served, how many no run has read come before each one that is read on in (`first_reads`).
FIRST_READS = 2


class NotReadingError(RuntimeError):
    """This run may read nothing now: "Learning reads" is off wherever it reads, its feature is disabled or it is not open."""


class NotDueError(LookupError):
    """The source asked for by id is not one this run may read now (`candidates`)."""


def activity():
    """A source's session's last activity, in SQL: `transcript_read.with_activity`'s rule (the runner's last interaction,
    else the newest row, else its creation). Each part is one probe on a unique index (the binding's session, a
    message's (session, turn_index)), never a scan of the messages."""
    newest = Message.objects.filter(session=OuterRef("session_id")).order_by("-turn_index").values("created_at")[:1]
    return Coalesce("session__runner_binding__last_interacted_at", Subquery(newest), "session__created_at")


def _last_row():
    return Subquery(Message.objects.filter(session=OuterRef("session_id")).order_by("-turn_index")
                    .values("turn_index")[:1])


def has_rows():
    """Whether a source's session holds any transcript row, in SQL: one probe on (session, turn_index). A session can
    hold none and still have turns: one conversation's work can be kept in another session (a mail thread's), which is
    a source of its own. There is nothing to learn from it until a row arrives."""
    return Exists(Message.objects.filter(session=OuterRef("session_id")))


def window_start(run: BrainRun):
    """The oldest last activity a run reads (None: no window, for a run with no target). Counted back from the run's
    start, not from now: a session due when it began stays due while it reads."""
    days = budget.lookback_days(run.target) if run.target_id else None
    return (run.created_at or timezone.now()) - dt.timedelta(days=days) if days else None


def projects_read(run: BrainRun) -> list[AgentProject]:
    """The projects a run about a project or a learning group reads: that project, or those of the group as they are NOW
    (`groups.projects_of`)."""
    if run.subject_type == "group":
        group = LearningGroup.objects.filter(pk=run.subject_group_id).first()
        return groups.projects_of(group) if group is not None else []
    return list(AgentProject.objects.filter(pk=run.subject)) if run.subject_type == "project" else []


def _weak_ties(project_id: str) -> dict:
    """What a project's judge rules on, as a filter on `SourceLink`: sessions only weakly tied to it, never one already
    judged or declared (a link above `signals` is settled)."""
    return {"subject_type": SourceLink.PROJECT_SUBJECT, "subject": project_id,
            "tier": SourceLink.CANDIDATE, "how": SourceLink.SIGNALS}


def all_ties_settled(run: BrainRun) -> bool:
    """Is `run` a project's judge with no weak tie to rule on, readable by it or not? Then it has no work to miss."""
    return (run.subject_type == "project" and run.purpose == JUDGE
            and not SourceLink.objects.filter(**_weak_ties(run.subject)).exists())


def in_place(run: BrainRun) -> Q:
    """The sources of the subject and scope a run is about, whatever anyone agreed to, as a filter."""
    qs = BrainSource.objects.all()
    if run.subject_type == "project" and run.purpose == JUDGE:
        qs = qs.filter(**{f"links__{field}": value for field, value in _weak_ties(run.subject).items()})
    elif run.subject_type in ("project", "group"):
        # A subquery, not a join: a session tied to two of a group's projects is one source.
        qs = qs.filter(pk__in=SourceLink.objects.filter(
            subject_type=SourceLink.PROJECT_SUBJECT, subject__in=[str(p.pk) for p in projects_read(run)],
            tier=SourceLink.CORE).values("source_id"))
    if run.subject_type == "agent":
        qs = qs.filter(session__agent_id=run.subject_agent_id)
    if run.subject_type == "project":
        qs = qs.filter(session__workspace__in=AgentProject.objects.filter(pk=run.subject).values("workspace_id"))
    elif run.subject_type == "group":
        qs = qs.filter(session__workspace__in=LearningGroup.objects.filter(pk=run.subject).values("workspace_id"))
    if run.scope:
        qs = qs.filter(session__workspace_id__in=subtree(run.scope))
    return Q(pk__in=qs.values("pk"))


def eligible_for(run: BrainRun, within: Q | None = None):
    """The eligible sources of this run's feature, subject and scope (no window, nothing left out for having been read),
    only those `within` when given. A run with several lanes: those that may be asked every one of its lanes' questions."""
    place = in_place(run) if within is None else in_place(run) & within
    if not lanes.asks_many(run):
        return eligible_sources(run.capability, run.purpose, run.subject_user_id, among=place,
                                reader=lanes.reader_of(run).capability if lanes.is_lane(run) else None)
    each = lanes.of(run)
    qs = BrainSource.objects.filter(place) if each else BrainSource.objects.none()
    for lane in each:
        qs = qs.filter(pk__in=eligible_for(lane, within=place).values("pk"))
    return qs


def of_its_mode(run: BrainRun, qs):
    """`qs` (the run's eligible sources) as its mode reads them: only finished sessions, where it waits for that; and
    with several lanes, none that may be asked one more question than this run asks. That one is another run's, which
    asks it everything, or it would be read here and the question never put."""
    if modes.mode_of(run.capability).when_finished:
        qs = qs.filter(session__in=Session.objects.filter(staleness.finished_q()))
    if lanes.asks_many(run):
        mine = {lanes.name(x) for x in lanes.of(run)}
        for lane in lanes.possible(run):
            if lanes.name(lane) not in mine:
                qs = qs.exclude(pk__in=eligible_for(lane, within=in_place(run)).values("pk"))
    return qs


def candidates(run: BrainRun):
    """The sources this run may read now, most recently active first: eligible, holding something to read (`has_rows`),
    active in its window, not yet read by this run, and not learned: a CLEAN run of this feature read them for this subject (`_clean_reads`), no removal
    asked for them again (`_redo`) and they have not grown since. Annotated `_active` (the last activity) and `_resume` (the row a re-read
    starts after, or None to read it whole)."""
    qs = of_its_mode(run, eligible_for(run)).filter(has_rows()).annotate(_active=activity())
    since = window_start(run)
    if since is not None:
        qs = qs.filter(_active__gte=since)
    if run.pk is not None:
        qs = qs.exclude(pk__in=BrainRunRead.objects.filter(run_id=run.pk).values("source_id"))
    done, redo = _clean_reads(run), _redo(run)
    qs = qs.annotate(_read=Exists(done.filter(source_id=OuterRef("pk"))),
                     _unknown=Exists(done.filter(source_id=OuterRef("pk"), through__isnull=True,
                                                 received_through__isnull=True)),
                     _through=Subquery(done.filter(source_id=OuterRef("pk")).values("source_id")
                                       .annotate(m=Max(Coalesce("received_through", "through"))).values("m")[:1]),
                     _redo=Q(pk__in=redo))
    due = Q(_read=False) | Q(_redo=True)
    if run.purpose != JUDGE:
        # A session that grew well past where its last clean read stopped is due again, from there.
        qs = qs.annotate(_rows=_last_row())
        grew = Message.objects.filter(session=OuterRef("session_id"), turn_index__gt=OuterRef("_through"))
        due |= (Q(_unknown=False, _through__isnull=False, _rows__gte=F("_through") + REREAD_ROWS)
                & Q(Exists(grew.order_by("turn_index")[REREAD_ROWS - 1:REREAD_ROWS])))
    return qs.filter(due).order_by(F("_active").desc(), "-pk")


def verdicts(run: BrainRun, due=None) -> list:
    """The triage verdicts of this run's due sessions, best first (`triage.judge`, in the run's view), the ones no run
    has read ahead (`first_reads`); none for a judge, which reads a few opening lines of each, newest first. `due`:
    `candidates(run)` when already built."""
    view = view_of(run)
    if run.purpose == JUDGE or view == transcript_read.OPENING:
        return []
    return first_reads(triage.judge(due if due is not None else candidates(run), view))


def first_reads(found: list) -> list:
    """`found` (verdicts, best first) with `FIRST_READS` sessions no run has read before each one that is read on in,
    each kind still best first. A long session scores high on every part of it, so by score alone the same few long
    ones took nearly every read, a page a run, and the rest were never reached."""
    new, on = [v for v in found if v.after < 0], [v for v in found if v.after >= 0]
    out = []
    while new and on:
        out += [*new[:FIRST_READS], on.pop(0)]
        del new[:FIRST_READS]
    return out + new + on


def ordered(run: BrainRun, limit: int) -> list:
    """The first `limit` sources due, best first (`verdicts`; past what it triaged, most recently active
    first), each with its verdict as `_triage` (None when untriaged). Every source is one of `candidates`."""
    due = candidates(run)
    found = verdicts(run, due)
    picked = [v.source for v in found[:limit]]
    rows = {s.pk: s for s in due.filter(pk__in=picked).select_related("session")} if picked else {}
    out = [rows[pk] for pk in picked if pk in rows]
    if len(out) < limit:
        out += list(due.exclude(pk__in={v.source for v in found}).select_related("session")[:limit - len(out)])
    by = {v.source: v for v in found}
    for s in out:
        s._triage = by.get(s.pk)
    return out


def resume_after(source) -> int | None:
    """Where a served candidate's read starts: after the row its last clean read reached, for a session due again for
    growing; None (from the start) for one never read or asked to be derived again."""
    if getattr(source, "_read", False) and not getattr(source, "_redo", False):
        return getattr(source, "_through", None)
    return None


def subtree(slug: str) -> set[str]:
    """A run's scope: its workspace and every workspace below it (`workspaces.services.descendant_slugs`)."""
    return {slug} | wsvc.descendant_slugs({slug})


def _clean_reads(run: BrainRun):
    """What a clean run of this feature read for this subject AND showed it received (`acknowledge`): a source served
    whose answer never arrived is not learned, so it stays due. A workspace's run and one about an agent there read
    the same sessions for the same thing (`ONE_READING`), so what either read, both have; another workspace's run does
    not count, because what it finds is seen there. For a run with several lanes, only a run that asked all of them: a
    session tied to one more project since is read again, for that one."""
    subject = ({"run__subject_type__in": ONE_READING, "run__scope": run.scope} if run.subject_type in ONE_READING
               else {"run__subject_type": run.subject_type, "run__subject": run.subject})
    if lanes.asks_many(run):
        past = BrainRun.objects.filter(capability_id=run.capability_id, state=BrainRun.DONE)
        past = (past.filter(subject_type__in=ONE_READING, scope=run.scope) if run.subject_type in ONE_READING
                else past.filter(subject_type=run.subject_type, subject=run.subject))
        subject["run__in"] = [pk for pk, asked in past.values_list("pk", "lanes") if all(x in asked for x in run.lanes)]
    return BrainRunRead.objects.filter(run__capability_id=run.capability_id, run__state=BrainRun.DONE, received=True,
                                       **subject)


def rederivations(run: BrainRun):
    """The open requests to derive an output again that are this run's to answer: its feature's for its subject. A run
    that asks several learners' questions answers only for what runs like it filed in its lanes; the rest is the work of the
    learner that made it, whose sessions this one may not reach."""
    ours = Q(pk__in=[])
    for lane in lanes.of(run):
        ours |= Q(output__capability_id=lane.capability_id, output__subject_type=lane.subject_type,
                  output__subject=lane.subject)
    if lanes.asks_many(run):
        ours &= Q(output__run__capability_id=run.capability_id, output__run__subject_type=run.subject_type,
                  output__run__subject=run.subject)
    return RederiveRequest.objects.filter(ours, done_at__isnull=True)


def new_to_it(due):
    """Of `candidates`, those not there only because a removal asked for them again."""
    return due.filter(Q(_read=False) | Q(_redo=False))


def _redo(run: BrainRun):
    """The sources a removal asked to be derived again: the remaining sources of a `stale` output with an open
    `RederiveRequest`."""
    redo_outputs = (rederivations(run)
                    .annotate(key=Cast("output_id", CharField())).values("key"))
    return OutputLineage.objects.filter(output_kind="brain.output", output_id__in=redo_outputs).values("source_id")


def _project_context(run: BrainRun) -> dict:
    """The project a judge rules for: what done looks like and what is still open. Its own words, not a session's."""
    project = AgentProject.objects.filter(pk=run.subject).first()
    if project is None:
        return {}
    open_tasks = list(project.tasks.filter(status__in=AgentTask.LIVE_STATUSES)
                      .order_by("-updated_at").values_list("title", flat=True)[:15])
    return {"handle": project.handle, "name": project.name,
            "outcome": redact.redact_text(project.outcome or "")[0][:1500],
            "open_tasks": [redact.redact_text(t or "")[0][:200] for t in open_tasks]}


def tied_to(run: BrainRun, source: BrainSource) -> list[str]:
    """Which of a learning group's projects this source is `core`-tied to, by handle; empty for any other run."""
    if run.subject_type != "group":
        return []
    projects = {str(p.pk): p.handle for p in projects_read(run)}
    return sorted(projects[s] for s in source.links.filter(subject_type=SourceLink.PROJECT_SUBJECT,
                                                           subject__in=list(projects), tier=SourceLink.CORE)
                  .values_list("subject", flat=True))


def view_of(run: BrainRun) -> str:
    """The view this run reads a source in: its feature's scope, and never wider than `opening` for a judge.
    One that asks other learners' questions reads no more than any of them may."""
    run = lanes.reader_of(run)
    scope = run.capability.scope or transcript_read.FULL
    for lane in lanes.of(run):
        scope = transcript_read.narrower(scope, lane.capability.scope or transcript_read.FULL)
    return transcript_read.narrower(scope, transcript_read.OPENING) if run.purpose == JUDGE else scope


def _brief(run: BrainRun, session, room: int):
    """What a judge reads of a session no person typed in (an agent's dispatched task, a scheduled turn): the
    opening view serves only a person's typed lines, so it is empty there, and the brief the program sent is what
    says what the session is about. Served as the opening is, its first `JUDGE_LINES` prompts each cut to
    `JUDGE_LINE_CHARS`, and only where the feature's scope reaches the conversation (a feature narrowed to what
    people typed is never shown a program's words). None when there is nothing to serve."""
    scope = run.capability.scope or transcript_read.FULL
    if transcript_read.narrower(scope, transcript_read.CONVERSATION) != transcript_read.CONVERSATION:
        return None

    def opening_line(row, m):
        return {**digest(row, m), "text": row["text"][:JUDGE_LINE_CHARS]}

    prompts = list(islice((m for m in transcript_read.view_rows(session, transcript_read.CONVERSATION)
                           if m.role == Message.USER), JUDGE_LINES))
    messages = []
    for m in prompts:                                   # each prompt alone: the agent's replies between are not served
        messages += transcript_read.read(session, view=transcript_read.CONVERSATION, scrub=True,
                                         after=m.turn_index - 1, limit=1, shape=opening_line).messages
    chars = sum(map(sent_size, messages))
    if not messages or chars > room:
        return None
    return transcript_read.ReadResult(transcript_read.OPENING, messages, False, chars, None, messages[-1]["index"])


def _directives(run: BrainRun, source: BrainSource) -> list[str]:
    classes = {lane.capability.purpose_class for lane in lanes.of(run)}
    users = list(source.participants.filter(user__isnull=False).values_list("user_id", flat=True))
    rows = LearningConsent.objects.filter(user_id__in=users, revoked_at__isnull=True)
    return sorted({d for c in rows if any(agrees(c.classes, cls) for cls in classes) for d in (c.directives or [])})


def sent_size(row: dict) -> int:
    """What a row adds to the answer as it is sent: its JSON, where a quote, a newline or a non-ASCII character costs
    more than one character."""
    return len(json.dumps(row, default=str)) + 2


def _clip(row: dict, cap: int) -> dict:
    text = row["text"]
    if len(text) > cap:
        row["text"], row["clipped"] = text[:cap] + " …", len(text)
    return row


def _fit(row: dict) -> dict:
    """The row, cut until it alone fits a call (`sent_size` within `MAX_CHARS`)."""
    if sent_size(row) <= MAX_CHARS:
        return row
    text, full = row["text"], row.get("clipped") or len(row["text"])
    keep = min(len(text), MAX_CHARS)
    row["clipped"] = full
    while True:
        row["text"] = text[:keep] + " …"
        if not keep or sent_size(row) <= MAX_CHARS:
            return row
        keep = keep * 9 // 10


def _is_error(m) -> bool:
    return m.role == Message.TOOL_RESULT and isinstance(m.content, dict) and bool(m.content.get("is_error"))


def digest(row: dict, m) -> dict:
    """The row as a learner reads it first (`transcript_read.read`'s `shape`): see `TOOL_CLIP`."""
    if _is_error(m):
        row["error"] = True
    if m.role in (Message.TOOL_USE, Message.TOOL_RESULT):
        return _fit(_clip(row, ERROR_CLIP if row.get("error") else TOOL_CLIP))
    return _fit(_clip(row, TEXT_CLIP))


def whole(row: dict, m) -> dict:
    """The row whole, cut only where one row alone would overflow a call."""
    if _is_error(m):
        row["error"] = True
    return _fit(row)


#: Why a served read is still unconfirmed (`BrainRunRead.unconfirmed`), kept as it happens so nobody has to work it out
#: later: nothing was asked since it was served, or what the first call that passed it by carried instead of its
#: position. "" is confirmed, or a read from before reasons were kept. `health.WHY` says each in words.
WAITING, RESTARTED, REPEATED, SKIPPED, UNKNOWN, REREAD = ("waiting", "restarted", "repeated", "skipped", "unknown",
                                                         "reread")


def acknowledge(run: BrainRun, *, after: int | None = None, index: int | None = None, sources=None) -> int:
    """Mark served reads received: those of the page whose position (`next_after`, and `next_index` when it set one)
    the caller passed back, or the `sources` an emit quoted. Only a call that carries what that page handed out shows
    it arrived: a retry from the start, or a read of some other source, does not. Returns how many were marked."""
    reads = BrainRunRead.objects.filter(run=run)
    if sources is not None:
        # A quote shows the source arrived, not that its latest part did.
        page = reads.filter(source_id__in=list(sources), received=False)
    elif after is None:
        return 0
    else:
        page = reads.filter(page_after=after, page_index=index)
        if index is None and not page.exists():
            # A run leaving a long source part-read carries `after` alone. Only that page handed it out, so it arrived,
            # and with it whatever the page served whole. A later part (already received) stays unproven.
            page = reads.filter(page_after=after, received=False)
    return page.update(received=True, received_through=F("through"), unconfirmed="")


def _passed_by(run: BrainRun, after: int, index: int | None, confirmed: int, known: bool) -> None:
    """Keep why the pages this call did not confirm are unconfirmed: the first call to pass a page by says it."""
    if confirmed:
        why = SKIPPED
    elif not after and index is None:
        why = RESTARTED
    else:
        why = REPEATED if known else UNKNOWN
    BrainRunRead.objects.filter(run=run, received=False, unconfirmed=WAITING).update(unconfirmed=why)


def _confirm(run: BrainRun, after: int, index: int | None) -> None:
    """The caller carried a position: the page that handed it out arrived, and any other still waiting was passed by."""
    page = BrainRunRead.objects.filter(run=run, page_after=after)
    known = page.exists()                               # handed out by this run, whichever part of a long source
    fresh = page.filter(received=False).exists()
    marked = acknowledge(run, after=after, index=index)
    _passed_by(run, after, index, marked if fresh else 0, known)


def unconfirmed(run: BrainRun, served=()) -> list[int]:
    """The sources this run was served and has not shown to have arrived, leaving out those in the answer being built
    (`served`). A call confirms one page, so of several sent at once only one is: the run is told of the rest while it
    can still pass their positions back, or name them to be served again (`_set_aside`)."""
    return list(BrainRunRead.objects.filter(run=run, received=False).exclude(source_id__in=list(served))
                .order_by("source_id").values_list("source_id", flat=True))


def read_whole(run: BrainRun, *, source: int, index: int | None = None, after: int = 0, turn_id: str = "") -> dict:
    """A closer look at a source this run already read: its rows after `index`, whole (`whole`), up to a call's
    worth (the source's own `next_index` reads on). It serves nothing new to the run (no source is added, the budget
    is untouched) but is recorded like any read. It leaves the run's reading where it was: `next_after` echoes the
    caller's `after` and the answer carries no top-level `next_index`, so a run that passes the answer's position
    back, as the loop does, neither loses its last page nor asks for the wrong source."""
    if (learning_reads.run_refusal(run.capability, run.subject, run.scope) or not run.capability.enabled
            or run.state != BrainRun.OPEN):
        raise NotReadingError("this run may not read")
    if not BrainRunRead.objects.filter(run=run, source_id=source).exists():
        raise NotDueError(f"source {source} is not one this run has read: read it first, then look closer")
    acknowledge(run, after=after)                       # carrying the loop's position shows its last page arrived
    src = eligible_for(run).filter(pk=source).select_related("session").first()
    if src is None:
        raise NotDueError(f"source {source} is no longer open to this run")
    view = view_of(run)
    got = transcript_read.read(src.session, view=view, scrub=True, after=index, max_chars=MAX_CHARS, shape=whole,
                               measure=sent_size)
    readers.record_read(reader=None, capability=run.capability.slug, purpose=run.purpose, session=src.session,
                        sources=[src], turn_id=turn_id)
    left = budget.run_left(run)
    return {"run": run.pk, "learner": run.capability.slug, "purpose": run.purpose, "subject_type": run.subject_type,
            "subject": run.subject, "view": view, "next_after": max(0, after), "next_index": None, "done": False,
            "revoked": [], "unconfirmed": unconfirmed(run), "budget": _budget(run, left, ""),
            "sources": [{"source": src.pk, "kind": src.kind, "workspace": src.workspace_id,
                         "title": redact.redact_text(src.session.title or "")[0], "started_at": src.session.created_at,
                         "messages": got.messages, "truncated": got.truncated, "next_index": got.next_after,
                         "whole": True, "directives": _directives(run, src),
                         "projects": tied_to(run, src), "provenance": provenance.of(src.session)}]}


def _set_aside(run: BrainRun, source: int) -> tuple[bool, int | None]:
    """Whether this run may be served `source` again: it left it part-read, or never showed it arrived. And the row to read on after: the last one shown to have arrived, or,
    when none was, where this run's read of it began (None: the start). Being cited changes neither."""
    row = BrainRunRead.objects.filter(run=run, source_id=source).first()
    if row is None:
        return False, None
    if not row.received:
        if _redo(run).filter(source_id=source).exists():
            return True, None
        return True, _clean_reads(run).filter(source_id=source).aggregate(
            m=Max(Coalesce("received_through", "through")))["m"]
    reached = row.received_through if row.received_through is not None else row.through
    unproven = row.through is not None and reached is not None and row.through > reached
    return row.page_index is not None or unproven, reached


def _not_due(run: BrainRun, source: int) -> str:
    """Why `source` is not due, when the cause is that it was read: nothing is lost, so the run skips it."""
    said = f"source {source} is not due for this run"
    if BrainRunRead.objects.filter(run=run, source_id=source).exists():
        return f"{said}: this run has read it to its end"
    if _clean_reads(run).filter(source_id=source).exists():
        return f"{said}: another run of this learner has read it, so nothing is lost; skip it"
    return said


def read_next(run: BrainRun, *, after: int = 0, limit: int = MAX_SOURCES, turn_id: str = "",
              index: int | None = None, source: int | None = None) -> dict:
    """Serve the next sources due (best first: `ordered`), or the one due source named by `source` (`NotDueError`
    when it is not due; one this run left part-read is read on from where it stopped, and one whose answer never
    arrived is served again, `_set_aside`), and record them, with how far each was read (`BrainRunRead.through`). `next_after` is what to pass back; `done` says nothing is left. A source larger than a whole call is served in parts: its last part's `next_index` (and the
    response's) is what to pass as `index`, with `next_after`, to read on in it. With a `source` other than that one,
    the position only confirms the page and `source` is served. The caller carries the position:
    reading a source twice discloses nothing new."""
    if (learning_reads.run_refusal(run.capability, run.subject, run.scope) or not run.capability.enabled
            or run.state != BrainRun.OPEN):
        raise NotReadingError("this run may not read")
    _confirm(run, after, index)                         # the caller carried the last page's position: it arrived
    if int(limit) <= 0:
        return _stopped(run, after, budget.run_left(run), why="caller")  # a run stopping before `done`: ack only
    limit = max(1, min(int(limit), MAX_SOURCES))
    left = budget.run_left(run)
    wanted = source
    if index is not None and wanted is not None and wanted != after + 1:
        index = None                                    # the position of the page before; `source` is what comes next
    onward = after + 1 if index is not None else None   # the source read on in, when this call continues one
    if index is None and wanted is not None:
        part_read, index = _set_aside(run, wanted)
        onward = wanted if part_read else None
    if onward is not None:
        limit = 1                                       # the rest of a source already served (and counted)
    elif left["sources"] <= 0:
        return _stopped(run, after, left)
    else:
        limit = 1 if wanted is not None else min(limit, left["sources"])
    view = view_of(run)
    if onward is not None:
        # The rest of a source this run left part-way: the one right past `after`, or one it names.
        page = list(eligible_for(run).filter(pk=onward, pk__in=BrainRunRead.objects.filter(run_id=run.pk)
                                             .values("source_id")).select_related("session")[:1])
        if not page and wanted is not None:
            raise NotDueError(f"source {wanted} is no longer open to this run")
    elif wanted is not None:
        # Any due session, by id: triage orders what is due, it never decides what may be read.
        due = candidates(run)
        page = list(due.filter(pk=wanted).select_related("session")[:1])
        if not page:
            raise NotDueError(_not_due(run, wanted))
        page[0]._triage = next((v for v in verdicts(run, due) if v.source == wanted), None)
    else:
        page = ordered(run, limit)
    served, used, next_index = [], 0, None
    with transaction.atomic():
        for i, source in enumerate(page):
            start = index if index is not None else resume_after(source)
            room = MAX_CHARS - used
            got = transcript_read.read(source.session, view=view, scrub=True, after=start, max_chars=room,
                                       shape=digest, measure=sent_size, skip_repeats=True)
            if not got.messages and start is None and view == transcript_read.OPENING:
                got = _brief(run, source.session, room) or got
            if served and (got.truncated or got.chars > room):
                page = page[:i]                         # the call is full: this one and the rest come next call
                break
            used += got.chars
            through = got.next_after if got.truncated else (got.through if got.through is not None
                                                                    else start if start is not None else -1)
            verdict = getattr(source, "_triage", None)
            row, _ = BrainRunRead.objects.get_or_create(
                run=run, source=source, defaults={"received": False, **(
                    {"triage_score": verdict.score, "triage_reason": verdict.reason} if verdict is not None else {})})
            if through is not None and (row.through is None or through > row.through):
                BrainRunRead.objects.filter(pk=row.pk).update(through=through)
            readers.record_read(reader=None, capability=run.capability.slug, purpose=run.purpose,
                                session=source.session, sources=[source], turn_id=turn_id)
            served.append({"source": source.pk, "kind": source.kind, "workspace": source.workspace_id,
                           "title": redact.redact_text(source.session.title or "")[0],
                           "started_at": source.session.created_at, "messages": got.messages,
                           "truncated": got.truncated, "next_index": got.next_after,
                           "read_before": start if index is None else None, "repeats": got.repeats,
                           "triage": ({"score": verdict.score, "reason": verdict.reason} if verdict is not None
                                      else None),
                           "projects": tied_to(run, source), "provenance": provenance.of(source.session),
                           "directives": _directives(run, source)})
            if got.truncated:                           # larger than a call: the rest of it comes next call
                next_index = got.next_after
                page = page[:i + 1]
                break
        revoked = _deliver_revocations(run)
    many = lanes.asks_many(run)
    shared = (many or run.capability.purpose_class in (PROJECT, SYSTEM)) and run.purpose != JUDGE
    may_name = concerns.named_in(page) if shared and served else {}
    for row in served:
        row["may_name"] = may_name.get(row["source"], [])
    if many and served:
        touched = concerns.touched_by(page, may_name)
        for row in served:
            row["touched"] = touched.get(row["source"], [])
    if next_index is not None:
        last = page[-1].pk - 1                          # read on in the same source
    else:
        last = page[-1].pk if page else after
    if served:
        # What this page hands out is what acknowledges it: the next call passing it back shows it arrived.
        BrainRunRead.objects.filter(run=run, source_id__in=[x["source"] for x in served]).update(
            page_after=last, page_index=next_index)
        BrainRunRead.objects.filter(run=run, source_id__in=[x["source"] for x in served], received=False).update(
            unconfirmed=WAITING)
    left = budget.run_left(run)
    stopped = "sources" if left["sources"] <= 0 and next_index is None else ""
    # `done` only on an answer that serves nothing, so the caller always asks once past its last page: that ask is
    # what acknowledges the last page.
    out = {"run": run.pk, "learner": run.capability.slug, "purpose": run.purpose,
           "subject_type": run.subject_type, "subject": run.subject, "sources": served, "view": view,
           "next_after": last, "next_index": next_index,
           "done": not served and (bool(stopped) or (next_index is None and not candidates(run).exists())),
           "revoked": revoked, "unconfirmed": unconfirmed(run, [x["source"] for x in served]),
           "budget": _budget(run, left, stopped)}
    if run.purpose == JUDGE and run.subject_type == "project":
        out["project"] = _project_context(run)
    return out


def _budget(run: BrainRun, left: dict, stopped: str) -> dict:
    lim = budget.limits(run.target)
    return {"max_sources_per_run": lim.max_sources_per_run, "max_outputs_per_run": lim.max_outputs_per_run,
            "sources_left": left["sources"], "outputs_left": left["outputs"], "stopped": stopped}


def _stopped(run: BrainRun, after: int, left: dict, why: str = "sources") -> dict:
    """Nothing more is served, and the run is told so (`done`, `budget.stopped`): its budget of sessions is spent
    (`sources`), or the run asked with `limit` 0 because it stops reading before `done` (`caller`). That ask carries
    the last page's position, which is what counts that page as read."""
    with transaction.atomic():
        revoked = _deliver_revocations(run)
    return {"run": run.pk, "learner": run.capability.slug, "purpose": run.purpose, "subject_type": run.subject_type,
            "subject": run.subject, "sources": [], "view": view_of(run), "next_after": after, "next_index": None,
            "done": True, "revoked": revoked, "unconfirmed": unconfirmed(run), "budget": _budget(run, left, why)}


def _deliver_revocations(run: BrainRun) -> list[int]:
    """The sources removed since this feature learned from them for this run's subject, told once: what it derived
    from them is gone (the cascade withdrew it) and is not to be relied on or rebuilt from memory. Ids only, and
    never a source another subject's runs read."""
    ours = BrainRunRead.objects.filter(run__capability_id=run.capability_id, run__subject_type=run.subject_type,
                                       run__subject=run.subject).values("source_id")
    rows = list(RevocationNotice.objects.filter(capability_slug=run.capability.slug, delivered_at__isnull=True,
                                                source_id__in=ours)
                .order_by("pk").values_list("pk", "source_id")[:200])
    if rows:
        RevocationNotice.objects.filter(pk__in=[pk for pk, _ in rows]).update(delivered_at=timezone.now())
    return sorted({sid for _, sid in rows})
