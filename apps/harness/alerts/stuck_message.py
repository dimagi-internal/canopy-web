"""Alert source `stuck_message`: a person's message that is stuck, from the moment it is
worth telling them until it moves.

An agent cannot report that it never ran, so canopy does, with fixed text written here and
no AI in the path. Two conditions, per message a person sent (email, web chat, Slack):

* **waiting** — queued past `WAIT_BEFORE` with nothing ahead of it in its conversation;
* **ended** — over without an answer (`_ended`): it failed, its computer was lost, it
  waited too long and was dropped, or it was cut off and no stop is on record.

ONE ALERT PER FAULT. A message a failure investigation holds is NOT raised here: its
`turn_failure` alert is the one alert, and it informs the sender, in these same words
(`informs_for`, `Raise.inform`). Several of a person's messages waiting on one of their
own computers that is down are one alert (`computer:<runner>:<user>`), not one each.

WHO HAS IT. The sender, when the fix is theirs (their own computer is offline or paused,
their unsent text holds the message, the agent they own has no computer that can run it,
their own laptop stopped mid-message): the alert is handed to them, which is the
framework's one notification. Otherwise nobody (no one is on it yet, or someone else's
computer is down): it is unassigned, and the sender is informed once (`Raise.inform`).

Each alert says, in this order and in plain words (no "turn", "claim", "binding",
"parked"): what happened (which message, which session, when); who is on it — the
session's own verdict (`feed.move_of`'s `delayed`), so the alert and the /ide marker
agree; what the person needs to do (usually nothing); and the session's link.

IT CLOSES BY ITSELF (`reconcile` stops reporting it): the message starts, the retry
canopy made lands (it is queued or running again), a newer message follows it in its
conversation, an investigation takes it, or `FORGET` passes. Not raised at all: a stop
someone made, a message refused by a rule (apps/admission tells them), a failed web chat
that already pushed "failed" on its finish (`push.services._send_finish`, when it asked
to hear about every completion), a fault canopy is about to retry by itself
(`faults.retry_plan`), or an agent's own work, which includes what canopy itself posts into a
conversation (a session it started reported back).

A SCHEDULED RUN is nobody's message, but whoever set the schedule up is waiting on it, and the
run is not made up. When it was aborted because it could not be done (a login refused, or the
agent said so: `schedule_turns.IF_IT_CANNOT_BE_DONE`), `informs_for` tells them too, once per
schedule per outage. An agent's own schedule is its owner's to hear about.

Seen by the sender only: they may open the session or dismiss it.
"""
from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict

from django.db.models import Max, Q
from django.utils import timezone

from apps.attention import plain
from apps.attention.alerts import DISMISS, Action, Inform, Raise
from apps.canopy_sessions import faults, feed, staleness
from apps.harness import claim_reach, login_refusal, mail_reading, sensitivity, turn_asker
from apps.harness.models import FailureInvestigation, FleetHold, Runner, Turn
from apps.harness.routing import EXECUTING
from apps.harness.routing_orders import blocking_turn
from apps.push.services import can_open
from apps.workspaces import services as wsvc
from apps.workspaces.links import base_url

logger = logging.getLogger(__name__)

KIND = "stuck_message"
SEVERITY = "action"
HANDLER = "source"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = (DISMISS.id,)

#: A healthy message is picked up in seconds; this long is worth interrupting someone for.
WAIT_BEFORE = dt.timedelta(minutes=15)
#: How long after a message ended it is looked at, so a resend or a retry can land first.
ENDED_AFTER = dt.timedelta(minutes=3)
#: Older than this, the news is stale: the alert closes, and nobody hears about last week.
FORGET = dt.timedelta(hours=24)
#: Messages looked at per condition per pass. A source reports its COMPLETE set, so this
#: is a safety cap, far above what is ever stuck at once.
PER_TICK = 500

_WAITING_ORIGINS = (Turn.ORIGIN_EMAIL, Turn.ORIGIN_CANOPY_WEB_CHAT, Turn.ORIGIN_SLACK)
_ENDED_ORIGINS = (Turn.ORIGIN_EMAIL, Turn.ORIGIN_CANOPY_WEB_CHAT)
_ENDED_STATUSES = (Turn.FAILED, Turn.LOST, Turn.MISSED, Turn.CANCELLED)
REASON_MAX = 400


# --- what is stuck -----------------------------------------------------------

def _from_people(origins):
    """Messages a person sent themselves (`staleness.person_turn_q`). Canopy's own news in a conversation
    (a session it started reported back, went idle, was approved) names the accountable person as its
    initiator, but they sent nothing and wait on nothing."""
    return (Turn.objects.filter(staleness.person_turn_q(), origin__in=origins, initiator_user__isnull=False,
                                initiator_user__is_active=True, rides_turn__isnull=True, job="")
            .select_related("agent", "chat_session__agent", "initiator_user"))


def _waiting(now):
    queued = _from_people(_WAITING_ORIGINS).filter(
        status=Turn.QUEUED, created_at__lte=now - WAIT_BEFORE, created_at__gte=now - FORGET)
    return list(queued.order_by("created_at")[:PER_TICK])


def _ended(now):
    over = _from_people(_ENDED_ORIGINS).filter(
        status__in=_ENDED_STATUSES, finished_at__lte=now - ENDED_AFTER, finished_at__gte=now - FORGET)
    return list(over.order_by("finished_at")[:PER_TICK])


def _waiting_since(turn: Turn) -> dt.datetime:
    """When it could last have started: asked, put back in the queue, or the message
    before it in its conversation ended, whichever is latest."""
    times = [turn.created_at,
             turn.events.filter(kind="status").aggregate(m=Max("ts"))["m"]]
    if turn.chat_session_id:
        # A scheduled or dispatched run names the conversation it opened as `canopy_session`, and
        # holds it just the same (`blocking_turn`).
        times.append(Turn.objects.filter(Q(chat_session_id=turn.chat_session_id)
                                         | Q(canopy_session_id=turn.chat_session_id), claimed_at__isnull=False)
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
    """`faults.sweep` is about to pick it up by itself: the session's own verdict says so for
    a failed message, `faults.retry_plan` for one dropped unclaimed. Telling the person it
    failed would be news the retry makes stale a minute later. (Past `faults.RETRY_WITHIN` no retry comes, so a
    sweep that never ran still ends in a notice.)"""
    if verdict.get("why") == feed.RESUMING_WHY:
        return True
    if turn.status != Turn.MISSED or (verdict.get("delayed") or {}).get("kind") != feed.UNPICKED:
        return False
    return bool(faults.retry_plan(turn.chat_session, turn, feed.UNPICKED, now))


def item_for(turn: Turn, now) -> dict | None:
    """What to say about `turn` now, or None when it is not stuck (or not the sender's news)."""
    if staleness.turn_started_by_agent(turn) or not wsvc.is_member(turn.initiator_user, turn.tenant_slug):
        return None
    if turn.status == Turn.QUEUED:
        since = _waiting_since(turn)
        if now - since < WAIT_BEFORE or _behind_another(turn):
            return None
        return _waiting_item(turn, now - since, _verdict(turn, now))
    if turn.status not in _ENDED_STATUSES or turn.origin not in _ENDED_ORIGINS:
        return None
    if turn.status == Turn.CANCELLED and not _cut_off_unasked(turn):
        return None
    if _told_by_its_chat(turn) or _answered_elsewhere(turn):
        return None
    verdict = _verdict(turn, now)
    if _retry_coming(turn, verdict, now):
        return None
    return _ended_item(turn, verdict)


def stuck(now) -> list[tuple[Turn, dict]]:
    """Every stuck message a person sent, with what to say about it: one per conversation
    (its oldest waiting message; the rest wait behind it)."""
    out, said = [], set()
    for look in (_waiting, _ended):
        for turn in look(now):
            if turn.chat_session_id is not None and turn.chat_session_id in said:
                continue
            try:
                item = item_for(turn, now)
            except Exception:  # noqa: BLE001 — one message must not hide the rest
                logger.exception("stuck_message: could not look at turn %s", turn.pk)
                continue
            if item is not None:
                out.append((turn, item))
                said.add(turn.chat_session_id)
    return out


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


#: Events only an agent at work leaves: it had the message and had begun on it.
_WORK_EVENTS = ("assistant", "tool_start")


def _had_begun(turn: Turn) -> bool:
    """Had the agent started on it when it ended? Then "it never answered" is not the whole
    story: part of the work may be done, and sending the message again could repeat it."""
    return turn.events.filter(kind__in=_WORK_EVENTS).exists()


def _handled(turn: Turn, by: str, inv_id: int | None, why: str) -> tuple[str, str]:
    """(who is on it, what that leaves the reader to do about the FAULT) when `by` holds it.

    An agent holding an investigation is working it. A person holding one was only ASSIGNED
    it by canopy, which cannot know whether they have looked: never say they are looking into
    it, and least of all to that person."""
    inv = (FailureInvestigation.objects.filter(pk=inv_id, status=FailureInvestigation.ESCALATED,
                                               handler__isnull=False).only("pk", "handler").first()
           if inv_id is not None else None)
    if inv is None:
        return f"{by} is looking into why it {why}.", f"Nothing, to get the problem fixed: {by} is on it."
    if inv.handler_id == turn.initiator_user_id:
        return ("No one is looking into it right now. Canopy could not settle it by itself, so it is assigned to you.",
                "The investigation says what is needed. If that is not something you can do, ask an agent to take it.")
    return (f"Canopy could not settle it by itself and passed it to {by}.",
            f"Nothing, to get the problem fixed: it is with {by}.")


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
        fix = (f"Unpause {names} in Canopy on its own page; your message starts by itself "
               f"once it is running again." if paused else
               f"Turn on {names} and make sure Canopy is running on it; your message starts by itself once it "
               f"is back online.")
        return {"runner": names, "why": f"Your computer {names} {_are(reach.runners)} {state}.",
                "handled": "Only you can fix this: it is waiting for your own computer.", "todo": fix, "theirs": True}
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
    if reach.reason and mail_reading.mailbox_of(turn):
        return f"No computer that is on can read {name}'s mailbox: its Google sign-in there has to be renewed."
    return f"{name} has no computer set up that can run it."


def _waiting_item(turn: Turn, waited: dt.timedelta, verdict: dict) -> dict:
    name, what, where = _names(turn)
    minutes = int(waited.total_seconds() // 60)
    threshold = int(WAIT_BEFORE.total_seconds() // 60)
    happened = (f"You sent {what} to {name}{' ' + where if where else ''} at {_when(turn.created_at)}. "
                f"It has waited {minutes} minutes and {name} has not started on it yet.")
    by, inv_id = _holder(turn, verdict)
    item = {"about": "waiting", "title": f"Waiting {threshold}+ min: {name} hasn't started on {what}",
            "happened": happened, "why": "", "url": _url(turn), "investigation_id": inv_id,
            "investigation_url": _investigation_url(turn, inv_id), "theirs": False}
    if verdict.get("blocking") and verdict.get("why") == feed.PROMPT_HELD:
        return {**item, "handled": "Only you can fix this: someone typed text in that session and did not send it, "
                                   "and your message is held behind it.",
                "todo": "Open the session and send or clear that text.", "theirs": True}
    reach = claim_reach.turn_reach(turn)
    down = _down(reach, turn.initiator_user)
    if down is not None:
        return {**item, **down}
    todo = "Nothing: it starts by itself once a computer takes it, so there is no need to send it again."
    if by:
        handled = _handled(turn, by, inv_id, "has not started")[0]
    elif reach.kind == claim_reach.UNROUTED:
        agent = turn.acting_agent
        owner = _owner_name(agent.owner) if agent is not None and agent.owner_id else ""
        handled = f"{name}'s admins have an alert about its setup."
        if agent is not None and agent.owner_id == turn.initiator_user_id:
            todo = (f"You own {name}, so this one is yours: give it a computer that can run it on its "
                    f"Settings page. Your message starts by itself then.")
            item["theirs"] = True
        else:
            todo = (f"Nothing you can fix yourself: it starts by itself once {name}'s setup can run it."
                    + (f" If it is urgent, ask {owner}, who owns {name}." if owner else ""))
    else:
        handled = "No one has been asked to look into it yet: it is still in the queue."
    return {**item, "why": _why_waiting(turn, reach), "handled": handled, "todo": todo}


def _ending(turn: Turn, begun: bool) -> str:
    at = _when(turn.finished_at)
    if begun and turn.status == Turn.FAILED:
        return f"It was cut off by an error at {at}, after {{name}} had started working on it."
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
    begun = _had_begun(turn)
    happened = (f"You sent {what} to {name}{' ' + where if where else ''} at {_when(turn.created_at)}. "
                + _ending(turn, begun).format(name=name))
    by, inv_id = _holder(turn, verdict)
    item = {"about": turn.status, "title": _ENDED_TITLES[turn.status].format(name=name, what=what),
            "happened": happened, "why": "" if sensitivity.is_sensitive(turn) else _clip(turn.result_note),
            "url": _url(turn), "investigation_id": inv_id, "investigation_url": _investigation_url(turn, inv_id),
            "theirs": False}
    resend = (f"{name} had already started, so part of it may be done: open the session to see how far it got "
              f"before you ask again." if begun else
              "Your message did not get an answer, so if you still need one, send it again.")
    if verdict.get("blocking") and verdict.get("why") == feed.PROMPT_HELD:
        return {**item, "handled": "Only you can fix this: someone typed text in that session and did not send it, "
                                   "and your message was held behind it.",
                "todo": "Open the session, send or clear that text, then send your message again.",
                "theirs": True}
    retried = faults.retried_how(turn)
    tried = "Canopy already tried it again once by itself, and that try did not finish either. " if retried else ""
    lost_mine = turn.status == Turn.LOST and _personal(turn.claimed_by, turn.initiator_user)
    if lost_mine:
        return {**item, "handled": tried + (_handled(turn, by, inv_id, "stopped")[0] if by else
                                            f"It was running on your computer {turn.claimed_by.name}."),
                "todo": f"Check that {turn.claimed_by.name} is on and Canopy is running on it. {resend}",
                "theirs": not by}
    if by:
        verb = "failed" if turn.status == Turn.FAILED else "stopped"
        handled, todo = _handled(turn, by, inv_id, verb)
        return {**item, "handled": tried + handled, "todo": f"{todo} {resend}"}
    return {**item, "handled": f"{tried}No one is looking into it yet.", "todo": resend}


def _lines(item: dict) -> list[str]:
    why = item["why"]
    said = (f"Why: {why}" if item["about"] == "waiting" else f"What canopy recorded: {why}") if why else ""
    return [item["happened"], *([said] if said else []),
            f"Who is on it: {item['handled']}", f"What you need to do: {item['todo']}"]


def _push_body(item: dict) -> str:
    """The lock screen: who is on it and what to do — never the recorded error."""
    return _clip(f"{item['handled']} {item['todo']}")


# --- the source ----------------------------------------------------------------------

def _workspace(turn: Turn) -> str:
    return turn.chat_session.workspace_id if turn.chat_session_id else turn.tenant_slug


def _scopes(turn: Turn) -> tuple[str, ...]:
    agent = turn.acting_agent
    return (f"workspace:{_workspace(turn)}", *([f"agent:{agent.slug}"] if agent is not None else []),
            *([f"session:{turn.chat_session_id}"] if turn.chat_session_id else []))


def _absolute(url: str) -> str:
    return url if url.startswith(("http://", "https://")) else f"{base_url()}{url}"


def text(item: dict, *, links: bool = False) -> str:
    """What happened, why, who is on it and what to do. With `links`, the session's and the
    investigation's addresses too: for a notice whose one button opens the investigation.
    Without, the alert's own link (`Raise.url`, the session) is the one place to go."""
    out = _lines(item)
    if links:
        out.append(f"Open the session: {_absolute(item['url'])}")
        if item.get("investigation_url"):
            out.append(f"See the investigation: {_absolute(item['investigation_url'])}")
    return "\n".join(out)


def push_text(item: dict) -> str:
    """The lock screen: who is on it and what to do, never the recorded error."""
    return _push_body(item)


def _one(turn: Turn, item: dict) -> Raise:
    user = turn.initiator_user_id
    theirs = bool(item["theirs"])
    return Raise(
        subject_key=f"turn:{turn.pk}",
        workspace=_workspace(turn),
        title=item["title"],
        url=item["url"],
        scopes=_scopes(turn),
        body=text(item),
        # What is true, not how long it has been: the minutes waited change every tick.
        fingerprint=f"{item['about']}:{'theirs' if theirs else 'informed'}:{item.get('runner', '')}",
        handler_user=user if theirs else None,
        inform=() if theirs else (Inform(user=user, key=f"turn:{turn.pk}", title=item["title"],
                                         body=text(item), url=item["url"], push=push_text(item)),),
    )


def _computer(user_id: int, runner: str, entries: list[tuple[Turn, dict]]) -> Raise:
    """One person's messages waiting on one of their own computers that is down: one alert,
    whose subject is the computer, so a second message waiting on it adds no second notice."""
    turn, first = entries[0]
    threshold = int(WAIT_BEFORE.total_seconds() // 60)
    title = (first["title"] if len(entries) == 1 else
             f"Waiting {threshold}+ min: {len(entries)} of your messages wait on your computer {runner}")
    body = "\n".join([*(item["happened"] for _t, item in entries), f"Why: {first['why']}",
                      f"Who is on it: {first['handled']}", f"What you need to do: {first['todo']}",
                      *(f"Open the session: {_absolute(item['url'])}" for _t, item in entries[1:])])
    scopes = tuple(dict.fromkeys(sc for t, _i in entries for sc in _scopes(t)))
    return Raise(subject_key=f"computer:{runner}:{user_id}", workspace=_workspace(turn), title=title,
                 url=first["url"], scopes=scopes, body=body, fingerprint=f"computer:{runner}",
                 handler_user=user_id)


def reconcile(now) -> list[Raise]:
    """Every stuck message no investigation holds. One held by an investigation is that
    investigation's `turn_failure` alert, which informs its sender (`informs_for`)."""
    mine: dict[tuple[int, str], list] = defaultdict(list)
    raises = []
    for turn, item in stuck(now):
        if item["investigation_id"] is not None:
            continue
        if item.get("runner") and item["theirs"]:
            mine[(turn.initiator_user_id, item["runner"])].append((turn, item))
        else:
            raises.append(_one(turn, item))
    for (user_id, runner), entries in mine.items():
        raises.append(_computer(user_id, runner, entries))   # one subject, however many wait on it
    return raises


def informs_for(inv, now=None) -> tuple[Inform, ...]:
    """The senders of stuck messages `inv` holds, each told once, in this source's words
    (with the investigation's page): what `turn_failure` informs instead of a second alert."""
    now = now or timezone.now()
    ids = [str(t) for t in inv.turn_ids or []]
    turns = (_from_people(_WAITING_ORIGINS).filter(pk__in=ids, created_at__gte=now - FORGET)
             .select_related("agent", "chat_session__agent", "initiator_user", "claimed_by"))
    out = []
    for turn in turns:
        try:
            item = item_for(turn, now)
        except Exception:  # noqa: BLE001 — one message must not stop the alert
            logger.exception("stuck_message: could not word turn %s for investigation %s", turn.pk, inv.pk)
            continue
        if item is None or item["investigation_id"] != inv.pk:
            continue
        out.append(Inform(user=turn.initiator_user_id, key=f"turn:{turn.pk}", title=item["title"],
                          body=text(item, links=True), url=item["url"],
                          push=push_text(item)))
    return (*out, *_missed_runs(inv, ids, now))


def _missed_runs(inv, ids: list[str], now) -> list[Inform]:
    """Who set up each scheduled run that `inv`'s fault stopped before it was done. Keyed by the
    outage (when it was last resolved), so the same fault coming back is told again."""
    out = {}
    turns = (Turn.objects.filter(pk__in=ids, origin=Turn.ORIGIN_CANOPY_SCHEDULER, status=Turn.FAILED, job="",
                                 created_at__gte=now - FORGET)
             .select_related("agent__owner", "initiator_user", "claimed_by").order_by("created_at"))
    for turn in turns:
        ref = turn.origin_ref or {}
        person = turn_asker.accountable_person(turn) or (turn.agent.owner if turn.agent is not None else None)
        if (not ref.get("schedule_id") or person is None or turn.agent is None
                or not login_refusal.aborted(turn.result_note)
                or not wsvc.is_member(person, turn.tenant_slug)):
            continue
        key = f"schedule:{ref['schedule_id']}:{inv.resolved_at.isoformat() if inv.resolved_at else 'first'}"
        name, run = turn.agent.name, str(ref.get("schedule_name") or "its scheduled run")[:120]
        by, inv_id = _holder(turn, {})
        google = login_refusal.google_login_refused(turn.result_note)
        said = login_refusal.gave_up(turn.result_note)
        why = (f": Google refused {name}'s login" if google else
               f": {_clip(said).rstrip('.')}" if said and not plain.jargon(said) else " before it was done")
        handled, todo = (_handled(turn, by, inv_id, "failed") if by else
                         ("No one is looking into it yet.",
                          f"Reconnect {name}'s Google login, or ask who runs it to." if google else
                          f"Ask {name} what stopped it."))
        lines = [f"{name} started “{run}” at {_when(turn.created_at)} and had to stop{why}. "
                 f"What it was due to send may not have gone out.",
                 f"Who is on it: {handled}",
                 f"What you need to do: {todo} This run is not run again by itself: once it is fixed, "
                 f"press Run now on the schedule if you still need it."]
        if inv_id is not None:
            lines.append(f"See the investigation: {_absolute(_investigation_url(turn, inv_id))}")
        out.setdefault(key, Inform(
            user=person.pk, key=key, title=f"{name} couldn't finish “{run}”" + (": its Google login was refused" if google else ""),
            body="\n".join(lines), url=f"/w/{turn.tenant_slug}/agents/{turn.agent.slug}",
            push=f"{handled} It is not run again by itself."))
    return list(out.values())


def actions(alert, user) -> list[Action]:
    """The sender's alone: open the session, or dismiss it."""
    if alert.handler_user_id not in (None, user.pk):
        return []
    if alert.handler_user_id is None and not _sent_by(alert, user):
        return []
    return [Action("open", "Open the session", False, href=alert.url), DISMISS]


def _sent_by(alert, user) -> bool:
    kind, _, key = alert.subject_key.partition(":")
    if kind == "turn":
        return Turn.objects.filter(pk=key, initiator_user_id=user.pk).exists()
    return kind == "computer" and key.rsplit(":", 1)[-1] == str(user.pk)


def perform(alert, user, action_id) -> None:
    raise ValueError(f"stuck_message has no handler for {action_id!r}")
