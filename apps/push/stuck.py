"""Telling a person their message is stuck, with no AI in the path.

An agent cannot report that it never ran, so canopy does: fixed text, written here and
sent off the off-request clock (apps/common/ticks.py) as an email and a push to whoever
sent the message. Two cases, each said once per run:

* **waiting** — queued past `WAIT_BEFORE` with nothing ahead of it in its conversation;
  the reason is `harness.waiting.explain`'s, the sentence the run's own timeline shows;
* **ended** — over without an answer (`_ended`): it failed, its computer was lost, its
  time ran out, or it was cut off and no stop is on record.

Not said: a stop someone made, a message refused by a rule (apps/admission tells them),
a failed web chat (the chat shows it, and `services._send_finish` pushes it), a message
already followed by a newer one in its conversation, or an agent's own work.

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

from apps.canopy_sessions import staleness
from apps.harness import sensitivity, waiting
from apps.harness.ledger import append_events
from apps.harness.models import Turn, TurnEvent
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


def _claim(turn: Turn, now, *, waiting_now: bool) -> dict | None:
    """What to say about `turn`, having recorded that it was said; None when there is
    nothing to say (or another process is saying it)."""
    if staleness.turn_started_by_agent(turn) or not wsvc.is_member(turn.initiator_user, turn.tenant_slug):
        return None
    if waiting_now:
        since = _waiting_since(turn)
        if now - since < WAIT_BEFORE or _behind_another(turn):
            return None
        item = _waiting_item(turn, now - since, waiting.explain(turn, now))
    else:
        if turn.status == Turn.CANCELLED and not _cut_off_unasked(turn):
            return None
        if turn.origin == Turn.ORIGIN_CANOPY_WEB_CHAT and turn.status == Turn.FAILED:
            return None
        if _answered_elsewhere(turn):
            return None
        item = _ended_item(turn)
    with transaction.atomic():
        locked = Turn.objects.select_for_update(of=("self",)).get(pk=turn.pk)
        if locked.status != turn.status or locked.events.filter(kind=NOTIFIED).exists():
            return None
        if turn.chat_session_id and TurnEvent.objects.filter(
                turn__chat_session_id=turn.chat_session_id, kind=NOTIFIED,
                ts__gte=now - PER_CONVERSATION).exists():
            return None
        if not append_events(turn, [{"kind": NOTIFIED, "payload": {"about": item["about"]}}]):
            return None
    return item


# --- what it says ------------------------------------------------------------

def _names(turn: Turn) -> tuple[str, str]:
    """(the agent, what the message was). A private conversation is never named."""
    agent = turn.acting_agent
    name = agent.name if agent is not None else "The agent"
    if sensitivity.is_sensitive(turn):
        return name, "a private conversation"
    subject = str((turn.origin_ref or {}).get("subject") or "").strip()
    title = subject or (turn.chat_session.title if turn.chat_session_id else "") or ""
    return name, f"“{title[:120]}”" if title.strip() else "your message"


def _url(turn: Turn) -> str:
    session = turn.chat_session if turn.chat_session_id else None
    if session is not None and can_open(turn.initiator_user, session):
        return f"/w/{session.workspace_id}/sessions/{session.pk}"
    agent = turn.acting_agent
    return f"/w/{turn.tenant_slug}/agents/{agent.slug}" if agent is not None else "/"


def _clip(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= REASON_MAX else text[:REASON_MAX - 1].rstrip() + "…"


def _waiting_item(turn: Turn, waited: dt.timedelta, why: str) -> dict:
    name, what = _names(turn)
    return {
        "about": "waiting",
        "title": f"{name} hasn't started on {what}",
        "lead": f"It has been waiting {int(waited.total_seconds() // 60)} minutes and no computer has picked it up.",
        "why": _clip(why),
        "next": "It is still in the queue and starts by itself once a computer takes it, so there is no need "
                "to send it again.",
        "url": _url(turn),
    }


_ENDINGS = {
    Turn.FAILED: "It failed before it finished.",
    Turn.LOST: "The computer it was running on stopped responding.",
    Turn.MISSED: "It waited too long for a computer and was dropped.",
    Turn.CANCELLED: "It was cut off part-way, and canopy has no record of anyone stopping it.",
}


def _ended_item(turn: Turn) -> dict:
    name, what = _names(turn)
    return {
        "about": turn.status,
        "title": f"{name} stopped without finishing {what}",
        "lead": _ENDINGS[turn.status],
        "why": _clip(turn.result_note),
        "next": "If you still need it, send it again.",
        "url": _url(turn),
    }


def _tell(user, items: list[dict]) -> int:
    """One email and one push, however many of their messages are stuck."""
    first = items[0]
    title = first["title"] if len(items) == 1 else f"{len(items)} of your messages to agents are stuck"
    text, html = [], []
    for item in items:
        link = f"{base_url()}{item['url']}"
        lines = [item["title"], item["lead"], *([f"Why: {item['why']}"] if item["why"] else []), item["next"]]
        text.append("\n".join([*lines, f"Open it: {link}"]))
        html.append(f"<p><strong>{escape(lines[0])}</strong></p>"
                    + "".join(f"<p>{escape(line)}</p>" for line in lines[1:])
                    + _button(link, "Open in Canopy"))
    foot = "Canopy sent this automatically; no agent wrote it."
    emailed = bool(user.email) and _send(
        f"Canopy: {title}", "\n\n".join([*text, foot]) + "\n",
        "".join(html) + f"<p>{foot}</p>", user.email) == "sent"
    pushed = send_to_user(user, title, first["lead"], first["url"] if len(items) == 1 else "/ide", urgency="high")
    return int(bool(emailed or pushed))
