"""Telling a person their message is stuck, with no AI in the path.

An agent cannot report that it never ran, so canopy does: fixed text, written here and
sent off the off-request clock (apps/common/ticks.py) as an email and a push to whoever
sent the message. Two cases, each said once per run:

* **waiting** — queued past `WAIT_BEFORE` with nothing ahead of it in its conversation;
* **ended** — over without an answer (`_ended`): it failed, its computer was lost, it
  waited too long and was dropped, or it was cut off and no stop is on record.

Each notice says what happened (which message, which session, when), who is on it, what
the person needs to do (usually nothing), and links the session and the failure
investigation holding it (`faults.investigation_path`). "Who is on it" is the session's
own verdict (`feed.move_of`'s `delayed`), so the notice and the /ide marker agree.

Not said: a stop someone made, a message refused by a rule (apps/admission tells them),
a failed web chat that already pushed "failed" on its finish (`services._send_finish`,
when it asked to hear about every completion), a fault canopy is about to retry by itself
(`faults.retry_plan`), a message already followed by a newer one in its conversation, or
an agent's own work. A retry that already landed is not said either: the run is queued or
running again, and the notice is re-checked under its row lock. Several conversations
waiting on one down computer of the person's are said once (`PER_CONVERSATION`).

The record is one `notified` event on the run's ledger, written before the send under the
run's row lock, so two web processes cannot both send. A send that fails is logged and
not retried.
"""
from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict

from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.html import escape

from apps.canopy_sessions import faults, feed, staleness
from apps.harness import claim_reach, sensitivity
from apps.harness.ledger import append_events
from apps.harness.models import FleetHold, Runner, Turn, TurnEvent
from apps.harness.routing import EXECUTING
from apps.harness.routing_orders import blocking_turn
from apps.workspaces import services as wsvc
from apps.workspaces.links import base_url
from apps.workspaces.notifications import _button, _send

from .services import can_open, send_to_user

logger = logging.getLogger(__name__)

#: A healthy message is picked up in seconds; this long is worth interrupting someone for.
WAIT_BEFORE = dt.timedelta(minutes=15)
#: Older than this, the news is stale: nobody is helped by an email about last week.
WAIT_FORGET = dt.timedelta(hours=24)
#: How long after a run ended it is looked at, so a resend or a retry can land first.
ENDED_AFTER = dt.timedelta(minutes=3)
ENDED_FORGET = dt.timedelta(hours=1)
#: One conversation is written about at most this often, however many messages are in it.
PER_CONVERSATION = dt.timedelta(hours=1)
#: Runs looked at per pass.
PER_TICK = 100

#: The ledger row that says the sender was told.
NOTIFIED = "notified"

_WAITING_ORIGINS = (Turn.ORIGIN_EMAIL, Turn.ORIGIN_CANOPY_WEB_CHAT, Turn.ORIGIN_SLACK)
_ENDED_ORIGINS = (Turn.ORIGIN_EMAIL, Turn.ORIGIN_CANOPY_WEB_CHAT)
REASON_MAX = 400


def notify_stuck(now: dt.datetime | None = None) -> int:
    """One pass. Returns how many people were told. Never raises on one run's account."""
    now = now or timezone.now()
    found: dict[int, list[dict]] = defaultdict(list)
    people = {}
    for look in (_waiting, _ended):
        for turn in look(now):
            try:
                item = _claim(turn, now, waiting_now=look is _waiting)
            except Exception:  # noqa: BLE001 — one run must not stop the rest
                logger.exception("stuck notice: could not look at turn %s", turn.pk)
                continue
            if item is not None:
                found[turn.initiator_user_id].append(item)
                people[turn.initiator_user_id] = turn.initiator_user
    told = 0
    for pk, items in found.items():
        try:
            told += _tell(people[pk], items)
        except Exception:  # noqa: BLE001
            logger.exception("stuck notice: could not tell user %s", pk)
    return told


# --- what is stuck -----------------------------------------------------------

def _from_people(origins):
    return (Turn.objects.filter(origin__in=origins, initiator_user__isnull=False,
                                initiator_user__is_active=True, rides_turn__isnull=True, job="")
            .exclude(events__kind=NOTIFIED)
            .select_related("agent", "chat_session__agent", "initiator_user"))


def _waiting(now):
    queued = _from_people(_WAITING_ORIGINS).filter(
        status=Turn.QUEUED, created_at__lte=now - WAIT_BEFORE, created_at__gte=now - WAIT_FORGET)
    return list(queued.order_by("created_at")[:PER_TICK])


def _ended(now):
    over = _from_people(_ENDED_ORIGINS).filter(
        status__in=[Turn.FAILED, Turn.LOST, Turn.MISSED, Turn.CANCELLED],
        finished_at__lte=now - ENDED_AFTER, finished_at__gte=now - ENDED_FORGET)
    return list(over.order_by("finished_at")[:PER_TICK])


def _waiting_since(turn: Turn) -> dt.datetime:
    """When it could last have started: asked, put back in the queue, or the message
    before it in its conversation ended, whichever is latest."""
    times = [turn.created_at,
             turn.events.filter(kind="status").aggregate(m=Max("ts"))["m"]]
    if turn.chat_session_id:
        times.append(Turn.objects.filter(chat_session_id=turn.chat_session_id, claimed_at__isnull=False)
                     .exclude(pk=turn.pk).aggregate(m=Max("finished_at"))["m"])
    return max(t for t in times if t is not None)


def _behind_another(turn: Turn) -> bool:
    """Its conversation is busy (a running message, or a transfer on its way): it waits
    its turn, which is not being stuck. `blocking_turn` alone leaves out a message that
    could be typed into the running one."""
    busy = bool(turn.chat_session_id) and Turn.objects.filter(
        chat_session_id=turn.chat_session_id, status__in=list(EXECUTING)).exists()
    return busy or blocking_turn(turn) is not None


def _cut_off_unasked(turn: Turn) -> bool:
    """CANCELLED in the middle of its work with no stop on record."""
    if turn.claimed_at is None or turn.events.filter(kind="cancel_requested").exists():
        return False
    return not any((e.payload or {}).get("by") for e in turn.events.filter(kind="status"))


def _answered_elsewhere(turn: Turn) -> bool:
    return bool(turn.chat_session_id) and Turn.objects.filter(
        chat_session_id=turn.chat_session_id, created_at__gt=turn.created_at).exists()


def _told_by_its_chat(turn: Turn) -> bool:
    """A failed web chat that asked to hear about every completion was already pushed
    "<chat> failed" on its finish (`push.services._send_finish`)."""
    return (turn.origin == Turn.ORIGIN_CANOPY_WEB_CHAT and turn.status == Turn.FAILED
            and turn.chat_session_id is not None and bool(turn.chat_session.notify_every_completion))


def _retry_coming(turn: Turn, verdict: dict, now) -> bool:
    """`faults.sweep` is about to queue it again by itself: the session is delayed for this
    fault and `faults.retry_plan` would retry it. Telling the person it failed would be news
    the retry makes stale a minute later. (Past `faults.RETRY_WITHIN` no retry comes, so a
    sweep that never ran still ends in a notice.)"""
    kind = {Turn.FAILED: feed.FAILED, Turn.MISSED: feed.UNPICKED}.get(turn.status)
    if kind is None or not turn.chat_session_id or (verdict.get("delayed") or {}).get("kind") != kind:
        return False
    return bool(faults.retry_plan(turn.chat_session, turn, kind, now))


def _claim(turn: Turn, now, *, waiting_now: bool) -> dict | None:
    """What to say about `turn`, having recorded that it was said; None when there is
    nothing to say (or another process is saying it)."""
    if staleness.turn_started_by_agent(turn) or not wsvc.is_member(turn.initiator_user, turn.tenant_slug):
        return None
    if waiting_now:
        since = _waiting_since(turn)
        if now - since < WAIT_BEFORE or _behind_another(turn):
            return None
        item = _waiting_item(turn, now - since, _verdict(turn, now))
    else:
        if turn.status == Turn.CANCELLED and not _cut_off_unasked(turn):
            return None
        if _told_by_its_chat(turn) or _answered_elsewhere(turn):
            return None
        verdict = _verdict(turn, now)
        if _retry_coming(turn, verdict, now):
            return None
        item = _ended_item(turn, verdict)
    with transaction.atomic():
        locked = Turn.objects.select_for_update(of=("self",)).get(pk=turn.pk)
        if locked.status != turn.status or locked.events.filter(kind=NOTIFIED).exists():
            return None   # a retry landed (it is queued or running again), or another process told them
        recent = TurnEvent.objects.filter(kind=NOTIFIED, ts__gte=now - PER_CONVERSATION)
        if turn.chat_session_id and recent.filter(turn__chat_session_id=turn.chat_session_id).exists():
            return None
        if item.get("runner") and recent.filter(
                turn__initiator_user_id=turn.initiator_user_id, payload__runner=item["runner"]).exists():
            return None   # one notice per down computer, however many conversations wait on it
        payload = {"about": item["about"], **({"runner": item["runner"]} if item.get("runner") else {})}
        if not append_events(turn, [{"kind": NOTIFIED, "payload": payload}]):
            return None
    return item


# --- what it says ------------------------------------------------------------
#
# Every notice answers four things, in this order, in plain words (no "turn", "claim",
# "binding", "parked"): what happened, to which message, in which session and when; whether
# anyone is on it, and who (read from the session's own verdict, `feed.move_of` — the same
# `delayed` fact the /ide marker shows, so the two never disagree); what, if anything, the
# person needs to do; and where to look (the session, and the investigation when one holds it).

def _when(at: dt.datetime | None) -> str:
    return f"{at:%H:%M} UTC on {at:%a %d %b}" if at else "earlier"


def _names(turn: Turn) -> tuple[str, str, str]:
    """(the agent, what the message was, where it was). A private conversation is never named."""
    agent = turn.acting_agent
    name = agent.name if agent is not None else "the agent"
    if sensitivity.is_sensitive(turn):
        return name, "your message", "in a private conversation"
    subject = str((turn.origin_ref or {}).get("subject") or "").strip()
    title = (turn.chat_session.title if turn.chat_session_id else "") or ""
    what = f"your message “{subject[:120]}”" if subject else "your message"
    where = f"in the session “{title.strip()[:120]}”" if title.strip() and title.strip() != subject else ""
    return name, what, where


def _url(turn: Turn) -> str:
    session = turn.chat_session if turn.chat_session_id else None
    if session is not None and can_open(turn.initiator_user, session):
        return f"/w/{session.workspace_id}/sessions/{session.pk}"
    agent = turn.acting_agent
    return f"/w/{turn.tenant_slug}/agents/{agent.slug}" if agent is not None else "/"


def _clip(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= REASON_MAX else text[:REASON_MAX - 1].rstrip() + "…"


def _verdict(turn: Turn, now) -> dict:
    """The session's own verdict for the sender (`feed.move_of`): what its row and /ide
    marker say. `{}` for a message with no session to judge."""
    if not turn.chat_session_id:
        return {}
    return feed.move_of(feed.facts_for(turn.chat_session, viewer=turn.initiator_user), now)


def _holder(turn: Turn, verdict: dict) -> tuple[str, int | None]:
    """Who holds the fault and its investigation: the marker's `delayed` when the session
    is delayed, else whatever investigation names this message. ("", None) when nobody."""
    delayed = verdict.get("delayed") or {}
    if delayed:
        by = delayed.get("handled_by") or ""
        return ("" if by == feed.CANOPY else by), delayed.get("investigation_id")
    found = faults.investigations_for([(turn.pk, turn.created_at)]).get(str(turn.pk))
    if found is None:
        return "", None
    inv_id, by = found
    return ("" if by == feed.CANOPY else by), inv_id


def _investigation_url(turn: Turn, inv_id: int | None) -> str:
    if inv_id is None:
        return ""
    where = turn.chat_session.workspace_id if turn.chat_session_id else turn.tenant_slug
    return faults.investigation_path(where, inv_id)


def _owner_name(user) -> str:
    return (user.get_full_name() or user.first_name or user.username).strip() if user is not None else ""


def _personal(runner, user) -> bool:
    """`runner` is `user`'s own machine (a laptop, a desktop): theirs to switch back on. A
    cloud box they own is canopy's to run, not something they can walk over to."""
    return (runner is not None and runner.owner_id == user.pk
            and Runner.CLOUD not in (runner.kind, getattr(runner, "location", "")))


def _are(runners) -> str:
    return "is" if len(runners) == 1 else "are"


def _down(reach, user) -> dict | None:
    """The message waits on computers that are down: which, whose, and what brings them
    back. None when its computers are up (or it waits for another reason)."""
    if reach.kind not in (claim_reach.OFFLINE, claim_reach.PARKED) or not reach.runners:
        return None
    paused = reach.kind == claim_reach.PARKED
    names = ", ".join(r.name for r in reach.runners)
    state = "paused" if paused else "offline"
    if all(_personal(r, user) for r in reach.runners):
        fix = (f"Unpause {names} in Canopy (Runners → {reach.runners[0].name}); your message starts by itself "
               f"once it is running again." if paused else
               f"Turn on {names} and make sure Canopy is running on it; your message starts by itself once it "
               f"is back online.")
        return {"runner": names, "why": f"Your computer {names} {_are(reach.runners)} {state}.",
                "handled": "Only you can fix this: it is waiting for your own computer.", "todo": fix}
    resumes = (f" The first one resumes by itself at {_when(reach.held_until)}." if paused and reach.held_until
               else "")
    owners = sorted({_owner_name(r.owner) for r in reach.runners if r.owner_id not in (None, user.pk)} - {""})
    it = "it" if len(reach.runners) == 1 else "them"
    told = (f"Not you: only {' or '.join(owners)}, who {'owns' if len(owners) == 1 else 'own'} {it}, can bring "
            f"{it} back." if owners else f"Not you: {it} {_are(reach.runners)} shared, and the people who run "
                                         f"Canopy's computers look after {it}.")
    return {"runner": names, "why": f"The computer{'s' if len(reach.runners) > 1 else ''} that can run it "
                                    f"({names}) {_are(reach.runners)} {state}.{resumes}",
            "handled": told,
            "todo": "Nothing: it starts by itself once a computer is back, so there is no need to send it again."}


def _why_waiting(turn: Turn, reach) -> str:
    """Why a queued message has not started, in plain words (`waiting.explain` says the same
    for the run's own timeline, in the words of the people who run the computers)."""
    agent = turn.acting_agent
    name = agent.name if agent is not None else "The agent"
    if FleetHold.is_held():
        return "All agents are on hold right now, so nothing starts until the hold is lifted."
    if agent is not None and getattr(agent, "held", False):
        return f"{name} is on hold right now, so nothing sent to it starts until the hold is lifted."
    names = ", ".join(r.name for r in reach.runners)
    if reach.kind == claim_reach.LIVE:
        return f"The computer that runs {name} ({names}) is on but has not picked it up."
    if reach.kind == claim_reach.SIGNED_OUT:
        return (f"The computer that runs {name} ({names}) is on, but {reach.cli or 'Claude'} is signed out "
                f"there, so it cannot start.")
    return f"{name} has no computer set up that can run it."


def _waiting_item(turn: Turn, waited: dt.timedelta, verdict: dict) -> dict:
    name, what, where = _names(turn)
    minutes = int(waited.total_seconds() // 60)
    threshold = int(WAIT_BEFORE.total_seconds() // 60)
    happened = (f"You sent {what} to {name}{' ' + where if where else ''} at {_when(turn.created_at)}. "
                f"It has waited {minutes} minutes and {name} has not started on it yet.")
    by, inv_id = _holder(turn, verdict)
    item = {"about": "waiting", "title": f"Waiting {threshold}+ min: {name} hasn't started on {what}",
            "happened": happened, "why": "", "url": _url(turn), "investigation_url": _investigation_url(turn, inv_id)}
    if verdict.get("blocking") and verdict.get("why") == feed.PROMPT_HELD:
        return {**item, "handled": "Only you can fix this: there is unsent text in that session's prompt box, "
                                   "and your message is held behind it.",
                "todo": "Open the session and send or clear the text in its prompt box."}
    reach = claim_reach.turn_reach(turn)
    down = _down(reach, turn.initiator_user)
    if down is not None:
        return {**item, **down}
    todo = "Nothing: it starts by itself once a computer takes it, so there is no need to send it again."
    if by:
        handled = f"{by} is looking into why it has not started."
    elif reach.kind == claim_reach.UNROUTED:
        agent = turn.acting_agent
        owner = _owner_name(agent.owner) if agent is not None and agent.owner_id else ""
        handled = f"{name}'s admins have an alert about its setup."
        if agent is not None and agent.owner_id == turn.initiator_user_id:
            todo = (f"You own {name}, so this one is yours: give it a computer that can run it on its "
                    f"Settings page. Your message starts by itself then.")
        else:
            todo = (f"Nothing you can fix yourself: it starts by itself once {name}'s setup can run it."
                    + (f" If it is urgent, ask {owner}, who owns {name}." if owner else ""))
    else:
        handled = "No one has been asked to look into it yet: it is still in the queue."
    return {**item, "why": _why_waiting(turn, reach), "handled": handled, "todo": todo}


def _ending(turn: Turn) -> str:
    at = _when(turn.finished_at)
    runner = turn.claimed_by.name if turn.claimed_by_id else "its computer"
    return {
        Turn.FAILED: f"It failed at {at}, before {{name}} answered.",
        Turn.LOST: f"The computer it was running on ({runner}) stopped responding at {at}, so it never finished.",
        Turn.MISSED: f"No computer took it in time, and it was dropped at {at} without starting.",
        Turn.CANCELLED: f"It was cut off part-way at {at}, and canopy has no record of anyone stopping it.",
    }[turn.status]


_ENDED_TITLES = {
    Turn.FAILED: "{name} couldn't finish {what}",
    Turn.LOST: "{name} couldn't finish {what}",
    Turn.MISSED: "{name} never started {what}",
    Turn.CANCELLED: "{name} was cut off on {what}",
}


def _ended_item(turn: Turn, verdict: dict) -> dict:
    name, what, where = _names(turn)
    happened = (f"You sent {what} to {name}{' ' + where if where else ''} at {_when(turn.created_at)}. "
                + _ending(turn).format(name=name))
    by, inv_id = _holder(turn, verdict)
    item = {"about": turn.status, "title": _ENDED_TITLES[turn.status].format(name=name, what=what),
            "happened": happened, "why": "" if sensitivity.is_sensitive(turn) else _clip(turn.result_note),
            "url": _url(turn), "investigation_url": _investigation_url(turn, inv_id)}
    resend = "Your message did not get an answer, so if you still need one, send it again."
    if verdict.get("blocking") and verdict.get("why") == feed.PROMPT_HELD:
        return {**item, "handled": "Only you can fix this: there was unsent text in that session's prompt box, "
                                   "and your message was held behind it.",
                "todo": "Open the session, send or clear the text in its prompt box, then send your message again."}
    retried = faults.retried_how(turn)
    tried = "Canopy already tried it again once by itself, and that try did not finish either. " if retried else ""
    lost_mine = turn.status == Turn.LOST and _personal(turn.claimed_by, turn.initiator_user)
    if lost_mine:
        return {**item, "handled": tried + (f"{by} is looking into why it stopped." if by else
                                            f"It was running on your computer {turn.claimed_by.name}."),
                "todo": f"Check that {turn.claimed_by.name} is on and Canopy is running on it. {resend}"}
    if by:
        verb = "failed" if turn.status == Turn.FAILED else "stopped"
        return {**item, "handled": f"{tried}{by} is looking into why it {verb}.",
                "todo": f"Nothing, to get the problem fixed: {by} is on it. {resend}"}
    return {**item, "handled": f"{tried}No one is looking into it yet.", "todo": resend}


def _lines(item: dict) -> list[str]:
    why = item["why"]
    said = (f"Why: {why}" if item["about"] == "waiting" else f"What canopy recorded: {why}") if why else ""
    return [item["happened"], *([said] if said else []),
            f"Who is on it: {item['handled']}", f"What you need to do: {item['todo']}"]


def _push_body(item: dict) -> str:
    """The lock screen: who is on it and what to do — never the recorded error."""
    return _clip(f"{item['handled']} {item['todo']}")


def _tell(user, items: list[dict]) -> int:
    """One email and one push, however many of their messages are stuck."""
    first = items[0]
    title = first["title"] if len(items) == 1 else f"{len(items)} of your messages to agents are stuck"
    text, html = [], []
    for item in items:
        link = f"{base_url()}{item['url']}"
        lines = _lines(item)
        what = "the session" if "/sessions/" in item["url"] else "it in Canopy"   # `_url`'s fallback
        links = [f"Open {what}: {link}"]
        buttons = _button(link, f"Open {what}")
        if item["investigation_url"]:
            inv = f"{base_url()}{item['investigation_url']}"
            links.append(f"See the investigation: {inv}")
            buttons += _button(inv, "See the investigation")
        text.append("\n".join([item["title"], *lines, *links]))
        html.append(f"<p><strong>{escape(item['title'])}</strong></p>"
                    + "".join(f"<p>{escape(line)}</p>" for line in lines) + buttons)
    foot = "Canopy sent this automatically; no agent wrote it."
    emailed = bool(user.email) and _send(
        f"Canopy: {title}", "\n\n".join([*text, foot]) + "\n",
        "".join(html) + f"<p>{foot}</p>", user.email) == "sent"
    body = _push_body(first) if len(items) == 1 else "Open Canopy to see each one and who is on it."
    pushed = send_to_user(user, title, body, first["url"] if len(items) == 1 else "/ide", urgency="high")
    return int(bool(emailed or pushed))
