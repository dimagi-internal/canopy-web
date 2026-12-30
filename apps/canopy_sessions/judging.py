"""Is a session nobody is driving clearly done, asking a person something, or not sure?

One judgment (`classify`), read by every sweep that may close a session: the orphan reaper
(`reaper.reap`), the turn-end settle (`housekeeping.settle`) and the signals a managed child's
parent gets (`child_signals`). It only reads. Doubt is always `UNSURE`: a sweep never closes on it.
"""
from __future__ import annotations

import re

from apps.harness import initiator, sensitivity
from apps.harness.models import Turn
from apps.harness.turn_asker import CHILD_NEWS_VIAS

from . import serializers, session_state, staleness, transcript_read
from .models import Message, Session
from .ownership import one_line

#: What `classify` says of a session: clearly done, done but its last reply asks a person
#: something, or not sure (anything it cannot read for certain).
INERT, ASKS, UNSURE = "inert", "asks", "unsure"


#: How much of a reply's end is read for an ask: a turn report's "waiting on you" section often
#: sits above a short footer, so 400 characters missed it.
ASK_TAIL = 1500

#: A line that waits on a person WITHOUT a question mark — the fleet's own status line
#: (agent-core/turn.md: "⏸ … waiting on you for: …") and the plain phrasings agents use for an
#: approval, a decision or an unsent draft. Missing these closed sessions holding a decision.
_ASK_PHRASES = re.compile(
    r"waiting on you\b|waiting for you\b|⏸|needs? your\b|need you\b|awaiting your\b|your (?:call|go|ok|yes|pick|"
    r"decision|approval|sign-?off|review)\b|\bapprov(?:e|al)\b|\bdecide\b|\bconfirm\b|"
    r"(?:not|never) (?:yet )?sent\b|\bunsent\b|drafted but\b|"
    r"\bfor (?:[\w-]+'s |your )?owner\b|\byou can choose\b|\bchoose between\b|\bif [^.\n]{0,40} should\b",
    re.IGNORECASE,
)
#: …unless the line says there is nothing: "Waiting on you: nothing", "Decisions: none".
_NOTHING = re.compile(r"[:—-]\s*(?:nothing|none|n/?a|no(?:thing)? (?:pending|needed|open))\b|"
                      r"\bnothing (?:needs|is waiting on) you\b|\bno (?:decisions?|approvals?) (?:needed|pending)\b|"
                      r"\bnothing (?:here )?needs your (?:decision|approval|input|ok|review)\b"
                      r"(?! (?:except|but|until|unless)\b)",
                      re.IGNORECASE)
#: The whole reply saying so ("Nothing here needs you."): then a line that only MENTIONS an approval or a
#: decision ("Otto wrote it down as standing approval") reports one. A question, or a line that names
#: what it wants of you (`_DIRECT`), still asks.
_ALL_CLEAR = re.compile(r"\bnothing (?:here )?(?:needs|is waiting on) you\b(?!\W+(?:except|but|until|unless)\b)",
                        re.IGNORECASE)


def _asking_lines(text: str) -> list[str]:
    """The lines of a reply's tail that ask a person something, in reply order. The tail's
    first line is dropped when the cut landed mid-line (it would quote half a sentence)."""
    whole = (text or "").strip()
    tail = whole[-ASK_TAIL:]
    lines = tail.splitlines()
    if len(whole) > ASK_TAIL and lines and not whole[-ASK_TAIL - 1:-ASK_TAIL].endswith("\n"):
        lines = lines[1:]
    out = []
    for ln in lines:
        if not ln.strip() or _NOTHING.search(ln):
            continue
        if "?" in ln or _ASK_PHRASES.search(ln):
            out.append(ln)
    if _ALL_CLEAR.search(whole):
        out = [ln for ln in out if "?" in ln or _STATUS_LINE.search(ln) or _DIRECT.search(ln)]
    return out


#: Which asking line names the ask best, strongest first: the fleet's own status line, then
#: an explicit "waiting on / needs your" line, then a question, then any other phrasing.
_STATUS_LINE = re.compile(r"⏸|waiting on you for\b", re.IGNORECASE)
_DIRECT = re.compile(r"waiting on you\b|needs? your\b|your (?:call|go|ok|yes|pick|decision|approval|review)\b|"
                     r"\bfor (?:[\w-]+'s |your )?owner\b|\byou can choose\b|\bchoose between\b", re.IGNORECASE)


def _best_asking_line(lines: list[str]) -> str:
    for test in (_STATUS_LINE.search, _DIRECT.search, lambda ln: "?" in ln):
        hits = [ln for ln in lines if test(ln)]
        if hits:
            return hits[-1]
    return lines[-1]


#: The line a turn report opens with when something waits on its person (agent-core/turn.md: "Needs you:").
#: Or the same said of a person by name, "What's needed from Sam:". Read in the WHOLE reply: it is at the
#: top, above what `ASK_TAIL` reaches.
_NEEDS_YOU = re.compile(r"^[\W_]*(?:needs you\b|what(?:['\u2019]s| is) needed from [^:.\n]{1,60}?(?=[:*]|$))", re.IGNORECASE)
_SAYS_NONE = re.compile(r"^[\W_]*(?:nothing|none|no one|n/?a)\b", re.IGNORECASE)


def _needs_you(text: str) -> str:
    """The "Needs you" line of a reply with what it names (the two lines under a bare heading), or ""."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        found = _NEEDS_YOU.match(ln)
        if found is None:
            continue
        said = ln[found.end():].lstrip(" *_:.\u2014-").rstrip(" *_")
        named = said or " ".join(lines[i + 1:i + 3])
        if named and not _SAYS_NONE.match(named):
            return f"Needs you: {named}"
    return ""


def asks_something(text: str) -> bool:
    return bool(_needs_you(text) or _asking_lines(text))


def ask_from(text: str) -> str:
    """The part of a reply from where it starts asking, for telling whether two replies ask the same: what a sentence
    before it says (how far the work got) is left out. The whole paragraph when the ask is on a later line of one, and
    the whole reply when it is in a list or cannot be placed: then more has to be the same."""
    whole = (text or "").strip()
    for paragraph in re.finditer(r"\S.*?(?=\n\s*\n|\Z)", whole, re.DOTALL):
        for at, line in enumerate(paragraph[0].splitlines()):
            if _NEEDS_YOU.match(line):
                return whole[paragraph.start():]
            if not asks_something(line):
                continue
            if re.match(r"\s*(?:[-*•]|\d+[.)])\s", line):
                return whole
            if at:
                return whole[paragraph.start():]
            start = 0
            for sentence in re.split(r"(?<=[.!?]) ", line):
                if asks_something(sentence):
                    return whole[paragraph.start() + start:]
                start += len(sentence) + 1
            return whole[paragraph.start():]
    return whole


def asking_line(text: str) -> str:
    """The line of a reply that asks — the last one with a question mark or a waiting-on-you
    phrase in its tail — as one line of at most `ownership.REASON_MAX`."""
    needs = _needs_you(text)
    if needs:
        return one_line(needs)
    lines = _asking_lines(text)
    if not lines:
        return one_line((text or "")[-400:]) or "it asks you something"
    best = _best_asking_line(lines)
    owners = _owner_lines((text or "").strip()[-ASK_TAIL:])
    if len(owners) > 1 and _owner_lines(best):
        # A caller's reply that left more than one `For <Agent>'s owner:` line (its ask, then
        # a note about a fault) hands the person all of them, first first: the last alone
        # was often the fault note, and the ask itself never reached anyone.
        return one_line(" / ".join(owners)) or "it asks you something"
    if _is_heading(best):
        # "**Needs your go**" / "You can choose between two options:" — the ask is what follows.
        rest = (text or "").strip()[-ASK_TAIL:].splitlines()
        at = max(i for i, ln in enumerate(rest) if ln == best)
        follow = [ln.strip() for ln in rest[at + 1:] if ln.strip()][:2]
        best = " ".join([best.strip().strip("*").rstrip(":").strip() + ":"] + follow)
    return one_line(best) or "it asks you something"


def _owner_lines(text: str) -> list[str]:
    """The `For <Agent>'s owner:` lines in `text`, normalised, in reply order."""
    from canopy_transcript.owner_ask import find_all  # noqa: PLC0415 — one parser for the line

    return find_all(text)


def _is_heading(line: str) -> bool:
    bare = line.strip().strip("*#").strip()
    return len(bare) < 45 and (line.strip().endswith(":") or line.strip().startswith(("**", "#")))


def task_held_by(turn):
    """The agent task (`apps.agent_tasks`) `turn` was started to answer, or None."""
    from apps.agents import agent_ask  # noqa: PLC0415 — only a session being judged pays for it

    return agent_ask.task_of(turn, turn.acting_agent)


def last_agent_reply(session: Session) -> str:
    """The session's last reply when an agent wrote it and it can be read, else ""."""
    if sensitivity.is_sensitive(session):
        return ""
    rows = transcript_read.with_last_reply(Session.objects.filter(pk=session.pk))
    text, agent_last = transcript_read.last_reply_of(rows.first() or session, getattr(session, "runner_binding", None))
    return (text or "") if agent_last else ""


#: `unsettled`'s answer for a session no turn ever drove.
NO_TURN = "no turn of it to judge by"


def unsettled(session: Session) -> tuple[str, Turn | None]:
    """`(why, last turn)`: why this session cannot be judged finished whatever its words say (private, a dialog up,
    running, a turn queued, its last turn not done, its agent task open), or `("", last turn)`."""
    if sensitivity.is_sensitive(session):
        return "a private conversation: canopy does not judge its words", None
    binding = getattr(session, "runner_binding", None)
    if serializers.pending_menu(session) is not None:
        return "a dialog is waiting", None
    if session_state.is_running(session, binding):
        return "it is running", None
    if binding is not None and (binding.pending_answer or binding.close_error):
        return "an answer or a close is pending on its box", None
    turns = staleness.driving_turns_of(session)
    if turns.filter(status__in=list(Turn.NON_TERMINAL)).exists():
        return "a turn on it is queued or running", None
    last = turns.order_by("-created_at").first()
    if last is None:
        return NO_TURN, None
    if last.status != Turn.DONE:
        return f"its last turn ended {last.status}", last
    task = task_held_by(last)
    if task is not None and task.status in task.OPEN:
        return "its agent task is still open", last
    return "", last


def last_words(session: Session) -> tuple[str, bool]:
    """`(text, whether an agent said it)` of the session's last reply."""
    rows = transcript_read.with_last_reply(Session.objects.filter(pk=session.pk))
    return transcript_read.last_reply_of(rows.first() or session, getattr(session, "runner_binding", None))


#: Replies read back past canopy's news of the sessions this one started.
NEWS_BACK = 10


def _asks_before_the_news(session: Session) -> list[str]:
    """What the replies before the newest one still ask, oldest first, when the newest turns are only canopy's
    news (a session it started reported back: `CHILD_NEWS_VIAS`). Nobody has answered since: the news made the
    agent speak again, and its new last words say nothing of the question above them."""
    out = []
    for turn in staleness.driving_turns_of(session).order_by("-created_at")[:NEWS_BACK]:
        if turn.initiator_kind != initiator.SYSTEM or turn.initiator_via not in CHILD_NEWS_VIAS:
            break
        if turn.claimed_at is None:
            continue
        before = (Message.objects.filter(session=session, role=Message.ASSISTANT, created_at__lt=turn.claimed_at)
                  .exclude(plaintext="").order_by("-turn_index").values_list("plaintext", flat=True).first())
        if before and asks_something(before):
            out.append(asking_line(before))
    return list(dict.fromkeys(reversed(out)))


def classify(session: Session, *, empty_is_inert: bool = True) -> tuple[str, str]:
    """`(verdict, why)` for a session nobody is driving. INERT: nothing running or queued,
    no dialog waiting, its last turn finished cleanly, and its last reply (an agent's)
    asks nothing. ASKS: all of that, but the last reply asks something (`why` is the asking
    line). UNSURE: anything else, including what this cannot read for certain (a sensitive
    conversation's words, an unreadable reply). A session with no turn and no message is
    INERT unless `empty_is_inert` is off."""
    busy, last = unsettled(session)
    if busy:
        if last is None and busy == NO_TURN and empty_is_inert and not session.messages.exists():
            return INERT, "no turn and no message"
        return UNSURE, busy
    task = task_held_by(last)
    text, agent_last = last_words(session)
    if task is not None:
        # The answer went to whoever asked, as the task's result, or the ask is over: its closing words wait on
        # nobody, unless they name something for the agent's owner.
        owners = _owner_lines(text or "") if agent_last else []
        return (ASKS, one_line(" / ".join(owners))) if owners else (INERT, f"its agent task is {task.status}")
    if not agent_last or not text:
        return UNSURE, "its last reply is not an agent's, or could not be read"
    asks = [*_asks_before_the_news(session), *([asking_line(text)] if asks_something(text) else [])]
    if asks:
        return ASKS, one_line(" / ".join(dict.fromkeys(asks)))
    return INERT, "its last turn is done and its last reply asks nothing"


def inert(session: Session) -> bool:
    """Whether a managed child is CLEARLY done (`classify` says INERT)."""
    return classify(session)[0] == INERT
