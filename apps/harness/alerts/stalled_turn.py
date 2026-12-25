"""Alert source `stalled_turn`: a turn its runner still holds, on which nothing has happened
for `QUIET_AFTER`.

A turn has no time limit, on purpose: agent turns run for hours, and a cap killed working
ones. Its lease is renewed for as long as the runner's process holds it, which says the
process is there, not that the agent is getting anywhere. So a turn whose agent hung (a tool
call that never came back) reads `running` for days, `feed.move_of` calls it working, and
whoever was promised something by it hears nothing. A hang cannot report itself; this does.

IT ONLY SAYS SO. The turn, its lease and its process are left exactly as they are: silence is
evidence, not proof, and a person who opens the session can tell a hang from slow work and
stop it there.

WHAT COUNTS AS PROGRESS (`quiet_since`, the newest of): the agent's words and tool calls in the
turn's ledger, the end of a wait on a person (`session_sync.ASK_ENDED`: hours on an unanswered
card are the person's, and the answered command has only just begun), a transcript row nobody
typed, what the box reports of the session's transcript
(a laptop), and its subagents' (they write to files of their own). Not the lease, the runner's
own notes (`lifecycle`: a restart that took the turn over says nothing about the agent), nor a
person's message: chasing a hung turn must not reset its clock.

NOT A STALL: a turn waiting on a person (a dialog, a question), a job (no agent, and a time
limit of its own), a message riding another turn, a person's own Claude Code window
(`ORIGIN_LOCAL`), and a turn on a runner that is gone (the lease sweep ends that one).

WHO IS TOLD, once per stall: the session's owner, i.e. who started it; for one an agent
dispatched, the person that work is for; else who answers for the agent. It closes by itself
when the turn moves or ends, and a second stall of the same turn is told again (the fingerprint
is when it went quiet).
"""
from __future__ import annotations

import datetime as dt
import logging

from django.db.models import Max
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.agents.models import Agent
from apps.attention.alerts import DISMISS, Action, Raise
from apps.canopy_sessions import serializers
from apps.canopy_sessions.models import Message
from apps.harness import sensitivity, turn_asker
from apps.harness.models import Turn
from apps.harness.session_sync import ASK_ENDED
from apps.push.services import agent_audience, can_open

logger = logging.getLogger(__name__)

KIND = "stalled_turn"
SEVERITY = "action"
HANDLER = "source"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = (DISMISS.id,)

#: Quiet this long is a stall. Claude Code ends a foreground command at 10 minutes, so a long
#: build or test run cannot be silent for longer; the longest healthy silence measured was 20
#: minutes (a laptop chat, whose tool calls are not in the ledger). Three times that.
QUIET_AFTER = dt.timedelta(minutes=60)
#: Turns looked at per pass, oldest first: a safety cap, far above what runs at once.
PER_TICK = 500

#: Ledger events only an agent at work leaves.
_WORK_EVENTS = ("assistant", "tool_start", "tool_end", "question", "error")
#: Tools that wait for a person, for as long as the person takes.
_ASKS_A_PERSON = ("AskUserQuestion", "ExitPlanMode")


def _held(now):
    """Turns with an agent in them that a runner claimed long enough ago to have stalled."""
    return (Turn.objects.filter(status__in=(Turn.CLAIMED, Turn.RUNNING), claimed_at__lte=now - QUIET_AFTER,
                                claimed_by__isnull=False, rides_turn__isnull=True, job="")
            .exclude(origin=Turn.ORIGIN_LOCAL)
            .select_related("agent__owner", "chat_session__agent__owner", "chat_session__created_by",
                            "chat_session__runner_binding", "canopy_session__agent__owner",
                            "canopy_session__created_by", "canopy_session__runner_binding",
                            "claimed_by", "initiator_user")
            .order_by("claimed_at")[:PER_TICK])


def _session(turn: Turn):
    return turn.chat_session or turn.canopy_session


def _stamp(value) -> dt.datetime | None:
    """A runner's ISO time, or None for anything else."""
    try:
        at = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return timezone.make_aware(at, dt.UTC) if at is not None and timezone.is_naive(at) else at


def _ask_ended_at(turn: Turn) -> dt.datetime | None:
    return (turn.events.filter(kind="lifecycle", payload__event=ASK_ENDED)
            .aggregate(m=Max("ts"))["m"])


def _last_work(turn: Turn):
    return turn.events.filter(kind__in=_WORK_EVENTS).order_by("-seq").first()


def _doing(turn: Turn, since: dt.datetime, *, words: bool) -> str:
    """What the record says the agent was doing when it went quiet, in a sentence or two.
    `words` False leaves out the step's own description (the reader may not read the session)."""
    at = f"{since:%H:%M} UTC on {since:%a %d %b}"
    last = _last_work(turn)
    if last is None:
        return f"It started at {at} and has done nothing since."
    if last.kind != "tool_start":
        return f"It finished its last step at {at} and has not started another."
    step = ""
    session = _session(turn)
    if words and session is not None:
        row = (Message.objects.filter(session=session, role=Message.TOOL_USE,
                                      content__id=(last.payload or {}).get("id") or "")
               .order_by("-turn_index").first())
        given = ((row.content or {}).get("input") or {}) if row is not None else {}
        step = str(given.get("description") or "").strip()[:160] if isinstance(given, dict) else ""
    step = f"one step, “{step}”," if step else "one step"
    ended = _ask_ended_at(turn)
    if ended is not None and ended > last.ts:
        return (f"It is still on {step} with no result. It had asked a person about it, and that wait "
                f"ended at {at}.")
    return f"It is still on {step} with no result since {at}."


def quiet_since(turn: Turn) -> dt.datetime:
    """When the agent last did anything in `turn` (the module docstring's list), or when it started."""
    times = [turn.claimed_at, turn.started_at, _ask_ended_at(turn),
             turn.events.filter(kind__in=_WORK_EVENTS).aggregate(m=Max("ts"))["m"]]
    session = _session(turn)
    if session is not None:
        times.append(Message.objects.filter(session=session).exclude(role__in=(Message.USER, Message.SYSTEM))
                     .aggregate(m=Max("created_at"))["m"])
        binding = getattr(session, "runner_binding", None)
        if binding is not None:
            times.append(binding.last_interacted_at)
            times += [_stamp(s.get("updated_at")) for s in binding.subagents or [] if isinstance(s, dict)]
    return max(t for t in times if t is not None)


def _waits_on_a_person(turn: Turn) -> bool:
    session = _session(turn)
    if session is not None and serializers.pending_menu(session) is not None:
        return True
    last = _last_work(turn)
    return (last is not None and last.kind == "tool_start"
            and (last.payload or {}).get("name") in _ASKS_A_PERSON)


def _owner(turn: Turn):
    """(who to tell, whether they may open the session); (None, False) when nobody answers for it."""
    session, agent = _session(turn), turn.acting_agent
    answerable = agent_audience(agent) if agent is not None else []
    candidates = [session.created_by if session is not None else None, turn_asker.accountable_person(turn),
                  *answerable]
    people = [u for u in candidates if u is not None and u.is_active
              and not Agent.objects.filter(user_id=u.pk).exists()]
    if session is not None:
        for user in people:
            if can_open(user, session):
                return user, True
    # Nobody behind it may read it (someone outside asked): who runs the agent hears that it
    # stalled, and nothing of the conversation.
    return next((u for u in people if u in answerable), None), False


def _raise(turn: Turn, since: dt.datetime) -> Raise | None:
    user, opens = _owner(turn)
    session, agent = _session(turn), turn.acting_agent
    workspace = session.workspace_id if session is not None else turn.tenant_slug
    if user is None or not workspace:
        logger.warning("stalled_turn: turn %s is quiet since %s and nobody answers for it", turn.pk, since)
        return None
    name = agent.name if agent is not None else "An agent"
    words = opens and not sensitivity.is_sensitive(turn)
    title = (session.title or "").strip()[:120] if words else ""
    where = f" in the session “{title}”" if title else ""
    url = (f"/w/{session.workspace_id}/sessions/{session.pk}" if opens
           else f"/w/{workspace}/agents/{agent.slug}")
    todo = ("Open it. If it is stuck, press Stop and send a message to carry on. If someone is waiting for this, "
            "tell them it is late." if opens else
            f"Look at {name}'s runs, and stop this one if it is stuck.")
    return Raise(
        subject_key=f"turn:{turn.pk}",
        workspace=workspace,
        title=f"{name} may be stuck: nothing has happened for over an hour",
        url=url,
        scopes=(f"workspace:{workspace}", f"runner:{turn.claimed_by_id}",
                *([f"agent:{agent.slug}"] if agent is not None else []),
                *([f"session:{session.pk}"] if session is not None else [])),
        body=(f"It still looks busy{where}. {_doing(turn, since, words=words)} "
              f"Canopy has not stopped it.\n\n{todo}"),
        details=f"Quiet since {since:%H:%M} UTC on {since:%a %d %b}, on {turn.claimed_by.name}. Turn {turn.pk}.",
        fingerprint=since.isoformat(),
        handler_user=user.pk,
    )


def reconcile(now) -> list[Raise]:
    raises = []
    for turn in _held(now):
        try:
            if not turn.claimed_by.is_reachable:
                continue
            since = quiet_since(turn)
            if now - since < QUIET_AFTER or _waits_on_a_person(turn):
                continue
            raised = _raise(turn, since)
        except Exception:  # noqa: BLE001 — one turn must not hide the rest
            logger.exception("stalled_turn: could not look at turn %s", turn.pk)
            continue
        if raised is not None:
            raises.append(raised)
    return raises


def actions(alert, user) -> list[Action]:
    """The person told, alone: open it, or dismiss it."""
    if alert.handler_user_id is None or alert.handler_user_id != getattr(user, "pk", None):
        return []
    return [Action("open", "Open it", False, href=alert.url), DISMISS]


def perform(alert, user, action_id) -> None:
    raise ValueError(f"stalled_turn has no handler for {action_id!r}")
