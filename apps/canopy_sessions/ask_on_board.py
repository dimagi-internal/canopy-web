"""A run nobody attended ended by asking a person something: the question goes on the board, never the session.

A finished run is not handed to anyone. Nobody was talking in it, so "handed to you" would be news to its person, and the
next run of the same schedule would ask the same again in another session. A card is asked once, is answered
where it stands, and is brought up to date by later runs.

* **Its agent puts it there** (`ask`): one turn in the same session, as it alone knows whether a card already asks
  this, and whether its words wait on a person at all. Once (`asked`): after that turn the settle closes the session
  whatever its words say.
* **Canopy files the card** (`file`) where it may start no turn for whoever the run answers to (`pr_watches.refusal`).

The turn has the authority of the run it follows, never more (`pr_watches.accountable`).
"""
from __future__ import annotations

import logging

from django.db import transaction

from apps.harness import initiator as who
from apps.harness.turn_asker import CHILD_NEWS_VIAS
from apps.workspaces.links import scoped_path

from . import pr_watches, send_paths, staleness
from .models import Session

logger = logging.getLogger(__name__)

#: `Turn.initiator_via` of the turn that asks the agent.
VIA = "ask_on_board"

PROMPT = """This run is over, and its last words ask a person something: "{ask}"

Nobody reads a finished run, and canopy closes this session after your reply. So:

1. If a person really has to decide or do something, it belongs on the board, one card for each thing. First look for an \
open card that already asks it, yours or another agent's, and bring that one up to date. Only if there is none, add one: \
the title is the question itself in plain words, it waits on that person, and its text says what you recommend and what \
happens if they do nothing.
2. If it is yours to settle, or it was only a note, no card is needed.

Start no other work and send nobody a message. Reply in one line: the cards' keys, or that nothing needs a person."""


def _newest_work(session: Session):
    """The newest turn that was not canopy's news of a session this one started."""
    return (staleness.driving_turns_of(session).exclude(initiator_via__in=CHILD_NEWS_VIAS)
            .order_by("-created_at").first())


def asked(session: Session) -> bool:
    """Whether its agent was asked already, and nothing has run in it since."""
    turn = _newest_work(session)
    return turn is not None and turn.initiator_via == VIA


def ask(session: Session, words: str) -> str:
    """Start the turn that puts `words` on the board. "" when it started, else why canopy may not."""
    turn = _newest_work(session)
    login = session.agent.user if session.agent_id else None
    if turn is None or login is None:
        return "its agent has no login to work with"
    with transaction.atomic():
        # A send into a closed session would open it again.
        locked = Session.objects.select_for_update(of=("self",)).get(pk=session.pk)
        person = pr_watches.accountable(turn, login)
        why = pr_watches.refusal(locked, person)
        if why is not None:
            return why
        try:
            with transaction.atomic():
                send_paths.send_from("canopy", session=locked, user=person, runner_requirements=(), chat_surface=False,
                                     initiator=who.system(via=VIA, accountable=person), client_id=f"{VIA}-{turn.pk}",
                                     text=PROMPT.format(ask=words))
        except (ValueError, send_paths.NotInIt) as exc:
            return str(exc)
    return ""


def file(session: Session, words: str, person) -> str:
    """Canopy's own card for `words`, waiting on `person`: its key. The same run files it once."""
    from apps.agents import services  # noqa: PLC0415 — agents imports this app's neighbours
    from apps.agents.models import AgentTask  # noqa: PLC0415

    title = words.removeprefix("Needs you:").strip() or words
    card, = services.create_tasks(session.agent, [{
        "title": title[:300], "status": AgentTask.IN_PROGRESS, "ask_kind": AgentTask.ASK_QUESTION,
        "ask_body": f"{title}\n\nAsked at the end of \"{session.title or 'a run'}\".",
        "waiting_on_email": person.email, "idempotency_key": f"{VIA}:{session.pk}:{_newest_work(session).pk}",
        "links": [{"label": "The run", "url": scoped_path(session.workspace_id, f"/sessions/{session.pk}")}],
    }])
    return card.key
