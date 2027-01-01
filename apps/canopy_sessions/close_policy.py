"""When a session may close itself: the explicit `Session.close_when_finished`.

Three settings, and nothing infers one from another:

* `True`: it closes itself once its work succeeded (`judge`);
* `False`: it stays open until a person closes it (neither the settle nor the long-quiet close archives it);
* `None`: nobody said, and the settle reads its last words (`judging.classify`).

It is apart from auto mode, which is what an agent may do without asking. Whoever starts a session or a turn may set
it (`create_session`, `enqueue_turn`, `POST /api/canopy-sessions/{id}/close-when-finished`); a turn's is taken by the
session its runner makes for it (`adopt_from_turn`).

**The work it is for** (`work_kind`, `work_ref`) is set by canopy's own code only, never through the API: the app that
owns that work answers whether it succeeded. It registers a reader from `AppConfig.ready()` (`register`), so this module
names no kind and imports no owner. With no work named, the agent's own `finished` is the whole answer.

**The close** happens in the turn-end settle (`housekeeping.settle`). `work_changed` runs that same settle when the work
changes after the turn ended; the settle's clock is the backstop.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from apps.harness.models import Turn

from . import judging, ownership, reopened, staleness, transcript_read
from .models import Message, Session

logger = logging.getLogger(__name__)

ASKS, FINISHED = "asks", "finished"

#: `Turn.initiator_via` of a turn canopy sent into the conversation while a person is named as its asker: a move, a
#: lost box, the brief a button sends, a child's report. None of them is that person writing here.
CANOPYS_OWN_VIAS = ("brain-fix", "cap_pause", "fleet", "leave", "transfer")
_CHILD_NEWS = "report_back"
#: A wait set in this conversation is over (`pr_watches.VIA`).
PR_WATCH = "pr_watch"


@dataclass(frozen=True)
class Outcome:
    """What the owner of a session's work says of it. `final`: the outcome is itself the agent's closing word (a check
    that reports its result), so no `finished` is owed after it and its last words ask nobody anything."""

    done: bool
    why: str
    final: bool = False


@dataclass(frozen=True)
class Setting:
    """What a starter asks for: the setting, and the work the session is for."""

    enabled: bool | None = None
    work_kind: str = ""
    work_ref: str = ""

    def turn_fields(self) -> dict:
        return {"close_when_finished": self.enabled, "work_kind": self.work_kind, "work_ref": self.work_ref}


_readers: dict[str, Callable[[Session], Outcome]] = {}


def register(kind: str, reader: Callable[[Session], Outcome]) -> None:
    """`reader(session)` answers for the sessions whose `work_kind` is `kind`."""
    _readers[kind] = reader


# -- setting it --------------------------------------------------------------------

def stamp(session: Session, setting: Setting | None) -> None:
    """Put `setting` on a session being made (not saved here)."""
    if setting is None:
        return
    session.close_when_finished = setting.enabled
    session.close_when_finished_at = timezone.now() if setting.enabled is not None else None
    session.work_kind, session.work_ref = setting.work_kind, setting.work_ref


def set_for(session: Session, setting: Setting) -> None:
    """Set it on a session that exists. Setting it again starts it afresh: what was written before no longer keeps the
    session open. The work it is for changes only when `setting` names one."""
    session.close_when_finished = setting.enabled
    session.close_when_finished_at = timezone.now() if setting.enabled is not None else None
    fields = ["close_when_finished", "close_when_finished_at", "updated_at"]
    if setting.work_kind:
        session.work_kind, session.work_ref = setting.work_kind, setting.work_ref
        fields += ["work_kind", "work_ref"]
    session.save(update_fields=fields)


def drop_work(session: Session) -> None:
    """The session is no longer for the work it was for."""
    if session.work_kind:
        session.work_kind = session.work_ref = ""
        session.save(update_fields=["work_kind", "work_ref", "updated_at"])


def adopt_from_turn(session: Session | None, turn: Turn | None) -> bool:
    """The session a runner made for `turn` takes the turn's setting. Never a session that has one, that another
    turn drove first, or that was there before the turn (one a person opened in their own terminal has no turn to show
    for it): that is someone else's conversation."""
    if session is None or turn is None or turn.close_when_finished is None:
        return False
    if session.created_at < turn.created_at:
        return False
    if session.close_when_finished is not None or staleness.driving_turns_of(session).exclude(pk=turn.pk).exists():
        return False
    set_for(session, Setting(turn.close_when_finished, turn.work_kind, turn.work_ref))
    return True


def work_changed(kind: str, ref: str) -> None:
    """The work `ref` changed: once this commits, settle the open sessions it is for. Never raises."""
    def settle() -> None:
        from . import housekeeping  # noqa: PLC0415 — housekeeping imports this module

        try:
            ids = list(Session.objects.filter(work_kind=kind, work_ref=ref, close_when_finished=True)
                       .exclude(status=Session.ARCHIVED).values_list("pk", flat=True))
            if ids and housekeeping.settle_enabled() and housekeeping.is_on(housekeeping.SETTLE):
                housekeeping.settle(dry_run=False, session_ids=ids)
        except Exception:  # noqa: BLE001 — tidying a session is never worth a failed change to its work
            logger.exception("settle after %s %s changed failed", kind, ref)

    transaction.on_commit(settle)


# -- judging it --------------------------------------------------------------------

def judge(session: Session) -> tuple[str, str]:
    """`(verdict, why)` in `judging.classify`'s terms, for a session set to close when finished. INERT (close it)
    needs all of: its last turn ended cleanly with nothing queued or waiting; no child session still at work; no person
    wrote in it since it was set; its work succeeded; and the agent said `finished` in that turn. ASKS: the agent said
    `asks`, or said nothing and its last words ask. Everything else is UNSURE, and stays open."""
    busy, last = judging.unsettled(session)
    if busy:
        return judging.UNSURE, busy
    if _child_at_work(session):
        return judging.UNSURE, "a session it started is still open"
    if _person_wrote(session):
        return judging.UNSURE, "a person wrote in it since it was set to close when finished"
    said = last.handback    # what THAT turn said: an earlier one may still say it after a newer one was queued
    asking = _asking(session)
    if said == ASKS:
        return judging.ASKS, asking or "its agent says it needs an answer"
    outcome = outcome_of(session)
    if outcome.done and (said == FINISHED or outcome.final):
        return judging.INERT, f"finished: {outcome.why}"
    if asking and said != FINISHED and not outcome.final:
        return judging.ASKS, asking
    return judging.UNSURE, outcome.why if not outcome.done else "its agent has not said it finished"


def judge_answered_mail(session: Session) -> tuple[str, str]:
    """`(verdict, why)` for a person's mail its agent says it finished (`staleness.answered_mail_q`), with no
    `close_when_finished` set. INERT needs all of: its last turn was mail, or the end of a wait that mail's work
    set (`pr_watches`), ran in auto mode, ended cleanly and said `finished`; nothing queued, waiting or at work under it, and no newer mail on the thread; no person typed in it;
    and its last words, readable, ask nothing. A question beside a `finished` is a doubt, and stays open. Never ASKS: the person already has the reply, so there is no one
    to hand it to."""
    busy, last = judging.unsettled(session)
    if busy:
        return judging.UNSURE, busy
    mail = last
    if last.initiator_via == PR_WATCH:
        mail = staleness.driving_turns_of(session).exclude(initiator_via=PR_WATCH).order_by("-created_at").first()
    if (mail is None or mail.origin != Turn.ORIGIN_EMAIL or last.turn_mode != "auto" or last.handback != FINISHED):
        return judging.UNSURE, "its agent has not said it finished answering the newest email"
    if mail.chat_session_id and Turn.objects.filter(     # mail with no thread id has no anchor
            chat_session=mail.chat_session_id, status__in=list(Turn.NON_TERMINAL)).exists():
        return judging.UNSURE, "a newer email on its thread is waiting"
    if _child_at_work(session):
        return judging.UNSURE, "a session it started is still open"
    prompts = {_prompt_of(t.prompt) for t in staleness.driving_turns_of(session).only("prompt")}
    if _typed_here(session, prompts):
        return judging.UNSURE, "a person typed in it"
    text, agent_last = judging.last_words(session)
    if not agent_last or not text:
        return judging.UNSURE, "its last reply is not an agent's, or could not be read"
    if judging.asks_something(text):
        return judging.UNSURE, f"its agent said it finished, but its last words ask: {judging.asking_line(text)}"
    return judging.INERT, "answered by email, and its agent says it finished"


def outcome_of(session: Session) -> Outcome:
    if not session.work_kind:
        return Outcome(True, "its agent says the work is done")
    reader = _readers.get(session.work_kind)
    if reader is None:
        return Outcome(False, f"nothing here can say whether its {session.work_kind} is done")
    return reader(session)


def _asking(session: Session) -> str:
    text, agent_last = judging.last_words(session)
    return judging.asking_line(text) if agent_last and text and judging.asks_something(text) else ""


def _child_at_work(session: Session) -> bool:
    return (Session.objects.filter(~reopened.by_others_q(), parent_session=session, ownership=ownership.MANAGED)
            .exclude(status=Session.ARCHIVED).exists()
            or Turn.objects.filter(parent_session=session, status__in=list(Turn.NON_TERMINAL)).exists())


def _person_wrote(session: Session) -> bool:
    """Whether a person wrote here since it was set: a turn they asked for, or a line they typed on its machine. The
    turn the session began with is the work itself, whoever asked for it."""
    since = session.close_when_finished_at
    if since is None:
        return False
    canopys, theirs = [], False
    turns = staleness.driving_turns_of(session).select_related("initiator_user__agent_identity").order_by("created_at")
    for i, t in enumerate(turns):
        if i == 0 or not _persons_own(t):
            canopys.append(_prompt_of(t.prompt))
        elif t.created_at >= since:
            theirs = True
    if theirs:
        return True
    return _typed_here(session, canopys, since=since)


def _persons_own(turn: Turn) -> bool:
    """Whether a person wrote what started `turn`, not an agent and not canopy in their name."""
    person = turn.initiator_contact_id or (turn.initiator_kind == "user"
                                           and getattr(turn.initiator_user, "agent_identity", None) is None)
    return bool(person) and turn.initiator_via not in CANOPYS_OWN_VIAS and not turn.initiator_via.startswith(_CHILD_NEWS)


def person_wrote_since(session: Session, since) -> bool:
    """Whether a person wrote in `session` since `since`: a turn they asked for, or a line typed on its machine."""
    turns = list(staleness.driving_turns_of(session).select_related("initiator_user__agent_identity"))
    return (any(t.created_at >= since and _persons_own(t) for t in turns)
            or _typed_here(session, {_prompt_of(t.prompt) for t in turns}, since=since))


def _typed_here(session: Session, prompts, *, since=None) -> bool:
    """Whether a person typed a line on the session's machine (since `since`): one that is no turn's prompt in
    `prompts` (normalized)."""
    typed = session.messages.filter(role=Message.USER, typed=True)
    if since is not None:
        typed = typed.filter(created_at__gte=since)
    return any(_prompt_of(m.plaintext) not in prompts for m in typed.only("plaintext"))


_COMMAND_LINE = re.compile(r"\s*(?:<command-message>[^<]*</command-message>\s*)?<command-name>([^<]*)</command-name>\s*"
                           r"(?:<command-message>[^<]*</command-message>\s*)?"
                           r"(?:<command-args>((?:(?!</command-args>).)*)</command-args>\s*)?", re.DOTALL)


def _prompt_of(line: str) -> str:
    """A transcript's user line as the prompt that was sent, normalized, spacing aside. Claude Code logs a slash
    command ("/ada:turn --thread x") as tags around its name and arguments, without the space between them."""
    command = _COMMAND_LINE.fullmatch(line or "")
    if command is not None:
        line = f"{command[1].strip()} {(command[2] or '').strip()}"
    return " ".join(transcript_read._normalized_prompt(line).split())
