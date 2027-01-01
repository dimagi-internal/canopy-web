"""The unified alert core: the types sources speak, the source registry, and the
framework's half of an alert's lifecycle (raise / reconcile / dismiss / act).

A SOURCE is a module in the app that owns the subject (`apps/<app>/alerts.py`),
registered in `SOURCES` by dotted path (a product app adds its own with `register`) — like `sources.REGISTRY` — so this
framework app never imports a product app. A source module exposes:

- `KIND: str` — the `Alert.kind` it owns.
- `SEVERITY: str` — one of `Alert.BLOCKING | ACTION | SETUP`.
- `CONFIRM_WITHIN: timedelta | None` — how long an open alert may go
  unconfirmed before the framework resolves it as stale (Task 3's tick).
- `CLOSING_ACTION_IDS: tuple[str, ...]` — non-empty: every kind offers someone
  a way to close it (a registry test holds this).
- `reconcile(now) -> list[Raise]` — the complete set of currently-true conditions.
- `actions(alert, user) -> list[Action]` — what THIS viewer may do. A viewer
  with no actions does not see the alert. A source opts into the shared dismiss
  by including `DISMISS`.
- `perform(alert, user, action_id) -> None` — runs a handler action.
- `HANDLER: str` — who has an alert of this kind when it is raised, one of `HANDLERS`:
  `agent` (the workspace's steward agent, `steward`: something an agent can fix or find the
  right person for), `people` (only a person can: a passkey, a login, a yes), or `source`
  (its raises name the agent or person themselves). A registry test holds that every kind
  says so, and that a `blocking` kind is never left to an agent alone.
- `default_person(alert)` — optional, `agent` kinds: the person it is most likely for.
- `PERSON_WITHOUT_STEWARD: bool` — optional, `agent` kinds: in a workspace with no steward, a new alert is handed to
  `default_person` (told once), not left with nobody told. For what keeps failing until somebody acts.
- `asks(alert) -> bool` — optional; True for an alert that is a question answered on its own
  page (`page_path`), so its messages open that page and not `Alert.url`.
- `DECISION: bool` — optional; True when the alert asks the viewer for their own yes or no
  (`needs_you`).

The framework owns the rest: the row's status, the `AlertEvent` audit trail
(one row per change, written in the same transaction as the change, and
mirrored into `apps/events` as a coalescing `source="alert"` row), dismiss,
notification fan-out, and checking that an action is still offered before it
runs.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
from dataclasses import dataclass, replace
from importlib import import_module

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.html import escape
from django.utils.module_loading import import_string

from apps.events import services as events
from apps.events.models import Event
from apps.push.services import send_to_user
from apps.workspaces import services as wsvc
from apps.workspaces.links import base_url
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.notifications import _button, _send, _who

from .models import Alert, AlertEvent, AlertQuestion

logger = logging.getLogger(__name__)

#: Dotted paths of source modules.
SOURCES: list[str] = [
    "apps.harness.alerts.runner_credential",
    "apps.harness.alerts.turn_failure",
    "apps.harness.alerts.left_over",
    "apps.harness.alerts.stuck_message",
    "apps.harness.alerts.stalled_turn",
    "apps.harness.alerts.team_turn",
    "apps.harness.alerts.unclaimable",
    "apps.harness.alerts.device_key",
    "apps.harness.alerts.runner_code",
    "apps.harness.alerts.runner_refresh",
    "apps.harness.alerts.runner_behind",
    "apps.harness.alerts.runner_check",
    "apps.harness.alerts.runner_fleet",
    "apps.harness.alerts.agent_routing",
    "apps.harness.alerts.out_of_usage",
    "apps.harness.alerts.project_opt_in",
    "apps.harness.alerts.trigger",
    "apps.harness.alerts.mailbox_waiting",
    "apps.harness.alerts.nightly_red",
    "apps.harness.alerts.runner_release",
    "apps.harness.alerts.reply_latency",
    "apps.canopy_sessions.alerts_handoff",
    "apps.agents.alerts_agent_token",
    "apps.agents.alerts_google_sign_in",
    "apps.agents.alerts_vault_key",
    "apps.agents.alerts_vault_read",
    "apps.agents.alerts_vault_grant",
    "apps.agents.alerts_vault_rotation",
    "apps.agents.alerts_skill_catalog",
    "apps.brain.alerts_removal",
    "apps.brain.alerts_run_health",
    "apps.approvals.alerts_approval",
]


def register(path: str) -> None:
    """A product app's own source, added from its `AppConfig.ready`: this module may not name a product app."""
    if path not in SOURCES:
        SOURCES.append(path)


#: `HANDLER`'s values.
AGENT, PEOPLE, SOURCE = "agent", "people", "source"
HANDLERS = (AGENT, PEOPLE, SOURCE)
#: Dotted paths into the app that runs agents (this framework imports no product app):
#: the agent that takes a workspace's `agent` alerts, and what starts an agent's turn on them.
STEWARD = "apps.harness.alert_work.steward_for"
WORKER = "apps.harness.alert_work.start_waiting"
#: An agent that has not started on an alert in this long, or has not closed it or handed it
#: on this long after starting, no longer keeps it to itself (`overdue`).
START_WITHIN = dt.timedelta(hours=24)
FINISH_WITHIN = dt.timedelta(days=3)
#: `Raise.work`: what the source knows of its handler's work, where it starts that itself.
TO_START, STARTED, NOTHING_OWED = "to_start", "started", "nothing_owed"

FINGERPRINT_MAX = Alert._meta.get_field("fingerprint").max_length
TITLE_MAX = Alert._meta.get_field("title").max_length


@dataclass(frozen=True)
class Inform:
    """One person to TELL about an alert they do not handle: someone the condition
    affects (the sender of a message a failure investigation holds) while an agent, or
    nobody, has it. Told once per `key` per alert (a `notified` event records it, under the
    alert's row lock, before the send), in their own words: `title`, `body` and `url` are
    written for them, not for whoever handles it. `push` is the lock-screen line ("" →
    the title)."""

    user: int
    key: str
    title: str
    body: str
    url: str
    push: str = ""
    #: Email only: something to know, with nothing to do, never lights up a phone.
    quiet: bool = False


@dataclass(frozen=True)
class Raise:
    """One currently-true condition, as a source reports it.

    `workspace` is the subject's workspace slug (`Workspace`'s primary key).
    An empty `fingerprint` means "a digest of title + body": a change in what
    the alert says is a change in the facts.

    `handler_agent` / `handler_user` (pks; at most one) say who has it — see
    `Alert.handler_agent`. Neither is the old "a person must look" alert. A
    change of handler is an `assigned` event, and a change TO a person notifies
    that person once, with `ask` as the first line of what they are sent.

    `work` is for a source that starts its handler's work itself: `TO_START`, `STARTED`, or
    `NOTHING_OWED` (its handler is only waiting, for a deploy say). "" leaves it to `WORKER`.

    `title`, `body` and `ask` are read by a person who does not know how canopy works: what
    happened, and what to do. What only a mechanic needs (versions, ids, error text, commands)
    goes in `details`: folded on screen, never mailed, and what an agent works from.
    `plain.py` has the words, and a test holds every source to them.

    `inform` names people who are told but do not handle it (`Inform`): the
    framework's one notification path, for someone the condition affects.
    """

    subject_key: str
    workspace: str
    title: str
    url: str
    scopes: tuple[str, ...]
    body: str = ""
    details: str = ""
    fingerprint: str = ""
    handler_agent: int | None = None
    handler_user: int | None = None
    ask: str = ""
    work: str = ""
    inform: tuple[Inform, ...] = ()

    def __post_init__(self):
        if self.handler_agent is not None and self.handler_user is not None:
            raise ValueError(f"alert {self.subject_key!r}: an agent OR a person has it, not both")

    def digest(self) -> str:
        """What `Alert.fingerprint` holds. A source's own fingerprint is kept readable while
        it fits the column; one that does not (it names a branch, an error's text) is hashed,
        because a value too long for the column fails the whole of that source's tick."""
        if self.fingerprint and len(self.fingerprint) <= FINGERPRINT_MAX:
            return self.fingerprint
        return hashlib.sha256((self.fingerprint or f"{self.title}\n{self.body}").encode()).hexdigest()


@dataclass(frozen=True)
class Action:
    """One thing a viewer may do about an alert.

    Exactly one shape: `href` set → a link (the fix is done on that page; never
    acted on here); `notify` set → email + push those user ids, alert stays
    open; neither → a server handler, the source's `perform`.
    """

    id: str
    label: str
    closes: bool
    href: str = ""
    notify: tuple[int, ...] = ()
    #: Only the person at a browser may run it, confirming with their passkey: an answer that
    #: must not come from whoever holds their login, or from an agent (`alerts_api` asks).
    passkey: bool = False

    def __post_init__(self):
        # A notify never closes (the alert stays open and shows who asked whom),
        # and an action is one shape: a link is not also a notify.
        if self.notify and self.closes:
            raise ValueError(f"action {self.id!r}: a notify action cannot close the alert")
        if self.notify and self.href:
            raise ValueError(f"action {self.id!r}: an action is a link or a notify, not both")


#: The shared dismiss. A source offers it by including it in `actions()`; the
#: framework handles it (it is never passed to `source.perform`).
DISMISS = Action("dismiss", "Dismiss", closes=True)


@dataclass(frozen=True)
class Question:
    """The question about an alert that a person has now (`open_question`). `words` may be "" (a sensitive
    conversation's are not kept). `live`: it refuses a second one (the conversation that asked is still open, and asked
    within `BLOCKS_FOR`)."""

    asked_at: dt.datetime
    agent: str
    agent_workspace: str
    words: str
    session: object | None
    handed: bool
    live: bool
    pk: int


class AlreadyAsked(Exception):  # noqa: N818 — a state the caller reports, like `ActionNotOffered`
    """Another open conversation has a question about this alert with a person."""

    def __init__(self, question: Question):
        super().__init__("a person has already been asked about this alert")
        self.question = question


class ActionNotOffered(Exception):  # noqa: N818 — the name the alert API and sources share
    """The action is not (or no longer) offered to this user on this alert, or
    it is a link action, which is followed in the browser, not run here."""


def source_for(kind: str):
    """The registered source module whose `KIND` is `kind`."""
    for path in SOURCES:
        try:
            mod = import_module(path)
        except ImportError:  # one unimportable source must not hide the others
            logger.exception("alert source %s cannot be imported", path)
            continue
        if mod.KIND == kind:
            return mod
    raise LookupError(f"no alert source registered for kind {kind!r}")


# --- the audit trail --------------------------------------------------------


def _log(alert: Alert, kind: str, *, at=None, actor=None, action_id: str = "", payload: dict | None = None):
    """Write one `AlertEvent` and its `apps/events` mirror. Callers hold the
    transaction that also carries the change being logged."""
    AlertEvent.objects.create(alert=alert, at=at or timezone.now(), kind=kind, actor=actor,
                              action_id=action_id, payload=payload or {})
    events.record([{
        "source": "alert",
        "key": f"{alert.pk}",
        "kind": f"alert.{kind}",
        "summary": alert.title,
        "level": Event.WARN if alert.severity == Alert.BLOCKING else Event.INFO,
    }], workspace=alert.workspace)


def _locked(alert: Alert) -> Alert:
    """Re-read `alert` under a row lock (inside the caller's transaction)."""
    return Alert.objects.select_for_update().get(pk=alert.pk)


def _sync(target: Alert, source: Alert) -> None:
    """Copy `source`'s fields onto the caller's instance, so it sees the change."""
    for f in Alert._meta.concrete_fields:
        setattr(target, f.attname, getattr(source, f.attname))


# --- reconcile --------------------------------------------------------------


def apply_reconcile(kind: str, raises: list[Raise], now) -> None:
    """Make the open alerts of `kind` match `raises`, the source's complete set.

    Per raise: new → `raised`; open with a changed fingerprint → updated +
    `changed`; dismissed with a changed fingerprint → `reopened` (and eligible
    to notify again); resolved → `reopened` (the condition came back);
    unchanged → `last_seen_at` only, no event. Then every open OR dismissed
    alert of `kind` the set no longer names resolves (`reason=source`): the
    condition cleared, so a later recurrence — even with the same fingerprint —
    reopens it (resolved → reopened) instead of staying hidden. A dismissed
    alert whose condition is still true stays dismissed.

    `now` is when the source computed its snapshot. A snapshot older than a
    person's close (`closed_at >= now`) never reopens that alert, and one older
    than a newer confirmation (`last_seen_at >= now`) never resolves it — so a
    slow tick cannot undo an action taken while it ran.
    """
    severity = source_for(kind).SEVERITY
    seen: set[str] = set()
    for r in raises:
        seen.add(r.subject_key)
        _upsert(kind, severity, r, now)
    missing = (Alert.objects.filter(kind=kind, status__in=[Alert.OPEN, Alert.DISMISSED], last_seen_at__lt=now)
               .exclude(subject_key__in=seen).values_list("pk", flat=True))
    for pk in list(missing):
        _resolve_missing(pk, now)


def _resolve_missing(pk: int, now) -> None:
    """Resolve one alert its source no longer reports — re-checked under the row
    lock, since it may have been dismissed, resolved or re-confirmed since the
    query that found it."""
    with transaction.atomic():
        row = Alert.objects.select_for_update().filter(pk=pk).first()
        if row and row.status in (Alert.OPEN, Alert.DISMISSED) and row.last_seen_at < now:
            resolve(row, reason=Alert.REASON_SOURCE)


def _find_locked(kind: str, subject_key: str) -> Alert | None:
    return Alert.objects.select_for_update().filter(kind=kind, subject_key=subject_key).first()


def raise_now(kind: str, r: Raise, now=None) -> Alert | None:
    """Raise (or update) ONE alert this moment, instead of waiting for the tick.

    For a source whose condition starts at a known event — a turn that just
    failed — and whose next step depends on the alert existing (the debug turn
    it starts names it). The tick's `reconcile` reports the same raise, so the
    two agree and the next tick is a no-op. Returns the row."""
    now = now or timezone.now()
    _upsert(kind, source_for(kind).SEVERITY, r, now)
    return Alert.objects.filter(kind=kind, subject_key=r.subject_key).first()


def _assign(alert: Alert, r: Raise, at, *, created: bool) -> None:
    """Move the alert to `r`'s handler, if it changed: an `assigned` event, and —
    only when the new handler is a PERSON — one notification to them, after the
    transaction commits (mail is slow and must not hold the row lock; a rollback
    must not have told anyone). An agent taking it tells no one."""
    agent_id, user_id = r.handler_agent, r.handler_user
    if not created and (alert.handler_agent_id, alert.handler_user_id) == (agent_id, user_id):
        return
    alert.handler_agent_id, alert.handler_user_id = agent_id, user_id
    alert.handler_since = at if (agent_id or user_id) else None
    alert.work_started_at = None
    alert.save(update_fields=["handler_agent", "handler_user", "handler_since", "work_started_at"])
    if agent_id is None and user_id is None:
        if not created:
            _log(alert, AlertEvent.ASSIGNED, at=at, payload={"agent": None, "user": None, "ask": ""})
        return
    slug = alert.handler_agent.slug if agent_id and alert.handler_agent else None
    _log(alert, AlertEvent.ASSIGNED, at=at, payload={"agent": slug, "user": user_id, "ask": r.ask})
    if user_id is not None:
        pk = alert.pk
        transaction.on_commit(lambda: _notify_handler(pk, user_id, r.ask))


def _with_handler(source, r: Raise, alert: Alert, *, fresh: bool) -> Raise:
    """`r` with whoever has an `agent` kind's alert: the steward when it is new or came back,
    and after that whoever it is with now, so a tick never takes it back from the person the
    agent handed it to. No steward for the workspace leaves it to the people who can close it, or puts
    it to the one it is most likely for (`PERSON_WITHOUT_STEWARD`)."""
    if getattr(source, "HANDLER", PEOPLE) != AGENT or r.handler_agent is not None or r.handler_user is not None:
        return r
    kept = alert.handler_agent_id or _still_here(alert)
    if kept and not fresh:
        return replace(r, handler_agent=alert.handler_agent_id, handler_user=alert.handler_user_id)
    steward = import_string(STEWARD)(r.workspace)
    if steward is not None:
        return replace(r, handler_agent=steward.pk)
    if getattr(source, "PERSON_WITHOUT_STEWARD", False):
        person = source.default_person(alert)
        if person is not None and _may_close(alert, person):
            return replace(r, handler_user=person.pk)
    return r


def _still_here(alert: Alert) -> bool:
    """Can the person it was handed to still act in its workspace? One who left has nothing."""
    person = alert.handler_user if alert.handler_user_id else None
    return person is not None and person.is_active and wsvc.member_role(person, alert.workspace_id) is not None


def _note_work(alert: Alert, work: str, at, *, changed: bool) -> None:
    """Keep `handler_since` / `work_started_at` true to what the source says (`Raise.work`)."""
    since, started = alert.handler_since, alert.work_started_at
    if since is None and (alert.handler_agent_id or alert.handler_user_id):
        since = at  # had it before these were kept
    if work == NOTHING_OWED or (work == STARTED and started is None):
        started = at
    elif work == TO_START and changed:
        started = None
    if (since, started) != (alert.handler_since, alert.work_started_at):
        alert.handler_since, alert.work_started_at = since, started
        alert.save(update_fields=["handler_since", "work_started_at"])


def _notify_handler(alert_pk: int, user_id: int, ask: str) -> None:
    alert = Alert.objects.filter(pk=alert_pk, status=Alert.OPEN, handler_user_id=user_id).first()
    user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if alert is None or user is None:
        return  # closed or handed on again before the commit: nothing to tell
    try:
        notify_users(alert, [user], ask=ask)
    except Exception:  # noqa: BLE001 — the hand-off itself is recorded; a send must not undo it
        logger.exception("alerts: could not notify the person alert %s was handed to", alert_pk)


def _upsert(kind: str, severity: str, r: Raise, now) -> None:
    fingerprint = r.digest()
    source = source_for(kind)
    fields = dict(workspace_id=r.workspace, scopes=list(r.scopes), severity=severity, title=r.title[:TITLE_MAX],
                  body=r.body, details=r.details, url=r.url, fingerprint=fingerprint)
    with transaction.atomic():
        alert = _find_locked(kind, r.subject_key)
        if alert is None:
            try:
                # A savepoint: a concurrent reconcile may create the same
                # subject first, and its unique-constraint error must not abort
                # the rest of this reconcile.
                with transaction.atomic():
                    alert = Alert.objects.create(kind=kind, subject_key=r.subject_key, first_seen_at=now,
                                                 last_seen_at=now, **fields)
                    _log(alert, AlertEvent.RAISED, at=now)
                    r = _with_handler(source, r, alert, fresh=True)
                    _assign(alert, r, now, created=True)
                    _note_work(alert, r.work, now, changed=True)
                    _inform(alert, r.inform, now)
                return
            except IntegrityError:
                alert = Alert.objects.select_for_update().get(kind=kind, subject_key=r.subject_key)

        if alert.status != Alert.OPEN and alert.closed_at is not None and alert.closed_at >= now:
            return  # closed after this snapshot was taken: the snapshot is stale

        changed = alert.fingerprint != fingerprint
        event = None
        if alert.status == Alert.RESOLVED or (alert.status == Alert.DISMISSED and changed):
            event = AlertEvent.REOPENED
            alert.status = Alert.OPEN
            alert.resolved_reason = ""
            alert.closed_by = None
            alert.closed_at = None
            alert.notified_at = None
        elif alert.status == Alert.OPEN and changed:
            event = AlertEvent.CHANGED

        for name, value in fields.items():
            setattr(alert, name, value)
        alert.last_seen_at = now
        if event:
            alert.occurrences += 1
        alert.save()
        if event:
            _log(alert, event, at=now, payload={"fingerprint": fingerprint})
        if alert.status == Alert.OPEN:
            # A dismissed alert keeps whoever had it; it is re-handed when it reopens.
            r = _with_handler(source, r, alert, fresh=event == AlertEvent.REOPENED)
            _assign(alert, r, now, created=event == AlertEvent.REOPENED)
            _note_work(alert, r.work, now, changed=event is not None)
            _inform(alert, r.inform, now)


def inform(alert: Alert, informs: tuple[Inform, ...]) -> None:
    """Tell people about `alert` from inside a source's `perform`, which holds its row lock."""
    _inform(alert, informs, timezone.now())


def _informed_key(inform: Inform) -> str:
    return f"{inform.key}:{inform.user}"


def _inform(alert: Alert, informs: tuple[Inform, ...], at) -> None:
    """Tell each of `informs` not yet told on this alert, after the commit. The `notified`
    event is written first, under the row lock the caller holds, so two ticks cannot both
    send; a send that then fails is logged and not retried (as for any notification)."""
    if not informs:
        return
    told = set(AlertEvent.objects.filter(alert=alert, kind=AlertEvent.NOTIFIED, payload__has_key="informed")
               .values_list("payload__informed", flat=True))
    for inform in informs:
        key = _informed_key(inform)
        if key in told:
            continue
        told.add(key)
        _log(alert, AlertEvent.NOTIFIED, at=at, payload={"to": [inform.user], "by": None, "informed": key})
        transaction.on_commit(lambda i=inform: _send_inform(i))


def _send_inform(inform: Inform) -> None:
    user = get_user_model().objects.filter(pk=inform.user, is_active=True).first()
    if user is None:
        return
    link = _absolute(inform.url) if inform.url else base_url()
    try:
        if user.email:
            html = (f"<p><strong>{escape(inform.title)}</strong></p>"
                    f"<p>{escape(inform.body).replace(chr(10), '<br>')}</p>" + _button(link, "Open in Canopy")
                    + "<p>Canopy sent this automatically; no agent wrote it.</p>")
            opens = "" if link in inform.body else f"Open it: {link}\n\n"
            _send(f"Canopy: {inform.title}", f"{inform.title}\n\n{inform.body}\n\n{opens}"
                  "Canopy sent this automatically; no agent wrote it.\n", html, user.email)
        if not inform.quiet:
            send_to_user(user, inform.title, inform.push or inform.title, inform.url or "/")
    except Exception:  # noqa: BLE001 — the alert stands; a send must not undo it
        logger.exception("alerts: could not inform user %s (%s)", inform.user, inform.key)


# --- state changes ----------------------------------------------------------


def resolve(alert: Alert, *, reason: str, by=None, payload: dict | None = None) -> None:
    """Close `alert` as fixed. `reason`: `Alert.REASON_SOURCE | ACTION | STALE`.
    `payload` is added to the `resolved` event (a source's account of HOW it was
    fixed — e.g. a turn failure's cause, PR and deploy state). A no-op on an
    alert that is already resolved."""
    with transaction.atomic():
        row = _locked(alert)
        if row.status != Alert.RESOLVED:
            row.status = Alert.RESOLVED
            row.resolved_reason = reason
            row.closed_by = by
            row.closed_at = timezone.now()
            row.save(update_fields=["status", "resolved_reason", "closed_by", "closed_at"])
            row.questions.all().delete()
            _log(row, AlertEvent.RESOLVED, at=row.closed_at, actor=by,
                 payload={**(payload or {}), "reason": reason})
    _sync(alert, row)


def dismiss(alert: Alert, user) -> None:
    """The shared dismiss: off everyone's list until its fingerprint changes.
    A no-op on an alert that is not open."""
    with transaction.atomic():
        row = _locked(alert)
        if row.status == Alert.OPEN:
            row.status = Alert.DISMISSED
            row.closed_by = user
            row.closed_at = timezone.now()
            row.save(update_fields=["status", "closed_by", "closed_at"])
            row.questions.all().delete()
            _log(row, AlertEvent.DISMISSED, at=row.closed_at, actor=user)
    _sync(alert, row)


def undismiss(alert: Alert, user) -> None:
    """Put a dismissed alert back to open. A no-op on any other status. Who may
    do it is the caller's check (the API: anyone currently offered dismiss)."""
    with transaction.atomic():
        row = _locked(alert)
        if row.status == Alert.DISMISSED:
            row.status = Alert.OPEN
            row.closed_by = None
            row.closed_at = None
            row.save(update_fields=["status", "closed_by", "closed_at"])
            _log(row, AlertEvent.UNDISMISSED, actor=user)
    _sync(alert, row)


# --- the one question a person has about it ---------------------------------

#: Dotted paths: what became of a question asked in a conversation, and what of its words may be kept.
QUESTION_STATE = "apps.canopy_sessions.alert_questions.state"
STORABLE = "apps.canopy_sessions.alert_questions.storable"
#: How long one left unanswered refuses a second. After that it is still shown.
BLOCKS_FOR = dt.timedelta(days=3)


def open_questions(alert: Alert) -> list[Question]:
    """What waits on a person about `alert`, newest first. A question ends when the alert closes, when a person
    writes in the conversation that asked, and when that conversation is closed: unless it was asked by handing them
    the alert, which they still have then. Worked out on every read, so nothing has to remember to clear it."""
    if alert.status != Alert.OPEN:
        return []
    found = []
    for q in sorted(alert.questions.all(), key=lambda q: (q.at, q.pk), reverse=True):
        state = import_string(QUESTION_STATE)(q.session, q.at) if q.session_id else "closed"
        handed = q.to_id is not None and q.to_id == alert.handler_user_id
        if state == "open" or (state == "closed" and handed):
            live = state == "open" and timezone.now() - q.at <= BLOCKS_FOR
            found.append(Question(q.at, q.agent.slug if q.agent_id else "",
                                  q.agent.workspace_id if q.agent_id else "", q.words, q.session, handed, live, q.pk))
    return found


def open_question(alert: Alert) -> Question | None:
    """The newest of them, the one readers are told of."""
    return next(iter(open_questions(alert)), None)


def _asked_in(q: Question, session) -> bool:
    return session is not None and q.session is not None and q.session.pk == session.pk


def _refuse_second(row: Alert, session) -> None:
    """Under the row lock: `AlreadyAsked` when another conversation's question is `live`. A conversation may ask again
    itself. `session` None is one canopy does not know, so it is taken for another."""
    live = [q for q in open_questions(row) if q.live]
    if live and not any(_asked_in(q, session) for q in live):
        raise AlreadyAsked(live[0])


def _keep_question(row: Alert, *, words: str, agent, session, to=None) -> None:
    """Add it, in place of what it replaces: one the same conversation asked before it keeps the time of that, so that
    asking again does not start `BLOCKS_FOR` over. A hand-off's stays beside what a chat asks later (the person still has the
    alert when that chat is over), and so does another conversation's `live` one."""
    now = open_questions(row)
    beside = [q.pk for q in now if (to is None if q.handed else q.live and not _asked_in(q, session))]
    since = [q.asked_at for q in now if q.pk not in beside and _asked_in(q, session)]
    row.questions.exclude(pk__in=beside).delete()
    AlertQuestion.objects.create(alert=row, at=min(since, default=timezone.now()), agent=agent, session=session, to=to,
                                 words=import_string(STORABLE)(session, " ".join(words.split())[:300]))


def ask(alert: Alert, *, words: str, session) -> None:
    """`session`'s agent asks its person about `alert` there. Nobody is told: they are reading it. Raises
    `AlreadyAsked` when another conversation has a question open."""
    with transaction.atomic():
        row = _locked(alert)
        if row.status != Alert.OPEN:
            raise ActionNotOffered(f"alert {row.pk} is closed: there is nothing left to ask")
        _refuse_second(row, session)
        _keep_question(row, words=words, agent=session.agent, session=session)
        _log(row, AlertEvent.ASKED, payload={})
    _sync(alert, row)


def note_handed(alert: Alert, *, words: str, agent, session) -> None:
    """A hand-off made where the alert's own work is (an investigation's) asked its person `words`. Never refused:
    the turn that makes it is the only one on it, so it would end with nobody having the alert."""
    with transaction.atomic():
        row = _locked(alert)
        if row.status == Alert.OPEN and row.handler_user_id is not None:
            _keep_question(row, words=words, agent=agent, session=session, to=row.handler_user)
    _sync(alert, row)


def withdraw_questions(session) -> None:
    """`session` needs nothing any more. What it asked by handing an alert over is still that person's."""
    AlertQuestion.objects.filter(session=session, to=None).delete()


def forget_question_words(session) -> None:
    """`session`'s words are being deleted."""
    AlertQuestion.objects.filter(session=session).update(words="")


# --- actions ----------------------------------------------------------------


def visible_actions(alert: Alert, user) -> list[Action]:
    """What `user` may do on `alert` — the source's per-viewer list. A closed
    (resolved or dismissed) alert offers nothing here; who may UNDISMISS a
    dismissed alert is asked separately, with `offers_dismiss`."""
    if alert.status != Alert.OPEN:
        return []
    return list(source_for(alert.kind).actions(alert, user))


#: `needs_you`'s answers.
NOW, LATER, NO = "now", "later", "no"


def overdue(alert: Alert, now=None) -> bool:
    """Has the agent that has it not started in `START_WITHIN`, or not closed it or handed it
    on in `FINISH_WITHIN`? Then it is no longer left to that agent alone (`needs_you`)."""
    if alert.status != Alert.OPEN or alert.handler_agent_id is None or alert.handler_since is None:
        return False
    now = now or timezone.now()
    if alert.work_started_at is None:
        return now - alert.handler_since > START_WITHIN
    return now - alert.work_started_at > FINISH_WITHIN


def held_by(alert: Alert, user) -> bool:
    """Is `user` the own login of the agent that has this alert?"""
    return alert.handler_agent_id is not None and alert.handler_agent.is_own_login(user)


def hand_off(alert: Alert, *, ask: str, to=None, by, session=None) -> Alert:
    """The agent that has an `agent` kind's alert gives it to a person, with the one thing
    they are asked to do. `to` defaults to the source's `default_person`, else the agent's
    owner. They must be able to close it. They are told once; ticks leave it with them. The ask is then the
    alert's open question; `AlreadyAsked` when a conversation other than `session` (the caller's, None: not known) has one."""
    ask = " ".join((ask or "").split())
    if not ask:
        raise ValueError("say what they are asked to do: ask must not be empty")
    source = source_for(alert.kind)
    if getattr(source, "HANDLER", PEOPLE) != AGENT:
        raise ValueError(f"a {alert.kind} alert is handed on where its own work is, not here")
    if to is None:
        likely = getattr(source, "default_person", lambda _alert: None)(alert)
        to = next((p for p in (likely, alert.handler_agent.owner) if p is not None and _may_close(alert, p)), None)
        if to is None:
            raise ValueError("nobody obvious can close this one: name the person in to_email")
    elif not _may_close(alert, to):
        raise ValueError(f"{to.email} cannot close this alert; hand it to someone who can")
    with transaction.atomic():
        row = _locked(alert)
        if row.status != Alert.OPEN or not held_by(row, by):
            raise ActionNotOffered(f"alert {row.pk} is not with you any more")
        _refuse_second(row, session)
        agent = row.handler_agent
        _assign(row, Raise(subject_key=row.subject_key, workspace=row.workspace_id, title=row.title, url=row.url,
                           scopes=tuple(row.scopes), handler_user=to.pk, ask=ask[:300]), timezone.now(),
                created=False)
        _keep_question(row, words=ask, agent=agent, session=session, to=to)
    _sync(alert, row)
    return alert


def _may_close(alert: Alert, user) -> bool:
    return (user.is_active and wsvc.member_role(user, alert.workspace_id) is not None
            and any(a.closes for a in visible_actions(alert, user)))


def needs_you(alert: Alert, user, actions: list[Action]) -> str:
    """Does this open alert need `user`? The one rule every screen reads, so a count can
    never say more than the notifications do: what someone else has is not yours.

    - `now`: it was handed to you; or nobody has it, you can close it, and it is blocking
      or asks for your decision (a source with `DECISION = True`).
    - `later`: nobody has it and you can close it, but nothing is stopped by it.
    - `no`: an agent or another person has it, or you cannot close it.

    An agent that is `overdue` on it no longer counts as having it, and its owner is asked now.
    """
    if alert.handler_user_id is not None:
        return NOW if alert.handler_user_id == user.pk else NO
    if held_by(alert, user):
        return NOW
    late = overdue(alert)
    if (alert.handler_agent_id is not None and not late) or not any(a.closes for a in actions):
        return NO
    if late and alert.handler_agent.owner_id == user.pk:
        return NOW
    if alert.severity == Alert.BLOCKING or getattr(source_for(alert.kind), "DECISION", False):
        return NOW
    return LATER


def offers_dismiss(alert: Alert, user) -> bool:
    """Does the source offer `user` the shared dismiss on `alert`, whatever the
    alert's status? The undismiss path authorizes with this, since
    `visible_actions` is empty for a dismissed alert."""
    return any(a.id == DISMISS.id for a in source_for(alert.kind).actions(alert, user))


def act(alert: Alert, user, action_id: str) -> Alert:
    """Run `action_id` for `user`, if it is still offered to them. Returns the
    alert as it now stands.

    Logs `acted`, then: `dismiss` → the shared dismiss; a notify action →
    email + push its people (the alert stays open); a handler → the source's
    `perform`, then, if the action closes, resolve (`reason=action`). A handler
    that raises leaves nothing behind — perform and its log share one
    transaction. A link action (`href`) is followed in the browser: here it is
    only logged (`acted`) — no perform, no resolve, whatever `closes` says.

    What is offered is asked BEFORE the row lock is taken — a source's
    `actions()` may be slow (`unclaimable_turns` diagnoses the fleet's queue) —
    and under the lock only the status is re-checked: an alert closed in
    between offers nothing. A handler's own safety checks run in `perform`.
    """
    offered = visible_actions(Alert.objects.get(pk=alert.pk), user)
    with transaction.atomic():
        row = _locked(alert)
        action = (next((a for a in offered if a.id == action_id), None)
                  if row.status == Alert.OPEN else None)
        if action is None:
            raise ActionNotOffered(f"{action_id!r} is not offered on alert {row.pk}")
        _log(row, AlertEvent.ACTED, actor=user, action_id=action_id)
        if action.href:
            pass  # the browser follows the link; the audit row is all that happens here
        elif action.id == DISMISS.id:
            dismiss(row, user)
        elif not action.notify:
            source_for(row.kind).perform(row, user, action_id)
            if action.closes:
                resolve(row, reason=Alert.REASON_ACTION, by=user)
    if action.notify and not action.href:
        # Outside the transaction: mail and push are slow and must not hold the
        # row lock. `notify_users` logs its own `notified` row.
        notify_users(row, list(get_user_model().objects.filter(pk__in=action.notify)), by=user)
    row.refresh_from_db()
    _sync(alert, row)
    return alert


# --- notification -----------------------------------------------------------


def _absolute(url: str) -> str:
    return url if url.startswith(("http://", "https://")) else f"{base_url()}{url}"


def page_path(alert: Alert) -> str:
    """The alert's own page: what it says, and its buttons."""
    return f"/alerts/{alert.pk}"


def page_url(alert: Alert) -> str:
    return _absolute(page_path(alert))


def opens(alert: Alert) -> str:
    """Where a message about `alert` takes the person: its own page when it is a question
    (the source's `asks`), else the screen where the fix is made."""
    try:
        asks = getattr(source_for(alert.kind), "asks", None)
    except LookupError:
        asks = None
    return page_path(alert) if asks is not None and asks(alert) else alert.url


def ai_line(alert: Alert) -> str:
    """What to paste to an AI assistant: most people ask theirs what an alert means. An agent
    reads the rest with `get_alert`."""
    return f"Help me with Canopy alert {alert.pk}: {page_url(alert)}"


def notify_users(alert: Alert, users, *, by=None, ask: str = "") -> int:
    """Email + Web Push `alert` to each of `users`; log ONE `notified` row naming
    the people it reached. Returns how many it reached (an email handed to the
    mail backend, or at least one push accepted). Never raises on a send.
    `ask` — the one line a hand-off says the person is needed for — leads, unless
    the body already opens with it (it is said once)."""
    if ask and alert.body.startswith(ask):
        ask = ""

    path = opens(alert)
    link = _absolute(path) if path else base_url()
    ai = ai_line(alert)
    subject = f"Canopy: {alert.title}"
    paras = [f"{_who(by)} asked you to look at this."] if by is not None else []
    paras += ([ask] if ask else []) + [alert.title] + ([alert.body] if alert.body else []) + [
        f"Open it: {link}", f"Prefer to ask your AI assistant? Send it this:\n{ai}"]
    text = "\n\n".join(paras) + "\n"
    html = ((f"<p>{escape(_who(by))} asked you to look at this.</p>" if by is not None else "")
            + (f"<p>{escape(ask)}</p>" if ask else "")
            + f"<p><strong>{escape(alert.title)}</strong></p>"
            # A body may be several lines (a list of sessions): keep its breaks.
            + (f"<p>{escape(alert.body).replace(chr(10), '<br>')}</p>" if alert.body else "")
            + _button(link, "Open in Canopy")
            + f"<p>Prefer to ask your AI assistant? Send it this:<br>{escape(ai)}</p>")

    reached: list[int] = []
    seen: set[int] = set()
    for user in users:
        if user.pk in seen:
            continue
        seen.add(user.pk)
        emailed = bool(user.email) and _send(subject, text, html, user.email) == "sent"
        pushed = send_to_user(user, alert.title, alert.body or "Needs you in Canopy", path or "/")
        if emailed or pushed:
            reached.append(user.pk)

    if reached:
        with transaction.atomic():
            _log(alert, AlertEvent.NOTIFIED, actor=by,
                 payload={"to": reached, "by": by.pk if by is not None else None})
    return len(reached)


# --- the tick ---------------------------------------------------------------


def tick(now=None) -> None:
    """One pass of the alert clock: reconcile every source, expire stale
    alerts, notify new blocking ones. Registered with `apps.common.ticks`.

    A source whose `reconcile` raises is skipped ENTIRELY — a source we could
    not read says nothing about whether its conditions still hold, so nothing
    it owns resolves as "gone". Staleness is separate: a source with
    `CONFIRM_WITHIN` that has not confirmed an open alert in that long loses it
    even while its reconcile is failing (an alert nobody can re-confirm must
    not stay on screen forever).
    """
    now = now or timezone.now()
    for path in list(SOURCES):
        try:
            mod = import_module(path)
            apply_reconcile(mod.KIND, mod.reconcile(now), now)
        except Exception:  # noqa: BLE001 — one broken source must not stop the others
            logger.exception("alerts tick: source %s failed; its alerts are left as they are", path)
    for path in list(SOURCES):
        try:
            _expire_stale(import_module(path), now)
        except Exception:  # noqa: BLE001 — expiry of one source must not stop notifications
            logger.exception("alerts tick: stale expiry for source %s failed", path)
    notify_new_blocking(now)
    try:
        import_string(WORKER)(now)
    except Exception:  # noqa: BLE001 — an agent's turn not starting shows as `overdue`; the clock goes on
        logger.exception("alerts tick: could not start agents on the alerts they have")


def _expire_stale(mod, now) -> None:
    within = getattr(mod, "CONFIRM_WITHIN", None)
    if within is None:
        return
    for alert in Alert.objects.filter(kind=mod.KIND, status=Alert.OPEN, last_seen_at__lt=now - within):
        try:
            resolve(alert, reason=Alert.REASON_STALE)
        except Exception:  # noqa: BLE001 — one alert must not block the rest
            logger.exception("alerts tick: could not expire stale alert %s", alert.pk)


def notify_new_blocking(now) -> None:
    """Email + push each open `blocking` alert not yet notified, to the people
    in its workspace's organisation tree who hold a CLOSING action on it (a
    raise or a reopen clears `notified_at`, so each gets one).

    Claim, then send: `notified_at` is stamped first with a conditional update
    (`... WHERE notified_at IS NULL`), and only the tick that stamped it sends —
    two overlapping ticks (two web processes, the cache lock down) cannot both
    mail. If closers exist but every delivery fails, or the fan-out raises, the
    stamp is cleared so the next tick retries. An alert with no eligible closer
    keeps its stamp, so it is not retried every minute (it is logged).

    Never an alert an agent has (`handler_agent`): that one is silent until it
    is handed to a person, and the hand-off tells that person (`_assign`). Nor
    one a person already has — they were told when it was handed to them.
    """
    pending = list(Alert.objects.filter(severity=Alert.BLOCKING, status=Alert.OPEN, notified_at__isnull=True,
                                        handler_agent__isnull=True, handler_user__isnull=True))
    if not pending:
        return
    roots = wsvc.tree_roots({a.workspace_id for a in pending})
    # Everyone holding a membership anywhere in a tree is a candidate (roles flow
    # DOWN, so an ancestor's owner has a row at the top of the tree): one query
    # for all the trees, not one per alert.
    tree_slugs: dict[str, set[str]] = {}
    for slug, root in roots.items():
        tree_slugs.setdefault(root, {root})
    below = wsvc.descendant_map(set(tree_slugs), teams=True)  # who is told is `visible_actions`, per person
    for root, slugs in tree_slugs.items():
        slugs |= below.get(root, set())
    members: dict[str, set[int]] = {root: set() for root in tree_slugs}
    owner_of = {slug: root for root, slugs in tree_slugs.items() for slug in slugs}
    for slug, uid in (WorkspaceMembership.objects.filter(workspace_id__in=list(owner_of))
                      .exclude(role=WorkspaceMembership.GUEST)  # a guest closes nothing of the tree's
                      .values_list("workspace_id", "user_id")):
        members[owner_of[slug]].add(uid)
    users = {u.pk: u for u in get_user_model().objects.filter(pk__in=set().union(*members.values()), is_active=True)}

    for alert in pending:
        if not Alert.objects.filter(pk=alert.pk, status=Alert.OPEN, notified_at__isnull=True) \
                .update(notified_at=now):
            continue  # another tick claimed it (or it closed) since `pending` was read
        try:
            candidates = [users[uid] for uid in sorted(members[roots[alert.workspace_id]]) if uid in users]
            closers = [u for u in candidates if any(a.closes for a in visible_actions(alert, u))]
            # Owners and admins, not the workspace's superusers (oversight, not
            # told) — never down to nobody.
            closers = wsvc.mail_recipients(closers, alert.workspace_id)
            if not closers:
                logger.warning("alerts tick: no one holds a closing action on blocking alert %s; not notifying",
                               alert.pk)
            elif notify_users(alert, closers) == 0:
                # Closers exist but every delivery failed (sends return, not raise).
                logger.warning("alerts tick: every delivery for blocking alert %s failed; will retry", alert.pk)
                _unclaim(alert, now)
        except Exception:  # noqa: BLE001 — unclaim: retried next tick
            logger.exception("alerts tick: notifying for alert %s failed", alert.pk)
            _unclaim(alert, now)


def _unclaim(alert: Alert, now) -> None:
    """Give back this tick's `notified_at` claim (only if it is still ours)."""
    Alert.objects.filter(pk=alert.pk, notified_at=now).update(notified_at=None)
