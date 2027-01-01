"""What a managed child's parent hears from canopy, the moment it happens.

An agent managing a child session (`ownership: managed`, ownership.py) needs one fact about
it at all times: is it working, waiting on someone, or done? canopy knows each from its own
rows, so it tells the parent conversation itself rather than leave the managing agent to
remember to look:

* **asked** — a dialog went up in the child (an `AskUserQuestion`, a permission prompt):
  the work is blocked until someone answers. The person is pushed the question as for any
  session (`push.services.notify_session_question`); the parent is told too, with the
  question and its options, so its agent can answer it (`answer_menu`, which the managing
  agent's login may call on a child it manages) or put it to the person where they already
  are. One message per ask.
  An approval request it files (`tell_approval`) is told the same way, to the conversation at the top of the chain,
  where the person is: with the page to approve it on, since nothing said in a chat is that yes.
* **answered** — a person answered that dialog in the child. The parent hears what was
  decided and by whom, so a later report does not read as though nothing happened.
* **idle** — a turn in the child ended done, nothing more is queued, running or waiting on
  a dialog, and the child sent its parent no report of any kind during that turn. Nobody
  heard the end of that work, so the parent is told as soon as the child's closing words are
  stored (`_reply_landed`: they can trail the turn's end) rather than after
  `SESSION_ORPHAN_TTL`, with the child's last reply (clipped), its asking line when that asks
  something (and not again when it ends with the same words, `_told_already`), and the other sessions it messaged that turn instead (`side_send_note`). One message per turn.
  Never for a sensitive child: its words cannot be read to tell idle from just started.
  A child that DID report finished is closed at once when it is clearly done
  (`reaper.reap` for that one session, the reaper's own rule).

An `asked` or `idle` message still queued in the parent when the child closes is withdrawn
(`withdraw_untold`): it would ask the parent to read and close a session already closed. An
`idle` one is also withdrawn when a later turn of the same child ends idle: the newer one
replaces it, so a parent never has two unread about one session. In the same way a child's
`final` or newer `progress` report withdraws its own `progress` reports the parent has not
started on (`withdraw_updates`), and a parent that closes the child itself is given its unread
`progress` and `final` reports in the close's answer when it asks for them, not as messages (`take_reports`). An update with nothing new for
the person is no message at all (`held_reports.py`), and does not count as a report here.

`child_failed.py` covers a turn that failed or was lost. Each message is canopy's own
(`initiator.system`), accountable to the person behind the dispatching turn
(`lineage_api.report_person`), sent only into an open parent that person may still write
in, and never carries a sensitive conversation's words. None is sent about a child that was closed and that somebody
else then wrote in (`reopened.py`), until its parent takes it up again.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import UTC, datetime, timedelta

from django.db import transaction
from django.db.models import Exists, Q
from django.dispatch import receiver
from django.utils import timezone

from apps.harness import initiator as who
from apps.harness import repeat, sensitivity
from apps.harness.models import Turn
from apps.harness.routing import EXECUTING
from apps.harness.signals import session_menu_changed, sessions_closed, transcript_rows_streamed, turn_closed
from apps.harness.turn_close import close_turn
from apps.workspaces import links

from . import access, held_reports, judging, lineage, out_of_reach, ownership, reaper, reopened, send_paths, serializers
from . import session_state, staleness
from .models import Message, Session

logger = logging.getLogger(__name__)

VIA_ASKED, VIA_ANSWERED, VIA_IDLE = "child_asked", "child_answered", "child_idle"

#: Session metadata on a managed child: the sessions other than its parent it sent a message
#: to, newest last (`side_send_note`); and the turn whose going idle its parent was told of.
SIDE_SENDS_KEY = "side_sends"
IDLE_TOLD_KEY = "idle_told_turn"
#: And what the parent was told when it last went idle: {turn: the parent's, reply, held: as `lineage.said`} (`_told_already`).
IDLE_SAID_KEY = "idle_said"
_SIDE_SENDS_KEPT = 20

#: How far back the backstop looks for a child turn whose end it has not judged yet.
IDLE_WINDOW = timedelta(hours=24)
IDLE_BATCH = 50
_QUESTION_MAX, _OPTION_MAX, _OPTIONS_SHOWN = 600, 160, 8
#: How much of a quiet child's last reply its parent is told (`tell_idle`).
_REPLY_MAX = 3000


# -- who to tell -----------------------------------------------------------------------

def _target(child: Session):
    """(parent, person) when `child` is a managed child whose open parent its accountable
    person may still write in, and that still looks after it (`reopened.py`); else None."""
    from .lineage_api import report_person  # noqa: PLC0415 — lineage_api imports the routers

    if child.ownership != ownership.MANAGED or not child.parent_session_id or child.status == Session.ARCHIVED:
        return None
    parent = child.parent_session
    if parent is None or parent.status == Session.ARCHIVED:
        return None
    person = report_person(child)
    if person is None or not access.can_write(person, parent) or reopened.by_others(child):
        return None
    return parent, person


def _page(child: Session) -> str:
    return links.scoped_url_or_none(child.workspace_id, f"/sessions/{child.pk}") or str(child.pk)


def _tell(child: Session, *, via: str, key: str, text: str) -> Turn | None:
    """One canopy message into `child`'s parent, as a turn there. `key` makes it once-only:
    a second send with the same key is the first one. None when there is nobody to tell."""
    target = _target(child)
    if target is None:
        return None
    parent, person = target
    _message, turn = send_paths.send_from(
        "canopy", session=parent, user=person, runner_requirements=(), chat_surface=False,
        initiator=repeat.limited(who.system(via=via, accountable=person), child.parent_turn), client_id=f"{via}-{key}",
        text=f"Automatic message from canopy about a session you are managing for this conversation "
             f"({_page(child)}): {text}" + (f" {far}" if (far := out_of_reach.note(child)) else ""))
    return turn


def _safely(what: str, fn, *args, **kwargs):
    """Run a telling; telling the parent is never worth breaking what triggered it."""
    try:
        with transaction.atomic():
            return fn(*args, **kwargs)
    except Exception:  # noqa: BLE001
        logger.exception("could not tell a managed child's parent: %s", what)
        return None


# -- the dialog: asked, answered -----------------------------------------------------

def _clip(text, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _questions(menu: dict) -> list[dict]:
    qs = menu.get("questions")
    if isinstance(qs, list) and qs:
        return [q for q in qs if isinstance(q, dict)]
    return [{"question": menu.get("question") or menu.get("title") or "", "options": menu.get("options") or []}]


def _options(q: dict) -> list[dict]:
    return [o for o in (q.get("options") or []) if isinstance(o, dict)]


def _describe_ask(menu: dict) -> str:
    """The ask in words: each question, then its numbered options."""
    parts = []
    for i, q in enumerate(_questions(menu)):
        line = _clip(q.get("question") or q.get("header") or "", _QUESTION_MAX) or "(no question text)"
        opts = _options(q)
        shown = [f"{o.get('number') or n}. {_clip(o.get('label'), _OPTION_MAX)}"
                 + (f" — {_clip(o.get('description'), _OPTION_MAX)}" if o.get("description") else "")
                 for n, o in enumerate(opts[:_OPTIONS_SHOWN], start=1)]
        more = f" (+{len(opts) - _OPTIONS_SHOWN} more)" if len(opts) > _OPTIONS_SHOWN else ""
        label = f"Question {i + 1}: " if len(_questions(menu)) > 1 else "It asks: "
        parts.append(label + line + (" Options: " + "; ".join(shown) + more if shown else ""))
    return " ".join(parts)


def _ask_key(child: Session, menu: dict) -> str:
    """The same ask is told once; the same words asked in a later turn are a new ask."""
    live = staleness.driving_turns_of(child).filter(status__in=list(Turn.NON_TERMINAL)).order_by(
        "-created_at").values_list("pk", flat=True).first()
    words = json.dumps([[q.get("question"), [o.get("label") for o in _options(q)]] for q in _questions(menu)],
                       sort_keys=True, default=str)
    digest = hashlib.sha256(f"{live}|{words}".encode()).hexdigest()[:16]
    return f"{child.pk}-{digest}"


def tell_asked(session_id, menu: dict) -> Turn | None:
    """A dialog just went up in `session_id`: tell its parent, if it is a managed child."""
    child = Session.objects.select_related("parent_session", "parent_turn").filter(pk=session_id).first()
    if child is None or not menu or child.ownership != ownership.MANAGED:
        return None
    if sensitivity.is_sensitive(child):
        ask = "It is a private conversation, so its words are not repeated here: open it to read the question."
    elif menu.get("options") or menu.get("questions"):
        ask = _describe_ask(menu)
    else:
        ask = f"Its screen shows: {_clip(menu.get('question') or menu.get('body') or '', _QUESTION_MAX)}"
    return _tell(child, via=VIA_ASKED, key=_ask_key(child, menu), text=(
        "it is WAITING ON A DECISION and will not go on until it is answered. " + ask + " "
        f"If the answer is within what you were asked to do, answer it yourself: answer_menu on session "
        f"{child.pk} with the option's number (`option`, or `selections` for several questions). Otherwise "
        "put the question to the person here now, plainly, as a decision waiting on them, and answer it "
        "there with their choice. The person was sent the question too; if they answer it in that session, "
        "you will be told what they chose."))


#: How many managing conversations `tell_approval` looks up through.
_CHAIN_MAX = 10


def tell_approval(child: Session, *, key: str, title: str, url: str) -> Turn | None:
    """`child` filed an approval request: tell the conversation a person is in, which is the top of the chain of
    managed sessions above it, however many hops down the work is."""
    what = ("it is a private conversation, so its words are not repeated here" if sensitivity.is_sensitive(child)
            else f"“{title}”")
    for _ in range(_CHAIN_MAX):
        if (found := _target(child)) is None or _target(found[0]) is None:
            break
        child = found[0]
    return _tell(child, via=VIA_ASKED, key=f"{child.pk}-approval-{key}", text=(
        f"the work there is WAITING ON AN APPROVAL: {what}. Give the person here this link now, plainly, as a decision "
        f"waiting on them: {url} . Only the Approve button there is a yes. What they say here is not, and neither is "
        "anything you pass on. canopy brings the answer to the session that asked."))


def _chosen(menu: dict, *, option, selections, texts) -> str:
    """What an answer picked, in the options' own words."""
    qs = _questions(menu)
    picks = selections if isinstance(selections, list) and selections else ([[option]] if option else [])
    out = []
    for i, q in enumerate(qs):
        nums = picks[i] if i < len(picks) and isinstance(picks[i], list) else []
        by_num = {int(o.get("number") or n): o for n, o in enumerate(_options(q), start=1)}
        words = [_clip(by_num[n].get("label"), _OPTION_MAX) for n in nums if isinstance(n, int) and n in by_num]
        free = texts[i] if isinstance(texts, list) and i < len(texts) and texts[i] else ""
        if free:
            words.append(f"“{_clip(free, _QUESTION_MAX)}”")
        if words:
            q_words = _clip(q.get("question") or q.get("header") or "", _QUESTION_MAX)
            out.append((f"“{q_words}” → " if q_words else "") + ", ".join(words))
    return "; ".join(out)


def tell_answered(child: Session, user, *, menu: dict | None, option, selections=None, texts=None,
                  answer_id: str = "") -> Turn | None:
    """A person answered the dialog `child` was waiting on: tell its parent what was decided
    and by whom. An answer from an agent's own login (the managing agent answering on the
    parent's behalf) is not news to the parent."""
    if child.ownership != ownership.MANAGED or ownership.agent_of_login(user) is not None:
        return None
    name = (user.get_full_name() or user.email or "Someone").strip()
    if option is None and not selections:
        decided = "refused the dialog (Escape); the agent there decides what to do next."
    elif sensitivity.is_sensitive(child) or not menu:
        decided = "answered it. Open that session to see the choice."
    else:
        chose = _chosen(menu, option=option, selections=selections, texts=texts)
        decided = f"answered it: {chose or 'open that session to see the choice'}."
    return _tell(child, via=VIA_ANSWERED, key=f"{child.pk}-{answer_id or time.time()}", text=(
        f"{name} answered the question it was waiting on, in that session. They {decided} "
        "That is a decision the person made: say it here as one, and carry it into anything you tell them next."))


@receiver(session_menu_changed, dispatch_uid="managed_child_parent_hears_the_ask")
def _on_menu(sender, session_id, menu, new_ask=False, **kwargs):
    if new_ask and menu:
        transaction.on_commit(lambda: _safely("asked", tell_asked, session_id, menu))


# -- sends to sessions other than the parent ---------------------------------------------

def caller_session(request=None) -> Session | None:
    """The session this request is made from, as the canopy plugin's provenance headers name
    it (`harness.provenance.parent_fields`), or None."""
    from apps.harness import provenance  # noqa: PLC0415 — provenance reads the bound request

    try:
        fields, _raw = provenance.parent_fields()
    except Exception:  # noqa: BLE001 — a hint, never a failed send
        return None
    return fields.get("parent_session")


def side_send_note(sender: Session | None, target: Session) -> str:
    """When a managed child messages a session that is not its parent: record it on the child
    (the parent hears of it if the child then goes quiet, `tell_idle`) and return the note the
    sender is answered with. "" for any other send."""
    if (sender is None or sender.ownership != ownership.MANAGED or not sender.parent_session_id
            or target.pk in (sender.pk, sender.parent_session_id) or reopened.by_others(sender)):
        return ""
    with transaction.atomic():
        locked = Session.objects.select_for_update().get(pk=sender.pk)
        meta = dict(locked.metadata or {})
        meta[SIDE_SENDS_KEY] = (list(meta.get(SIDE_SENDS_KEY) or [])
                                + [{"at": time.time(), "to": str(target.pk)}])[-_SIDE_SENDS_KEPT:]
        locked.metadata = meta
        locked.save(update_fields=["metadata", "updated_at"])
    return ("This message went to another session, not to the conversation managing you, which hears nothing "
            "of it. Tell that conversation what matters with report_back_to_parent (kind: progress, blocked, "
            "decided or final).")


# -- a turn ended: idle, or done ----------------------------------------------------------

def _reports_since(child: Session, since) -> list[dict]:
    at = since.timestamp() if since is not None else 0
    return [r for r in (child.metadata or {}).get(lineage.REPORTS_KEY) or [] if (r.get("at") or 0) >= at]


def _side_sends_since(child: Session, since) -> list[str]:
    at = since.timestamp() if since is not None else 0
    seen: list[str] = []
    for r in (child.metadata or {}).get(SIDE_SENDS_KEY) or []:
        if (r.get("at") or 0) >= at and r.get("to") and r["to"] not in seen:
            seen.append(r["to"])
    return seen


def is_busy(child: Session) -> bool:
    """Still working or waiting: a turn queued or running, its engine running, or a dialog up."""
    binding = getattr(child, "runner_binding", None)
    return (serializers.pending_menu(child) is not None
            or session_state.is_running(child, binding)
            or staleness.driving_turns_of(child).filter(status__in=list(Turn.NON_TERMINAL)).exists())


def _reply_landed(child: Session, turn: Turn, reply: str, now=None) -> bool:
    """Whether `reply`, the newest stored one, is what `turn` ended with. The runner ships the
    transcript apart from the finish, so just after the end the newest stored reply can be a
    remark from the middle of the work. Sure when the turn's own note ends with it, or when an
    agent row was stored after the turn ended; after `DONE_LANDING_GRACE` it is taken as is."""
    if turn.finished_at is None or (now or timezone.now()) - turn.finished_at >= staleness.DONE_LANDING_GRACE:
        return True
    said, note = "".join(reply.split()), "".join((turn.result_note or "").split())
    if said and note.endswith(said):
        return True
    return child.messages.filter(role=Message.ASSISTANT, created_at__gte=turn.finished_at).exclude(
        plaintext="").exists()


def heard(child: Session, turn_id, where: Session | None = None):
    """The parent's turn `turn_id` told it of `child`, when the parent read it and nobody has written in the child since:
    whoever wrote waits to hear what came of it. Else None. `where`: the conversation told instead of a closed parent."""
    if not turn_id:
        return None
    told = Turn.objects.filter(pk=turn_id, chat_session_id=where.pk if where else child.parent_session_id,
                               status__in=[Turn.DONE, *EXECUTING]).first()
    if told is None or staleness.driving_turns_of(child).filter(
            created_at__gt=told.created_at, initiator_kind__in=[who.USER, who.CONTACT, who.AGENT]).exists():
        return None
    return told


def repeats_last_report(child: Session, words: list[str] | None, where: Session | None = None) -> bool:
    """Whether a report saying `words` (`lineage.said`) says just what the last one its parent was given said,
    the numbers of its steps aside: held for that, it is still given to the parent when the child stops."""
    last = ((child.metadata or {}).get(lineage.REPORTS_KEY) or [{}])[-1]
    return lineage.same_words(last.get("said"), words, any_step=True) and heard(child, last.get("turn"), where) is not None


def _told_already(child: Session, reply: list[str], held: list[list[str]]) -> bool:
    """Whether the parent read all of this in the last idle message: the whole closing reply, and every update held
    during the turn, numbers included ("step 2 is ready, may I run it?" is another question than step 1's). Not when the
    child reported anything since."""
    last = (child.metadata or {}).get(IDLE_SAID_KEY) or {}
    if not lineage.same_words(last.get("reply"), reply):
        return False
    known = [last["reply"], *(last.get("held") or [])]
    if not all(any(lineage.same_words(old, new) for old in known) for new in held):
        return False
    told = heard(child, last.get("turn"))
    return told is not None and not _reports_since(child, told.created_at)


def tell_idle(child: Session, turn: Turn) -> Turn | str | None:
    """`turn`, `child`'s newest, ended done. If the child is now idle and sent its parent no
    report during that turn, tell the parent (once per turn). If it reported finished and is
    clearly done, close it now. Returns the parent's new turn, "closed", or None."""
    if child.ownership != ownership.MANAGED or child.status == Session.ARCHIVED or is_busy(child):
        return None
    newest = staleness.driving_turns_of(child).order_by("-created_at").first()
    if newest is None or newest.pk != turn.pk or turn.status != Turn.DONE:
        return None
    if reopened.closed_since(child, turn.created_at):
        return None  # opened again and no turn in it since: the end of that one is no news
    meta = child.metadata or {}
    if meta.get(IDLE_TOLD_KEY) == str(turn.pk):
        return None
    reports = _reports_since(child, turn.created_at)
    if child.pull_request_watches.filter(ended_at__isnull=True).exists():
        return None  # not idle: canopy starts its next turn when its pull request is settled (`pr_watches`)
    if any(r.get("final") for r in reports):
        return _close_if_done(child)
    since = turn.created_at
    if reports:     # it told its parent where it stands this turn, unless an update held after that says more
        since = datetime.fromtimestamp(reports[-1].get("at") or 0, tz=UTC)
        if all(lineage.same_words(reports[-1].get("said"), lineage.said(row.text))
               for row in held_reports.since(child, since)):
            return None
    if not child.parent_session_id:
        return None  # nobody to tell: an agent may start one from no conversation (`ownership.for_create`)
    held = held_reports.since(child, since)
    if held and session_state.prime_children_working([child])[0]._children_working:
        return None  # it said it goes on, and a session it manages does: that one's end starts it, or the backstop tells
    if sensitivity.is_sensitive(child):
        # Its words cannot be read, so "idle" cannot be told from a laptop turn that has only just
        # started its session: it is left to the reaper, as before.
        return None
    verdict, why = judging.classify(child)
    if verdict == judging.UNSURE:
        return None  # its reply has not arrived yet, or cannot be read: the backstop tries again
    reply = judging.last_agent_reply(child)
    if not _reply_landed(child, turn, reply):
        return None  # told when the rest arrives (`_on_rows`), or by the backstop
    asking = why if verdict == judging.ASKS else ""
    said = lineage.said(reply) if reply else None
    held_said = [lineage.said(row.text) for row in held]
    if _told_already(child, said, held_said):
        _note_idle(child, turn, (child.metadata or {}).get(IDLE_SAID_KEY))
        return None
    others = _side_sends_since(child, turn.created_at)
    unread = list(_waiting_in_parent(child, _idle_messages(child)))
    told = _tell(child, via=VIA_IDLE, key=str(turn.pk), text=(
        "its turn ended and nothing more is queued, "
        + (f"and {'since its last report ' if reports else ''}it sent this conversation only {len(held)} update(s) with "
           f"nothing new for the person (`held_reports` "
           f"in who_is_asking has them whole): {held_reports.quoted(held)}. " if held else "but it sent this conversation no report. ")
        + (f"Its last reply asks: “{_clip(asking, _QUESTION_MAX)}”. " if asking else "")
        + (f"It messaged {len(others)} other session(s) instead ({', '.join(others[:5])}). " if others else "")
        + (f"Its last reply: “{_clip(reply, _REPLY_MAX)}” " if reply else "")
        + ("Read the rest there if you need it" if len(reply) > _REPLY_MAX else
           "Judge from that where it stands" if reply else "Read where it stands")
        + ", then close it (close_session) if its work is finished, send it what it needs, "
        f"or tell the person here what is newly waiting on them. {lineage.NOT_AGAIN}"
        + (" This replaces an earlier message about the same session, which you had not read: what it had "
           "said by then is in that session." if unread else "")))
    if told is not None:
        _withdraw(unread, "withdrawn: a newer message about the same session replaces it")
    _note_idle(child, turn, {"turn": str(told.pk), "reply": said, "held": held_said} if told is not None else None)
    return told


@transaction.atomic
def _note_idle(child: Session, turn: Turn, said: dict | None) -> None:
    """The end of `turn` is judged; `said` is what the parent was told of it, or of an earlier one like it."""
    locked = Session.objects.select_for_update().get(pk=child.pk)
    locked.metadata = {**(locked.metadata or {}), IDLE_TOLD_KEY: str(turn.pk), IDLE_SAID_KEY: said}
    locked.save(update_fields=["metadata", "updated_at"])


def _close_if_done(child: Session) -> str | None:
    """A child that reported finished: close it now when the reaper's own rule is sure."""
    from . import housekeeping  # noqa: PLC0415 — housekeeping imports this module's neighbours

    if not housekeeping.is_on(housekeeping.REAPER):
        return None
    rows = reaper.reap(session_ids=[child.pk])
    return "closed" if any(r.action == ownership.REAPED for r in rows) else None


def _on_done(turn_id) -> None:
    turn = Turn.objects.select_related("chat_session", "canopy_session").filter(pk=turn_id).first()
    child = turn and turn.home_session
    if child is not None and child.ownership == ownership.MANAGED:
        tell_idle(child, turn)


def _relay_its_closeout(turn_id) -> None:
    from .lineage_api import relay_closeout  # noqa: PLC0415 — lineage_api is a router: loaded with the API

    turn = Turn.objects.select_related("chat_session", "canopy_session").filter(pk=turn_id).first()
    if turn is not None and turn.reported_at is not None:
        relay_closeout(turn)


@receiver(turn_closed, dispatch_uid="managed_child_closeout_reaches_its_parent")
def _on_closed_out_turn_ended(sender, turn, **kwargs):
    """Connected before the idle check below, which a relayed close-out answers."""
    transaction.on_commit(lambda: _safely("close-out", _relay_its_closeout, turn.pk))


@receiver(turn_closed, dispatch_uid="managed_child_parent_hears_it_went_idle")
def _on_turn_closed(sender, turn, **kwargs):
    if turn.status == Turn.DONE:
        transaction.on_commit(lambda: _safely("idle", _on_done, turn.pk))


def _on_reply(session_id) -> None:
    child = Session.objects.select_related("parent_session", "parent_turn", "runner_binding").get(pk=session_id)
    turn = staleness.driving_turns_of(child).order_by("-created_at").first()
    if turn is not None and turn.status == Turn.DONE:
        tell_idle(child, turn)


@receiver(transcript_rows_streamed, dispatch_uid="managed_child_reply_arrived_after_its_turn")
def _on_rows(sender, session, rows, **kwargs):
    """The closing words of a turn that had already ended: tell the parent now."""
    if session.ownership == ownership.MANAGED and any(kind == "assistant" for _index, kind, _text in rows):
        _safely("idle, reply arrived", _on_reply, session.pk)


def _parent_prefix(child: Session) -> str:
    return f"chat:{child.parent_session_id.hex}:"  # the key `send.send_message` gives the turn


def _idle_messages(child: Session) -> Q:
    """Every `idle` message about `child`, one per turn of it."""
    turns = staleness.driving_turns_of(child).values_list("pk", flat=True)
    return Q(idempotency_key__in=[f"{_parent_prefix(child)}{VIA_IDLE}-{pk}" for pk in turns])


def _waiting_in_parent(child: Session, which: Q, where: Session | None = None):
    """Of canopy's messages about `child`, the ones its parent (or `where`) has not started on (a busy parent's wait
    behind its running turn)."""
    return Turn.objects.filter(which, chat_session_id=where.pk if where else child.parent_session_id, status=Turn.QUEUED)


def _withdraw(turns, why: str) -> int:
    return sum(bool(close_turn(turn, Turn.CANCELLED, why, from_states=[Turn.QUEUED])) for turn in turns)


def unread_updates(child: Session, where: Session | None = None):
    """The interim updates `child` reported that its parent (or `where`) has not started on."""
    sent = [r["turn"] for r in (child.metadata or {}).get(lineage.REPORTS_KEY) or []
            if r.get("kind") == "progress" and r.get("turn")]
    return _waiting_in_parent(child, Q(pk__in=sent), where)


def updates_in(child: Session, turns) -> int:
    """How many interim updates `turns` (`unread_updates`) stand for: each one, and those it replaced itself."""
    replaced = {r.get("turn"): r.get("replaces") or 0
                for r in (child.metadata or {}).get(lineage.REPORTS_KEY) or []}
    return sum(1 + replaced.get(str(turn.pk), 0) for turn in turns)


def withdraw_updates(turns) -> int:
    """`turns` (`unread_updates`) were overtaken by the same child's later update or final report: the parent hears where it stands once.
    A decision or a block it reported is never among them."""
    return _withdraw(turns, "withdrawn: a later report of the same session replaces it")


#: The note on a report given in the answer to a close: closing again gives it again (an answer can be lost).
_TAKEN = "withdrawn: given in the answer to closing the session"


@transaction.atomic
def take_reports(child: Session, reader: Session | None) -> list[str]:
    """The conversation `reader` closed its managed `child`: what the child had reported and `reader` had not been given
    yet, oldest first, for the close's own answer. Those messages are withdrawn: each would start `reader` again
    about a session it had just finished with. A decision or a block still arrives as a message, and so does everything
    when somebody else closed the child, or `reader`'s words may not be read here. A report whose words are not kept
    (the child turned sensitive) stays a message. A close-out a turn of the child has filed is relayed now, not when that turn ends."""
    from .lineage_api import relay_closeout  # noqa: PLC0415 — lineage_api imports the routers

    if (reader is None or child.ownership != ownership.MANAGED or child.parent_session_id != reader.pk
            or sensitivity.is_sensitive(reader)):
        return []
    held = held_reports.take(child, reader)
    given = _take_queued(child, reader)     # before the relay, which would withdraw the updates among them unread
    for turn in staleness.driving_turns_of(child).filter(reported_at__isnull=False).order_by("-created_at")[:1]:
        if relay_closeout(turn) is not None:
            child.refresh_from_db(fields=["metadata"])
            given = _take_queued(child, reader)
    return held + given


def _take_queued(child: Session, reader: Session) -> list[str]:
    sent = [r["turn"] for r in (child.metadata or {}).get(lineage.REPORTS_KEY) or []
            if r.get("kind") in ("progress", "final") and r.get("turn")]
    given = []
    for turn in (Turn.objects.filter(pk__in=sent, chat_session=reader)
                 .filter(Q(status=Turn.QUEUED) | Q(status=Turn.CANCELLED, result_note=_TAKEN)).order_by("created_at", "pk")):
        words = turn.prompt     # read first: closing a turn can clear them
        if words and (turn.status == Turn.CANCELLED
                      or close_turn(turn, Turn.CANCELLED, _TAKEN, from_states=[Turn.QUEUED])):
            given.append(words)
    return given


def withdraw_untold(child: Session) -> int:
    """`child` was closed: cancel its `asked` and `idle` messages its parent has not started on. What a person
    answered, and a child's own report, still arrive: those are news whether or not the child is open. Returns how
    many."""
    if child.ownership != ownership.MANAGED or not child.parent_session_id:
        return 0
    asked = Q(idempotency_key__startswith=f"{_parent_prefix(child)}{VIA_ASKED}-{child.pk}-")
    return _withdraw(_waiting_in_parent(child, _idle_messages(child) | asked),
                     "withdrawn: the session it was about is closed")


@receiver(sessions_closed, dispatch_uid="managed_child_closed_withdraws_its_queued_notices")
def _on_closed(sender, session_ids, **kwargs):
    for child in Session.objects.filter(pk__in=session_ids, ownership=ownership.MANAGED).select_related(
            "runner_binding"):
        _safely("withdraw on close", withdraw_untold, child)


def idle_tick(now=None) -> int:
    """The backstop for `tell_idle`: a managed child whose newest turn ended done in the last
    `IDLE_WINDOW` and whose reply had not arrived, or could not be told from an earlier remark,
    when it ended. Runs every minute (`harness.sweeps.tell_quiet_children`). Returns
    how many parents were told or children closed."""
    now = now or timezone.now()
    in_flight = staleness.driving_turns().filter(status__in=list(Turn.NON_TERMINAL))
    rows = (reaper.with_last_turn(
        Session.objects.filter(ownership=ownership.MANAGED, parent_session__isnull=False, reap_state="")
        .exclude(status=Session.ARCHIVED).exclude(parent_session__status=Session.ARCHIVED))
        .filter(_last_turn__gte=now - IDLE_WINDOW)
        .exclude(Exists(in_flight))
        .select_related("parent_session", "parent_turn", "runner_binding")
        .order_by("-_last_turn")[:IDLE_BATCH])
    done = 0
    for child in rows:
        turn = staleness.driving_turns_of(child).order_by("-created_at").first()
        if turn is None or (child.metadata or {}).get(IDLE_TOLD_KEY) == str(turn.pk):
            continue
        if _safely("idle backstop", tell_idle, child, turn):
            done += 1
    return done


# -- where each child stands, for the conversation managing it --------------------------

#: A managed child's state, as its parent's envelope gives it (`state_of`).
WAITING, WORKING, FINISHED, REPORTED, SILENT, JUDGE = (
    "waiting_on_a_decision", "working", "finished", "reported", "silent", "needs_judgment")
CHILDREN_SHOWN = 10


def state_of(child: Session) -> dict:
    """Where `child` stands: waiting on a decision (a dialog up), working (running or queued),
    finished (idle after reporting finished), reported (idle after an interim report), silent
    (idle with no report since its last turn started), or needs judgment (the reaper's call)."""
    out = {"session_id": str(child.pk), "title": _clip(child.title, 120), "url": _page(child)}
    reports = (child.metadata or {}).get(lineage.REPORTS_KEY) or []
    if reports:
        last = reports[-1]
        out["last_report"] = {"kind": last.get("kind") or ("final" if last.get("final") else "progress"),
                              "at": datetime.fromtimestamp(last.get("at") or 0, tz=UTC).isoformat()}
    menu = serializers.pending_menu(child)
    if child.reap_state == ownership.NEEDS_JUDGMENT:
        out["state"] = JUDGE
    elif menu is not None:
        out["state"] = WAITING
        if not sensitivity.is_sensitive(child):
            out["question"] = _clip(_questions(menu)[0].get("question") or menu.get("question") or "", 300)
    elif is_busy(child):
        out["state"] = WORKING
    else:
        turn = staleness.driving_turns_of(child).order_by("-created_at").first()
        since = _reports_since(child, turn.created_at if turn is not None else None)
        out["state"] = (FINISHED if any(r.get("final") for r in since)
                        else REPORTED if since else SILENT)
    return out


def children_of(session: Session) -> list[dict]:
    """The open managed children of `session`, newest first, each with `state_of`, and a `note` on one the
    managing agent cannot open (`out_of_reach`). Not one somebody else took up after it was closed (`reopened`)."""
    rows = (Session.objects.filter(~reopened.by_others_q(), parent_session=session, ownership=ownership.MANAGED)
            .exclude(status=Session.ARCHIVED).select_related("runner_binding", "agent", "owner_agent__user")
            .order_by("-created_at")[:CHILDREN_SHOWN])
    return [{**state_of(c), **({"note": far} if (far := out_of_reach.note(c)) else {})} for c in rows]


def is_managing(session: Session | None) -> bool:
    """Whether `session` has an open managed child its agent can act in (not one `out_of_reach`)."""
    return session is not None and any(
        not out_of_reach.is_out_of_reach(c) for c in
        Session.objects.filter(~reopened.by_others_q(), parent_session=session, ownership=ownership.MANAGED)
        .exclude(status=Session.ARCHIVED).select_related("owner_agent__user"))
