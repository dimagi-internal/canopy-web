"""Whether a session's work was last asked for by email, and on which thread its answer goes.

What an agent writes in such a session is mailed to nobody. A message canopy starts a turn with there (the end of a wait,
`pr_watches`; what became of an approval, `approvals.asker`) says so, or the answer stays where its person never looks.
"""
from __future__ import annotations

import re

from django.db.models import Q

from apps.harness import initiator as who
from apps.harness.models import Turn

from . import staleness
from .models import Session

_THREAD = re.compile(r"[\w-]{1,100}")
#: Turns that ask for nothing new: canopy's own messages, and a report a child sent in (`staleness.person_turn_q`).
_NOT_AN_ASK = (Q(initiator_kind=who.SYSTEM) | Q(initiator_via__startswith="report_back")
               | Q(origin_ref__has_key=who.WRITTEN_BY))


def thread_of(session: Session) -> str:
    """The mail thread `session` answers on: its newest, when what was last asked there came by email. "" once somebody has
    written in the session itself, or a program has."""
    turns = staleness.driving_turns_of(session).order_by("-created_at")
    last = turns.exclude(_NOT_AN_ASK).first()
    if last is None or not (last.origin == Turn.ORIGIN_EMAIL or last.initiator_via == "email"):
        return ""
    mail = turns.filter(origin=Turn.ORIGIN_EMAIL).first()
    ref = mail.origin_ref if mail is not None and isinstance(mail.origin_ref, dict) else {}
    thread = str(ref.get("thread_id") or "")
    return thread if _THREAD.fullmatch(thread) else ""


def answer_on(session: Session) -> str:
    """The sentence for canopy's message, or ""."""
    if not (thread := thread_of(session)):
        return ""
    return (f" This work was asked for by email (thread {thread}), and what you write here is not mailed to anyone: what "
            "you have to tell them goes in a reply on that thread.")
