"""What an agent already has open on the thing a new turn is about.

Two dispatches of one pull request used to become two sessions that never heard of each
other. `POST /api/harness/turns/` answers with the agent's open work naming the same
pull request, issue or board task (`TurnEnqueuedOut.also_open`), so whoever dispatched can join
that session or cancel this turn. It tells; it never refuses.

* **Same thing** is a reference both prompts hold: a GitHub pull request or issue (its URL
  or `repo#123`), or a board task's key. Alike wording is not one.
* **Open** is a turn that has not ended, or one of the last day whose session is not archived.
* **Only what the caller may read**: a turn whose content the caller may not read
  (`turn_access.can_read_turn_content`) is left out whole, a sensitive one always, so its
  existence is not told either.
"""
from __future__ import annotations

import datetime as dt
import re

from django.db.models import Q
from django.utils import timezone

from . import turn_access
from .models import Turn

#: How long after it started a finished turn's unarchived session still counts as open.
RECENT = dt.timedelta(hours=24)
#: The most recent turns looked through, and the most sessions told of.
LOOKED_AT, TOLD = 200, 5

_GITHUB = re.compile(r"github\.com/[\w.-]+/([\w.-]+)/(?:pull|issues)/(\d+)|(?<![\w.-])([\w.-]{1,100})#(\d+)\b")
_TASK = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d{1,9}\b")


def _named(prompt: str) -> tuple[set[str], set[str]]:
    """The pull requests and issues a prompt names (`repo#123`), and what may be task keys."""
    refs = {f"{(m[1] or m[3]).lower()}#{m[2] or m[4]}" for m in _GITHUB.finditer(prompt or "")}
    return refs, set(_TASK.findall(prompt or ""))


def also_open(turn: Turn, user) -> list[dict]:
    """The same agent's other open work on what `turn` names, newest first, one row a session."""
    from apps.agents.models import AgentTask  # noqa: PLC0415 — agents imports this package

    refs, keys = _named(turn.prompt)
    if keys:  # only a real task's key is one ("UTF-8" is not)
        keys = set(AgentTask.objects.filter(key__in=keys).values_list("key", flat=True))
    agent = turn.acting_agent
    if agent is None or not (refs or keys):
        return []
    open_session = (Q(chat_session__isnull=False, chat_session__status="active")
                    | Q(canopy_session__isnull=False, canopy_session__status="active"))
    rows = (Turn.objects.filter(Q(agent=agent) | Q(chat_session__agent=agent))
            .filter(Q(status__in=Turn.NON_TERMINAL) | Q(created_at__gte=timezone.now() - RECENT) & open_session)
            .exclude(pk=turn.pk)
            .select_related("agent", "chat_session", "canopy_session", "claimed_by", "raised_from_task__project")
            .order_by("-created_at")[:LOOKED_AT])
    own = turn.parent_session_id  # the conversation dispatching is not a surprise to itself
    memo: dict = {}
    out, seen = [], set()
    for row in rows:
        session = row.chat_session or row.canopy_session
        if session is not None and (session.pk == own or session.pk in seen):
            continue
        their_refs, their_keys = _named(row.prompt)
        shared = sorted(refs & their_refs) + sorted(keys & their_keys)
        if not shared or not turn_access.can_read_turn_content(user, row, memo):
            continue
        if session is not None:
            seen.add(session.pk)
        out.append({"turn_id": row.pk, "status": row.status, "about": shared, "created_at": row.created_at,
                    "canopy_session_id": session.pk if session is not None else None})
        if len(out) == TOLD:
            break
    return out
