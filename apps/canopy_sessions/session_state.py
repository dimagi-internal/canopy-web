"""What a session is doing right now — the one answer the session list, the
supervisor feed, Home, a stop-everything and the chat socket's snapshot read.

A session is RUNNING when either

* a turn that drives it (`staleness.driving_turns`) is claimed or running on a
  runner that is still there — the turn-side fact `harness.turn_status` reads as
  WORKING, true on every runner, cloud included; or
* its engine reports it working (`transcript_read.is_session_running`) — the only
  evidence for work no turn owns: a person typing straight into emdash, or an
  agent that kept working after its fire-and-continue turn finished. Only a runner
  that reports the engine's flag (the laptop) can answer this one.

Its ACTIVITY is `blocked` while a dialog is up, else `working` while running,
else `idle` — the same three values the runner's live `session.activity` frames
carry, so a snapshot can replace whatever a client last heard.

Two counts say what kind of running it is, for a list to show without opening the
session: `queued_turns`, the turns that drive it still waiting to be claimed (a
message sent while it works, or a session waiting for a runner), and
`subagents_running`, its subagents the runner reports as running — counted only
while the session itself is running, since a box stops reporting a session that
ended and its last report would otherwise read as work forever.
"""
from __future__ import annotations

from django.db.models import Count, Exists, IntegerField, Q, Subquery
from django.db.models.functions import Coalesce

from apps.harness.models import Runner, Turn
from apps.harness.session_ownership import MANAGED

from . import reopened, staleness, transcript_read
from .models import Session
from .serializers import pending_menu

WORKING = "working"
BLOCKED = "blocked"
IDLE = "idle"

#: A turn in these states is producing in its session (NEEDS_HUMAN is blocked on a
#: person, which the dialog answers).
IN_FLIGHT = (Turn.CLAIMED, Turn.RUNNING)


def _working_turns():
    return (staleness.driving_turns().filter(status__in=IN_FLIGHT, rides_turn__isnull=True)
            .order_by("-claimed_at"))


def with_state(sessions):
    """`sessions` annotated for `is_running` and the feed: `_working_runner_id` (the
    runner holding the newest in-flight turn that drives each, or None) and
    `_turn_open` (a turn that drives it is queued or in flight) and `_queued_turns`
    (how many of those are still queued)."""
    queued = (staleness.driving_turns().filter(status=Turn.QUEUED).order_by()
              .values("status").annotate(n=Count("pk")).values("n")[:1])
    return sessions.annotate(
        _working_runner_id=Subquery(_working_turns().values("claimed_by_id")[:1]),
        _turn_open=Exists(staleness.driving_turns().filter(status__in=Turn.NON_TERMINAL)),
        _queued_turns=Coalesce(Subquery(queued, output_field=IntegerField()), 0),
    )


def prime_state(rows) -> list:
    """`rows` (sessions in hand, each with its `runner_binding` read), each given what
    `with_state` annotates — `_working_runner_id`, `_turn_open`, `_queued_turns` — from ONE
    read of the turns still open that drive any of them. `with_state` asks three correlated
    subqueries of every row; the session list ranks hundreds of rows on them, and on prod
    that query was the list's slowest (a bitmap scan of the turn table per row per subquery).
    Open turns are few, so one read of them answers every row, with the same rule
    (`staleness.driving_q`)."""
    rows = list(rows)
    if not rows:
        return rows
    by_pk = {s.pk: s for s in rows}
    keyed: dict = {}  # (agent id, binding key) -> the sessions an agent turn with that key drives
    for s in rows:
        binding = getattr(s, "runner_binding", None)
        key = binding.session_key if binding is not None else ""
        if s.agent_id is not None and key:
            keyed.setdefault((s.agent_id, key), []).append(s.pk)
    q = Q(chat_session_id__in=list(by_pk)) | Q(canopy_session_id__in=list(by_pk))
    if keyed:
        q |= Q(agent_id__in={a for a, _ in keyed}, session_key__in={k for _, k in keyed})
    state = {pk: [False, 0, None, None] for pk in by_pk}  # open, queued, (claimed_at, runner) newest working
    for chat, canopy, agent, key, status, runner, claimed_at, rides in (
            Turn.objects.filter(q, status__in=Turn.NON_TERMINAL)
            .values_list("chat_session_id", "canopy_session_id", "agent_id", "session_key", "status",
                         "claimed_by_id", "claimed_at", "rides_turn_id")):
        driven = {pk for pk in (chat, canopy) if pk in by_pk}
        if key:
            driven.update(keyed.get((agent, key), ()))
        for pk in driven:
            st = state[pk]
            st[0] = True
            if status == Turn.QUEUED:
                st[1] += 1
            if status in IN_FLIGHT and rides is None and (st[2] is None or (claimed_at and claimed_at > st[2])):
                st[2], st[3] = claimed_at or st[2], runner
    for pk, (open_, queued, _, runner) in state.items():
        s = by_pk[pk]
        s._turn_open, s._queued_turns, s._working_runner_id = open_, queued, runner
    return rows


_UNSET = object()


def _working_runner_id(session):
    if hasattr(session, "_working_runner_id"):
        return session._working_runner_id
    return (staleness.driving_turns_of(session).filter(status__in=IN_FLIGHT, rides_turn__isnull=True)
            .order_by("-claimed_at").values_list("claimed_by_id", flat=True).first())


def turn_in_flight(session, binding=_UNSET) -> bool:
    """A turn that drives `session` is claimed or running on a runner that is still
    reachable. A turn on a box that stopped heartbeating is PAUSED, not working
    (`turn_status.runner_gone`)."""
    if binding is _UNSET:
        binding = getattr(session, "runner_binding", None)
    rid = _working_runner_id(session)
    if rid is None:
        return False
    if binding is not None and binding.runner_id == rid:
        runner = binding.runner
    elif hasattr(session, "_working_runner"):
        runner = session._working_runner
    else:
        runner = Runner.objects.filter(pk=rid).first()
    return runner is not None and runner.is_reachable


def prime_working_runners(rows) -> list:
    """`rows`, each carrying the runner its in-flight turn is on (`_working_runner`),
    read in ONE query for the page. `turn_in_flight` otherwise reads it row by row,
    and the session list (up to 500 rows, once per organisation) is canopy-web's
    most-called slow request."""
    rows = list(rows)
    # The annotation is a raw subquery value (a UUID's text on SQLite), so key both
    # sides by the pk field's own Python value.
    pk = Runner._meta.pk.to_python
    ids = {pk(s._working_runner_id) for s in rows if getattr(s, "_working_runner_id", None) is not None}
    found = Runner.objects.in_bulk(ids) if ids else {}
    for s in rows:
        rid = getattr(s, "_working_runner_id", None)
        if rid is not None:
            s._working_runner = found.get(pk(rid))
    return rows


#: A child's turn in these states means it is still on its parent's work (NEEDS_HUMAN
#: is the child's own dialog: that child is somebody's move, not its parent's wait).
CHILD_WORKING = (Turn.QUEUED, Turn.CLAIMED, Turn.RUNNING)


def prime_children_working(rows) -> list:
    """`rows`, each given `_children_working`: how many of its managed children
    (`parent_session` it, `ownership=managed`) are open — not archived, settled or
    reaped, nor taken up by somebody else after a close (`reopened`) — with a turn that drives them queued or in flight. ONE query for the page.
    A parent whose agent ended its turn to wait on these is working, not the person's
    move (`feed.move_of`)."""
    rows = list(rows)
    if not rows:
        return rows

    counts = dict(
        Session.objects.filter(parent_session_id__in=[s.pk for s in rows], ownership=MANAGED)
        .filter(~reopened.by_others_q())
        .exclude(status=Session.ARCHIVED).exclude(reap_state__in=("settled", "reaped"))
        .filter(Exists(staleness.driving_turns().filter(status__in=CHILD_WORKING)))
        .order_by().values("parent_session_id").annotate(n=Count("pk"))
        .values_list("parent_session_id", "n"))
    for s in rows:
        s._children_working = counts.get(s.pk, 0)
    return rows


def prime_asked_parent(rows) -> list:
    """`rows` (with `_newest_turn_at`), each given `_asked_parent`: it is a managed child
    whose latest report to its parent, made since its newest turn started, says it is
    `blocked`, and that parent is there to act on it: not archived, settled or reaped, and
    not reported final itself since. At most ONE query for the page, none when no row
    reported blocked."""
    from . import lineage, lineage_api, ownership  # noqa: PLC0415 — they import session_state at load

    rows = list(rows)
    asked = {}
    for s in rows:
        s._asked_parent = False
        reports = (s.metadata or {}).get(lineage.REPORTS_KEY) or []
        if s.ownership != ownership.MANAGED or not s.parent_session_id or not reports:
            continue
        at, newest = reports[-1].get("at") or 0, getattr(s, "_newest_turn_at", None)
        if reports[-1].get("kind") == lineage_api.BLOCKED and (newest is None or at >= newest.timestamp()):
            asked[s.pk] = at
    if not asked:
        return rows
    parents = dict(
        Session.objects.filter(pk__in={s.parent_session_id for s in rows if s.pk in asked})
        .exclude(status=Session.ARCHIVED).exclude(reap_state__in=("settled", "reaped"))
        .values_list("pk", "reported_back_at"))
    for s in rows:
        if s.pk in asked and s.parent_session_id in parents:
            ended = parents[s.parent_session_id]
            s._asked_parent = ended is None or ended.timestamp() < asked[s.pk]
    return rows


def engine_running(binding) -> bool:
    """Its engine reports it working (the module docstring's second leg)."""
    return transcript_read.is_session_running(binding)


def is_running(session, binding=_UNSET) -> bool:
    """Is this session working right now (the module docstring)."""
    if binding is _UNSET:
        binding = getattr(session, "runner_binding", None)
    return turn_in_flight(session, binding) or engine_running(binding)


def turn_open(session) -> bool:
    """A turn that drives `session` is queued or in flight."""
    if hasattr(session, "_turn_open"):
        return bool(session._turn_open)
    return staleness.driving_turns_of(session).filter(status__in=Turn.NON_TERMINAL).exists()


def queued_turns(session) -> int:
    """How many turns that drive `session` are queued, not yet claimed."""
    if hasattr(session, "_queued_turns"):
        return int(session._queued_turns or 0)
    return staleness.driving_turns_of(session).filter(status=Turn.QUEUED).count()


def subagents_running(binding, *, running: bool) -> int:
    """How many of the session's subagents are running (the module docstring: only
    while the session is)."""
    if not running or binding is None:
        return 0
    return sum(1 for s in (binding.subagents or [])
               if isinstance(s, dict) and s.get("state") == "running")


def activity(session, binding=_UNSET) -> str:
    """`blocked` | `working` | `idle` (the module docstring)."""
    if binding is _UNSET:
        binding = getattr(session, "runner_binding", None)
    if pending_menu(session) is not None:
        return BLOCKED
    return WORKING if is_running(session, binding) else IDLE
