"""What an agent already has open on the thing a new turn is about.

Without this, two dispatches of one pull request are two sessions that never hear of each
other. `POST /api/harness/turns/` answers with the agent's open work naming the same
pull request, issue or board task (`TurnEnqueuedOut.also_open`), so whoever dispatched can join
that session or cancel this turn. It tells; it never refuses.

The sessions themselves hear it too (`line_for`): the caller envelope of every turn names the other open sessions on
what its session is about, and the canopy plugin prints that beside the prompt. So the older one learns of the newer
at its next message, and an idle one is never woken for it.

* **Same thing** is a reference both turns hold: a GitHub pull request or issue (its URL
  or `repo#123`), or a board task: its key or the agent's own short number for it (`T27`) in the
  prompt, or the card the turn was dispatched on (`Turn.task_ext_ids`), found as `services.get_task` finds it: by key
  or number in either case, the agent's own cards first, then one it is assigned. Alike wording is not one.
* **Open** is a turn that has not ended, or one of the last day whose session is not archived.
* **Only what the caller may read**: a turn whose content the caller may not read
  (`turn_access.can_read_turn_content`) is left out whole, a sensitive one always, so its
  existence is not told either.
"""
from __future__ import annotations

import datetime as dt
import re

from django.db.models import Q
from django.db.models.functions import Upper
from django.utils import timezone

from . import initiator as who
from . import sensitivity, turn_access, turn_asker
from .models import Turn

#: How long after it started a finished turn's unarchived session still counts as open.
RECENT = dt.timedelta(hours=24)
#: The most recent turns looked through, and the most sessions told of.
LOOKED_AT, TOLD = 200, 5
#: `line_for`: the turns of its own session read for what it is about, and the sessions it names.
OWN_TURNS, NAMED = 20, 2

_GITHUB = re.compile(r"github\.com/[\w.-]+/([\w.-]+)/(?:pull|issues)/(\d+)|(?<![\w.-])([\w.-]{1,100})#(\d+)\b")
_TASK = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d{1,9}\b")
#: Not one said to be on somebody's board: "T27 on eva's board" is Eva's.
_SHORT = re.compile(r"(?<![\w-])T\d{1,9}\b(?!-)(?!\s+(?:on|from|of|in)\s+\S+['\u2019]s\b)")


def _cards(cards) -> set[str]:
    return {c.strip().upper() for c in cards or [] if isinstance(c, str) and c.strip()}


def _named(prompt: str, cards) -> tuple[set[str], set[str]]:
    """The pull requests and issues a turn names (`repo#123`), and what may be task keys: in its prompt, or the card
    it was dispatched on."""
    refs = {f"{(m[1] or m[3]).lower()}#{m[2] or m[4]}" for m in _GITHUB.finditer(prompt or "")}
    return refs, set(_TASK.findall(prompt or "")) | _cards(cards)


def _short(prompt: str, cards, *, by_key: bool) -> set[str]:
    """The agent's own task numbers a turn holds: the card it was dispatched on, and those in its prompt, unless that
    names a task by its key (`by_key`): a number beside one may be another board's."""
    return _cards(cards) | (set() if by_key else set(_SHORT.findall(prompt or "")))


def _held(agent, turns) -> list[tuple[set[str], dict[str, str]]]:
    """What each of `turns` ((prompt, cards) pairs) of `agent` is about: pull requests and issues, and board tasks as
    `{key: how that turn named it}`, so nobody is told a key they did not write."""
    from apps.agents.models import AgentTask  # noqa: PLC0415 — agents imports this package

    named = [_named(prompt, cards) for prompt, cards in turns]
    written = set().union(*(keys for _, keys in named))
    if written:  # only a real task's key is one ("UTF-8" is not)
        written = set(AgentTask.objects.filter(key__in=written).values_list("key", flat=True))
    short = [_short(prompt, cards, by_key=bool(written & set(_TASK.findall(prompt or "")))) for prompt, cards in turns]
    key_of = _keys_of(agent, set().union(*short)) if agent is not None and any(short) else {}
    return [(refs, {key_of[n]: n for n in numbers if n in key_of} | {k: k for k in keys & written})
            for (refs, keys), numbers in zip(named, short, strict=True)]


def _subject(agent, turns) -> tuple[set[str], dict[str, str]]:
    """What `turns` of one session are about together (`_held`)."""
    refs, tasks = set(), {}
    for more_refs, more_tasks in _held(agent, turns):
        refs |= more_refs
        tasks |= more_tasks
    return refs, tasks


def _keys_of(agent, short) -> dict[str, str]:
    """`{T number: key}` for the tasks `short` (upper case) names to `agent`: its own, else one it is assigned."""
    from apps.agents.models import AgentTask  # noqa: PLC0415 — agents imports this package

    found: dict[str, str] = {}
    for mine in (Q(created_by_agent=agent), Q(agent=agent)):
        for number, key in (AgentTask.objects.annotate(named=Upper("ext_id")).filter(mine, named__in=short)
                            .exclude(key="").values_list("named", "key")):
            found.setdefault(number, key)
    return found


def also_open(turn: Turn, user) -> list[dict]:
    """The same agent's other open work on what `turn` names, newest first, one row a session."""
    # The conversation dispatching is not a surprise to itself.
    return _open_on(turn, _subject(turn.acting_agent, [(turn.prompt, turn.task_ext_ids)]), [user], own={turn.parent_session_id})


def readers_of(turn: Turn, reader=None) -> list:
    """Everybody who must be able to read a piece of work before `turn`'s envelope names it: the person the turn answers
    to (the agent's own login when nobody asked), the one an agent's dispatch is for, and `reader` when someone else
    reads the envelope. [] tells nothing: also for a turn scoped to one person's sessions, and one whose asker is gone."""
    if turn.capability or turn.initiator_contact_id or sensitivity.is_sensitive(turn):
        return []
    if turn_asker.reads_for_of(turn) is not None or (turn.initiator_kind == who.USER and turn.initiator_user is None):
        return []
    asker = turn.initiator_user or (turn.acting_agent.user if turn.acting_agent is not None else None)
    if asker is None:
        return []
    readers = [asker]
    if isinstance(turn.origin_ref, dict) and turn.origin_ref.get("on_behalf_of"):
        person = turn_asker.asking_person(turn)
        if person is None:
            return []
        readers.append(person)
    if reader is not None and not turn_access.is_own_running_turn(reader, turn):
        readers.append(reader)
    return readers


def line_for(turn: Turn, reader=None) -> str:
    """The other open sessions on what `turn`'s session is about, as one line for its agent ("" for none). Only ones
    the person it answers to may read (the agent's own login when nobody asked), and `reader` when someone else reads
    the envelope. Not the conversation it came from, nor those it started: it hears of these as their parent."""
    session = turn.home_session
    if not (readers := readers_of(turn, reader)):
        return ""
    held, own = [(turn.prompt, turn.task_ext_ids)], {turn.parent_session_id}
    if session is not None:
        own |= {session.pk, session.parent_session_id}
        held += (Turn.objects.filter(Q(chat_session=session) | Q(canopy_session=session),
                                        created_at__gte=timezone.now() - RECENT).exclude(pk=turn.pk)
                    .order_by("-created_at").values_list("prompt", "task_ext_ids")[:OWN_TURNS])
    found = [o for o in _open_on(turn, _subject(turn.acting_agent, held), readers, own=own, children_of=session)
             if o["canopy_session_id"] is not None]
    if not found:
        return ""
    named = " and ".join(f"session {o['canopy_session_id']} on {o['about'][0][:30]}" for o in found[:NAMED])
    more = f", and {len(found) - NAMED} more" if len(found) > NAMED else ""
    return f"you go on: you also have {named}{more}. Settle who does what first"


def _open_on(turn: Turn, subject: tuple[set[str], dict[str, str]], readers, *, own: set, children_of=None) -> list[dict]:
    refs, tasks = subject
    agent = turn.acting_agent
    if agent is None or not (refs or tasks):
        return []
    open_session = (Q(chat_session__isnull=False, chat_session__status="active")
                    | Q(canopy_session__isnull=False, canopy_session__status="active"))
    rows = (Turn.objects.filter(Q(agent=agent) | Q(chat_session__agent=agent))
            .filter(Q(status__in=Turn.NON_TERMINAL) | Q(created_at__gte=timezone.now() - RECENT) & open_session)
            .exclude(pk=turn.pk)
            .select_related("agent", "chat_session", "canopy_session", "claimed_by", "raised_from_task__project")
            .order_by("-created_at")[:LOOKED_AT])
    rows = list(rows)
    held = _held(agent, [(row.prompt, row.task_ext_ids) for row in rows])
    memos: list[dict] = [{} for _ in readers]
    out, seen = [], set()
    for row, (their_refs, their_tasks) in zip(rows, held, strict=True):
        session = row.home_session
        if session is not None and (session.pk in own or session.pk in seen):
            continue
        if children_of is not None and children_of.pk in (row.parent_session_id, session and session.parent_session_id):
            continue
        shared = sorted(refs & their_refs) + sorted(tasks[key] for key in tasks.keys() & their_tasks.keys())
        if not shared or not all(turn_access.can_read_turn_content(user, row, memo)
                                 for user, memo in zip(readers, memos, strict=True)):
            continue
        if session is not None:
            seen.add(session.pk)
        out.append({"turn_id": row.pk, "status": row.status, "about": shared, "created_at": row.created_at,
                    "canopy_session_id": session.pk if session is not None else None})
        if len(out) == TOLD:
            break
    return out
