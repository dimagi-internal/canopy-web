"""Push policy. The only place that decides WHETHER to push.

You are pushed about what lands on your supervisor FEED, and only that:
a session asking you something, or a session that
finished and is waiting for your next prompt — each sent only to someone the
feed rule (`canopy_sessions.feed`) puts it in front of. Tasks waiting on you
(open asks, tasks parked on a person) are not on the feed and do not push;
their count is still snapshotted per agent, because the live Waiting on you
badge reads it.
"""
from __future__ import annotations

import datetime as dt
import json
import logging

import requests
from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone
from pywebpush import WebPushException, webpush

from apps.agents.models import Agent
from apps.canopy_sessions.models import Message, Session
from apps.agents.models import AgentTask
from apps.harness import sensitivity
from apps.harness.models import Turn
from apps.workspaces import testpeople

from .models import AgentWaitingSnapshot, PushSubscription, session_idle_minutes_for

logger = logging.getLogger(__name__)


def _dirty_set() -> set[int]:
    """The agents marked in THIS connection's current transaction.

    Lives on the connection, not the module: connections are thread-local
    (django/utils/connection.py:41) while a module global is not, so two
    concurrent requests shared one set — and whichever committed first drained
    BOTH, recomputing the other thread's agent on a connection that could not
    yet see its uncommitted rows. That agent's push was silently dropped. Per
    connection is at most one transaction's worth plus any residue from a
    rolled-back transaction, which _flush recomputes harmlessly because
    refresh_agent_waiting re-reads the truth from the DB and pushes only on
    an increase.
    """
    if not hasattr(connection, "_push_dirty"):
        connection._push_dirty = set()
    return connection._push_dirty


class _NoRedirectSession(requests.Session):
    """A push service answers a send itself; it never redirects one. A redirect
    is the cheapest way past the public-address check the endpoint passed at
    subscribe time (apps/push/api.py), so it is not followed."""

    def post(self, url, data=None, json=None, **kwargs):
        kwargs["allow_redirects"] = False
        return super().post(url, data=data, json=json, **kwargs)


# How long the push service holds a push for a device it cannot reach right
# now. pywebpush's default TTL is 0, which means deliver now or drop it. An Android
# phone in Doze is not reachable "now", so a push sent while it sits idle is
# discarded by FCM while canopy-web counts it as sent, and a person misses a
# sign-in request that went to their only, working subscription. Notifications collapse by title (sw-push.js), so a late
# delivery replaces a stale one instead of stacking.
DEFAULT_TTL = 12 * 3600
# Normal urgency lets the device batch delivery to save battery. A push someone
# must act on within minutes (a sign-in approval, a session asking a question)
# passes "high", which wakes a dozing phone.
URGENCIES = ("very-low", "low", "normal", "high")


def _send_one(sub: PushSubscription, payload: dict, *, ttl: int = DEFAULT_TTL,
              urgency: str = "normal") -> None:
    """The raw send. Patched in tests — keep it dependency-free and dumb."""
    webpush(
        subscription_info={
            "endpoint": sub.endpoint,
            "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
        },
        data=json.dumps(payload),
        vapid_private_key=settings.VAPID_PRIVATE_KEY,
        vapid_claims={"sub": settings.VAPID_SUBJECT},
        requests_session=_NoRedirectSession(),
        ttl=ttl,
        headers={"Urgency": urgency},
        timeout=10,  # pywebpush's own default is dead code: send() pops a key that is
                     # always present, so None reaches requests.post. Unbounded here
                     # would hold a request thread forever — and the bare except below
                     # cannot catch a hang.
    )


def send_to_user(user, title: str, body: str, url: str, count: int | None = None, *,
                 ttl: int = DEFAULT_TTL, urgency: str = "normal", kind: str | None = None) -> int:
    """Push to every browser this user has registered. Returns sends that stuck.

    A "stuck" send is one the push service ACCEPTED, not one the device showed:
    it holds the push for `ttl` seconds when the device is offline or dozing.

    A subscription dies silently when the app is uninstalled — the push service
    starts returning 404/410. That is the only reliable signal we get, so we
    prune on it. Any other failure is the service's problem, not the
    subscription's: count it and keep the row.

    `count` (optional) rides along in the payload so the service worker's
    `push` listener can set the app-icon badge from a push that arrives while
    the app is closed — SupervisorPage.setBadge only runs on mount, so without
    this the badge goes stale until the app is next opened.

    `kind` (optional) tells the service worker what sort of notification this
    is: `"decision"` is a request waiting on this person's yes or no, which
    `sw-push.js` keeps on screen with a "Review & decide" button instead of
    letting it fade like an alert.
    """
    if not settings.VAPID_PRIVATE_KEY:
        return 0  # push not configured — stay silent rather than raise
    if testpeople.is_test(user):
        return 0  # a test person is never notified (apps/workspaces/testpeople.py)
    if urgency not in URGENCIES:
        raise ValueError(f"urgency must be one of {URGENCIES}, not {urgency!r}")
    payload = {"title": title, "body": body, "url": url}
    if count is not None:
        payload["count"] = count
    if kind is not None:
        payload["kind"] = kind
    sent = 0
    for sub in list(user.push_subscriptions.all()):
        try:
            _send_one(sub, payload, ttl=ttl, urgency=urgency)
            sent += 1
            # Logged on success too: without it "am I getting notifications?"
            # could not be answered from the logs — a working pipe and a
            # silent one both left no trace. Ids only, never the title or body:
            # they name people, agents and conversations, and an application log
            # is read by more people, kept longer and shipped elsewhere.
            logger.info("push: sent sub=%s user=%s urgency=%s", sub.pk, user.pk, urgency)
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                logger.info("push: pruning dead subscription %s (%s)", sub.pk, status)
                sub.delete()
            else:
                PushSubscription.objects.filter(pk=sub.pk).update(
                    failure_count=sub.failure_count + 1
                )
                logger.warning("push: send failed sub=%s status=%s: %s", sub.pk, status, exc)
        except Exception:  # noqa: BLE001
            logger.exception("push: unexpected send failure sub=%s", sub.pk)
    return sent


def refresh_agent_waiting(agent: Agent) -> None:
    """Recompute and store this agent's waiting_count — the Waiting on you badge's source.

    Saving the snapshot is what moves the badge live (`realtime.signals`
    fans a `supervisor.waiting` frame out on it). It does NOT push: waiting tasks
    are not on the supervisor feed, and you are pushed only about the feed.
    """
    # Everything on this agent that needs a human — `agents.services.waiting_q`,
    # the one definition (open asks + live tasks parked on a person). A stored figure
    # every viewer shares, so it counts only what anyone may read (`task_read_q(None)`).
    from apps.agents.services import task_read_q, waiting_q

    count = AgentTask.objects.filter(task_read_q(None), waiting_q(), agent=agent).count()
    snap, created = AgentWaitingSnapshot.objects.get_or_create(agent=agent)
    if created or count != snap.waiting_count:
        snap.waiting_count = count
        snap.save(update_fields=["waiting_count", "updated_at"])


def agent_audience(agent) -> list:
    """Who hears about this agent: its owner; else the people who run it.

    Pushing to `agent.owner` alone would notify nobody for most of the fleet: most
    agents (hal, eva, ada, …) have no owner, so "Hal needs you" would be
    computed, snapshotted and silently dropped. The session
    ACL already hit the same wall and settled on `Agent.is_admin`'s people
    (`canopy_sessions/access.py`, leg 4); this is that set, narrowest first —
    explicit admins who are still members, then the workspace's owners — so a
    workspace with an explicit admin does not also buzz every owner.
    """
    if not agent.workspace_id:
        return []
    from django.contrib.auth import get_user_model

    from apps.workspaces import services as wsvc

    # Inherited owners count as members and owners (`effective_memberships`):
    # an org owner administers every division below it, and is the person who
    # should hear that one of its agents is waiting.
    member_ids = wsvc.member_user_ids(agent.workspace_id)
    owner = getattr(agent, "owner", None)
    # An owner who has left the workspace is not pushed: the agent's work is
    # no longer theirs to see, and the people who now run it are below.
    if owner is not None and owner.pk in member_ids:
        return [owner]
    admins = [g.user for g in agent.admin_grants.select_related("user")
              .filter(user_id__in=member_ids)]
    if admins:
        return admins
    owner_ids = wsvc.owner_user_ids(agent.workspace_id)
    return list(get_user_model().objects.filter(pk__in=owner_ids).order_by("pk"))


def _flush() -> None:
    """Recompute every agent touched in the just-committed transaction, once."""
    dirty = _dirty_set()
    ids = set(dirty)
    dirty.clear()
    for agent in Agent.objects.filter(id__in=ids):
        try:
            refresh_agent_waiting(agent)
        except Exception:  # noqa: BLE001
            # The badge refresh must never break the request that triggered it.
            logger.exception("push: refresh failed for agent=%s", agent.slug)


def mark_dirty(agent_id: int) -> None:
    """Note that an agent's waiting set may have changed.

    Registers the flush unconditionally. Redundant callbacks are free: the first
    one to run drains the set and does the work, and the rest find it empty and
    no-op — so a bulk sync of N rows is still ONE recompute per agent.

    Do NOT re-add a `if not _dirty_set()` guard around the registration. Django
    discards on_commit callbacks when a transaction rolls back, but this set is
    not transactional and keeps its entries — so the guard would see a non-empty
    set forever after the first rollback, never register again, and silently
    kill push process-wide until restart.
    """
    _dirty_set().add(agent_id)
    transaction.on_commit(_flush)


# --- A blocked agent asking a question ---------------------------------------
#
# Deliberately not routed through the waiting-task snapshot above. An agent going from
# "working" to "waiting on a human" is a discrete edge, observed once, and the notification can carry the
# actual question rather than a tally. It is also not a task ask and must not
# become one — a task's `approve` can dispatch a Turn, whereas answering a
# dialog is a KEYSTROKE into a live session. A Waiting-on-you card whose
# buttons enqueue a turn would be wrong in a way
# that runs code.
#
# Why it matters at all: rendering the menu perfectly still requires somebody to
# open the app. An agent can sit blocked for an hour with nobody
# looking, and no amount of UI fixes that.

QUESTION_BODY_MAX = 140
#: What a sensitive conversation's question push says in place of the question.
SENSITIVE_QUESTION_BODY = "needs your answer"


def can_open(user, session) -> bool:
    """Whether `user` can open the chat a push would link them to.

    The session read rule itself (`canopy_sessions.access.can_read`). A push
    whose tap lands on "No Session matches the given query" is worse than no
    push — it says something needs you and then refuses to show you what.
    """
    from apps.canopy_sessions.access import can_read

    return can_read(user, session)


def _question_audience(session):
    """Who should be told this session is waiting, or None.

    First, for a child somebody wrote in after its parent closed it, whoever wrote
    (`canopy_sessions.reopened.writer`): on anybody's box, if they may write there still.
    Then, in order: whoever started the chat; the agent's owner; the human who PAIRED
    the runner — the person whose laptop the session is actually sitting on. A
    runner-discovered session has no creator and no agent,
    so without the last leg it would notify nobody.

    The first of those for whom the session is ON THEIR FEED — they can open it
    (`can_open`; a notification is a link, and one to a chat you cannot read is a
    dead end) and the feed rule does not hold it back (`canopy_sessions.feed`).
    So a session on a colleague's runner skips a workspace owner and reaches the
    colleague: you are alerted for what lands on your feed, and only that. How the
    session started (auto or manual) is not a hold — whose move it is decides that
    (`feed.attention`, read by the caller).

    Fails closed on None, the same way `runner.owner` gates tenancy: with
    nobody identifiable, we stay silent rather than broadcast a workspace.
    """
    from apps.canopy_sessions import feed, reopened

    writer = reopened.writer(session)
    if writer is not None and can_open(writer, session) and not feed.held(writer, session, drives=True):
        return writer
    agent = getattr(session, "agent", None)
    binding = getattr(session, "runner_binding", None)
    runner = getattr(binding, "runner", None) if binding is not None else None
    candidates = (
        getattr(session, "created_by", None),
        *(agent_audience(agent) if agent is not None else ()),
        getattr(runner, "owner", None) if runner is not None else None,
    )
    for user in candidates:
        if (
            user is not None
            and can_open(user, session)
            and not feed.held(user, session)
        ):
            return user
    return None


def session_label(session, default: str = "An agent") -> str:
    """"<agent or project> · <session>", so a lock screen says WHICH one.

    A session's title alone is usually its emdash task name (`mcp`), which
    names nothing on a phone that is not looking at emdash — it would read "mcp is
    asking" about an ace-web deploy. The agent, or for an agentless
    runner session the repo it runs in, is what tells you where to go.
    """
    agent = getattr(session, "agent", None)
    owner = (getattr(agent, "name", "") or "").strip() if agent is not None else ""
    if not owner:
        owner = (getattr(session, "project", "") or "").strip()
    if not owner:
        binding = getattr(session, "runner_binding", None)
        owner = (getattr(binding, "emdash_project", "") or "").strip() if binding else ""
    title = (session.title or "").strip()
    if owner and title and title.lower() != owner.lower():
        return f"{owner} · {title}"
    return owner or title or default


def notify_session_question(session, menu: dict) -> int:
    """Push "this agent is asking you something", deep-linked to the answer.

    The URL is the CHAT, not `/supervisor`: the whole point is that the tap
    lands on the buttons. Sending someone to a dashboard to hunt for which
    session it was is the same delay this exists to remove, just shorter.

    Best-effort — a push must never cost the session report that triggered it.
    """
    if not menu:
        return 0
    user = _question_audience(session)
    if user is None:
        return 0
    question = str(menu.get("question") or "").strip() or "a question"
    # A sensitive conversation's question never leaves canopy in a push: a lock
    # screen is not its chat surface (`harness.sensitivity`).
    if sensitivity.is_sensitive(session):
        question = SENSITIVE_QUESTION_BODY
    if len(question) > QUESTION_BODY_MAX:
        question = question[: QUESTION_BODY_MAX - 1].rstrip() + "…"
    try:
        return send_to_user(
            user,
            title=f"{session_label(session)} is asking",
            body=question,
            url=f"/w/{session.workspace_id}/sessions/{session.id}",
            urgency="high",
        )
    except Exception:  # noqa: BLE001 — never let a notification break the report
        logger.exception("push: session-question notify failed for %s", session.pk)
        return 0


# ---- "your chat is done" ---------------------------------------------------
#
# A session never "ends" — an agent answers, goes quiet, and may pick up again
# a minute later. So the default is NOT a push per finished turn (an agent's
# back-to-back turns would buzz once each) but one push once the session has
# stayed quiet for the recipient's `session_idle_minutes` (default 5). A turn
# ending stamps `Session.finish_push_due_at`; the next turn clears it; the
# off-request clock (apps/common/ticks.py) drains whatever falls due. A session flagged
# `notify_every_completion` skips the wait and pushes on every finished turn.
#
# CANCELLED and MISSED never push: a cancel is the human saying stop, and they
# already know.

FINISH_BODY_MAX = 140
# How many due pushes one tick may send. Deliberately small: the drain runs on the
# off-request clock beside every other periodic job, and every send is a network
# call with a 10s timeout (`_send_one`), so this number times that timeout is how
# long a sick push service can hold up the tick. Draining a backlog over several
# ticks costs seconds on a notification that already waited minutes.
FINISH_PUSH_BATCH = 5
_PUSHABLE = (Turn.DONE, Turn.FAILED)
_OPEN = (Turn.QUEUED, Turn.CLAIMED, Turn.RUNNING, Turn.NEEDS_HUMAN)


def _finish_audience(turn: Turn):
    """Who asked for this turn; else whoever a question on this session would go to.

    Only someone the finished session is on the feed for — the same test as
    `_question_audience`.
    """
    from apps.canopy_sessions import feed

    session = turn.chat_session
    for user in (turn.initiator_user, turn.enqueued_by):
        if (
            user is not None
            and can_open(user, session)
            and not feed.held(user, session)
        ):
            return user
    return _question_audience(session)


def _worth_a_push(session, user) -> bool:
    """A finished turn pushes only when it left the session the person's move: `yours`
    (not `finished`, unless the session asked for every completion) — the verdict the
    feed shows (`feed.attention`). So a run nobody attended that finished on its own
    (`done`), one housekeeping settled before this fires, or a fault the fleet owns
    (`working`, `delayed`) never buzzes a phone. Nor does work that stopped partway: its
    person is told that once, by the `stuck_message` alert or its investigation's.
    The quiet-timer is what orders this after `housekeeping.settle_after_turn`: the settle
    runs on the turn's own commit, this minutes later."""
    from apps.canopy_sessions import feed

    verdict = feed.move_of(feed.facts_for(session, user))
    if verdict["move"] != feed.YOURS or verdict["why"] == feed.STOPPED_PARTWAY:
        return False
    return verdict["qualifier"] != feed.FINISHED or session.notify_every_completion


def _finish_body(session: Session, turn: Turn) -> str:
    if sensitivity.is_sensitive(session) or sensitivity.is_sensitive(turn):
        # Its words are its people's, read in canopy; a lock screen gets only that
        # there is something to read (never the withheld note's own wording).
        return "Reply ready" if turn.status == Turn.DONE else "The turn failed"
    reply = (
        Message.objects.filter(session=session, role=Message.ASSISTANT)
        .exclude(plaintext="")
        .order_by("-turn_index")
        .values_list("plaintext", flat=True)
        .first()
    )
    text = " ".join((reply or turn.result_note or "").split())
    if not text:
        return "Reply ready" if turn.status == Turn.DONE else "The turn failed"
    if len(text) > FINISH_BODY_MAX:
        text = text[: FINISH_BODY_MAX - 1].rstrip() + "…"
    return text


def _send_finish(session: Session, turn: Turn, user) -> int:
    """Deep-linked to the chat itself — the tap lands on the reply."""
    name = session_label(session, default="Your chat")
    title = f"{name} failed" if turn.status == Turn.FAILED else f"{name} is done"
    try:
        return send_to_user(
            user, title=title, body=_finish_body(session, turn),
            url=f"/w/{session.workspace_id}/sessions/{session.id}",
        )
    except Exception:  # noqa: BLE001 — a notification must never break its caller
        logger.exception("push: session-finish notify failed for %s", session.pk)
        return 0


def on_session_turn_finished(turn: Turn) -> None:
    """Called by `finish_turn` for a session turn that just reached a terminal state."""
    if not turn.chat_session_id or turn.status not in _PUSHABLE:
        return
    session = turn.chat_session
    user = _finish_audience(turn)
    if user is None:
        return
    if session.notify_every_completion:
        Session.objects.filter(pk=session.pk).update(finish_push_due_at=None)
        transaction.on_commit(lambda: _send_finish(session, turn, user))
        return
    minutes = session_idle_minutes_for(user)
    due = timezone.now() + dt.timedelta(minutes=minutes) if minutes > 0 else None
    Session.objects.filter(pk=session.pk).update(finish_push_due_at=due)


def cancel_session_finish_push(session_id) -> None:
    """A new turn: the session was not done after all."""
    Session.objects.filter(pk=session_id, finish_push_due_at__isnull=False).update(
        finish_push_due_at=None
    )


def send_due_session_pushes(now=None) -> int:
    """Send every "gone quiet" push that has fallen due. Returns pushes sent.

    Several web processes can drain at once: each row is claimed by a conditional
    UPDATE on the exact due time it was read with, and only the one whose update
    lands sends.
    """
    now = now or timezone.now()
    due = list(
        Session.objects.filter(finish_push_due_at__lte=now)
        .order_by("finish_push_due_at")
        .values_list("pk", "finish_push_due_at")[:FINISH_PUSH_BATCH]
    )
    sent = 0
    for pk, due_at in due:
        if not Session.objects.filter(pk=pk, finish_push_due_at=due_at).update(finish_push_due_at=None):
            continue  # another runner took it, or a new turn cleared it
        session = (
            Session.objects.select_related("runner_binding").filter(pk=pk).first()
        )
        if session is None or session.status != Session.ACTIVE:
            continue
        if Turn.objects.filter(chat_session=session, status__in=_OPEN).exists():
            continue  # busy again — its own finish will re-arm this
        binding = getattr(session, "runner_binding", None)
        if binding is not None and binding.pending_question:
            continue  # waiting on a human: the question push already said so
        turn = (
            Turn.objects.filter(chat_session=session, finished_at__isnull=False)
            .order_by("-finished_at")
            .first()
        )
        if turn is None or turn.status not in _PUSHABLE:
            continue
        user = _finish_audience(turn)
        if user is not None and _worth_a_push(session, user):
            sent += _send_finish(session, turn, user)
    return sent
