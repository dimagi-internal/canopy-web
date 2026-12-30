"""The purge: find content past its rule's `keep_days` and drop it.

`sweep(apply=False)` is a dry run that only counts. `sweep(apply=True)`
deletes. `maybe_sweep()` is the off-request clock's entry point, and does nothing unless
`CANOPY_RETENTION_ENFORCE` is on. What each kind drops, and what it keeps, is
the short version:

- a turn keeps its row and loses prompt, result note, report summary, ledger,
  raw transcript and its Slack status text;
- a chat loses a PREFIX of its messages (everything up to the newest expired
  one), its old drafts, attachments and page actions, and its session
  `retention_floor_index` rises so a runner re-ship cannot write them back.
  Once the whole session is idle past the cutoff it also loses its title and
  live-state caches and is archived;
- a shared transcript is deleted.

A SENSITIVE conversation (it requires sensitive-data runners — `apps.harness.sensitivity`)
is purged after `CANOPY_SENSITIVE_KEEP_DAYS` (30) whatever the rules and
`CANOPY_RETENTION_ENFORCE` say; a shorter rule still wins (`_sweep_sensitive`). A host
site's contacts' conversations are purged after the site's own `site.retention_days` the
same way (`_sweep_site_contacts`).
"""
from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Max, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import RetentionRule, RetentionSweep
from .policy import Policy, Subject, chat_principal, chat_source, turn_principal

logger = logging.getLogger(__name__)

#: Most work one run does, so one tick never carries a long purge. A
#: backlog drains over successive runs; `retention_sweep --apply --no-limit`
#: clears it in one go.
BATCH_LIMITS = {"turns": 5000, "chats": 100, "shared": 500}
#: How often the off-request clock may start a sweep.
SWEEP_INTERVAL = dt.timedelta(hours=1)
_LOCK_KEY = "retention:sweep"


class Tally:
    """Counts per rule. Keyed by rule id; `as_json` labels them for a person."""

    def __init__(self):
        self.by_rule: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self.rules: dict[int, RetentionRule] = {}

    def add(self, rule: RetentionRule, what: str, n: int = 1) -> None:
        if n:
            self.rules[rule.pk] = rule
            self.by_rule[rule.pk][what] += n

    def totals(self) -> dict[str, int]:
        out: dict[str, int] = defaultdict(int)
        for counts in self.by_rule.values():
            for what, n in counts.items():
                out[what] += n
        return dict(out)

    def as_json(self) -> dict:
        return {
            "totals": self.totals(),
            "by_rule": {_label(self.rules[pk]): dict(c) for pk, c in sorted(self.by_rule.items())},
        }


def _label(rule: RetentionRule) -> str:
    return f"#{rule.pk} {rule.scope_label()} {rule.filter_label()} keep {rule.keep_days}d"


def _cutoff(rule: RetentionRule | None, now: dt.datetime) -> dt.datetime | None:
    if rule is None or rule.keep_days is None:
        return None
    return now - dt.timedelta(days=rule.keep_days)


# ---------------------------------------------------------------- entry points

def sweep(*, apply: bool, now: dt.datetime | None = None, trigger: str = "command",
          limits: dict[str, int | None] | None = None,
          sensitive_only: bool = False) -> RetentionSweep:
    """One pass over every kind (or, `sensitive_only`, over sensitive conversations and
    host sites' own retention alone, which no workspace switch turns off). Returns the recorded `RetentionSweep`."""
    now = now or timezone.now()
    limits = {**BATCH_LIMITS, **(limits or {})}
    record = RetentionSweep.objects.create(applied=apply, trigger=trigger)
    tally = Tally()
    try:
        _sweep_sensitive(tally, apply=apply, now=now, limit=limits["chats"])
        _sweep_site_contacts(tally, apply=apply, now=now, limit=limits["chats"])
        if not sensitive_only:
            _run(tally, apply=apply, now=now, limits=limits)
    except Exception as exc:  # noqa: BLE001 - recorded, then re-raised
        record.error = f"{type(exc).__name__}: {exc}"[:2000]
        raise
    finally:
        record.counts = tally.as_json()
        record.finished_at = timezone.now()
        record.save(update_fields=["counts", "finished_at", "error"])
    return record


def preview(workspace: str, *, now: dt.datetime | None = None) -> Tally:
    """What the CURRENT rules would drop from this one workspace's own chats and
    turns, were they enforced now. Never writes, never recorded, never capped:
    it is the answer to "what will this rule do", which a capped count would
    misstate. Descendant workspaces are not included; their admins preview their
    own."""
    tally = Tally()
    _run(tally, apply=False, now=now or timezone.now(),
         limits={k: None for k in BATCH_LIMITS}, workspace=workspace)
    return tally


def _run(tally: Tally, *, apply: bool, now, limits, workspace: str | None = None) -> None:
    policy = Policy.load()
    shortest = policy.shortest_keep_days
    if shortest is None:
        return
    horizon = now - dt.timedelta(days=shortest)
    common = dict(now=now, horizon=horizon, apply=apply, workspace=workspace)
    _sweep_turns(policy, tally, limit=limits["turns"], **common)
    _sweep_chats(policy, tally, limit=limits["chats"], **common)
    if workspace is None:  # shared transcripts belong to no workspace
        _sweep_shared(policy, tally, limit=limits["shared"], now=now, horizon=horizon, apply=apply)


def maybe_sweep(now: dt.datetime | None = None) -> RetentionSweep | None:
    """The off-request clock's entry point. At most one run per `SWEEP_INTERVAL` across the
    fleet (the cache is Redis in labs). With `CANOPY_RETENTION_ENFORCE` off it
    still purges SENSITIVE conversations past `CANOPY_SENSITIVE_KEEP_DAYS` — that
    rule is not the workspace's to switch off. Never raises: a purge must not
    stop the other jobs."""
    enforce = bool(getattr(settings, "CANOPY_RETENTION_ENFORCE", False))
    if not cache.add(_LOCK_KEY, "1", timeout=int(SWEEP_INTERVAL.total_seconds())):
        return None
    try:
        record = sweep(apply=True, now=now, trigger="heartbeat", sensitive_only=not enforce)
        if not enforce and not (record.counts or {}).get("totals"):
            record.delete()  # nothing sensitive was due: not a sweep anyone ran
            return None
        return record
    except Exception:  # noqa: BLE001
        logger.exception("retention: sweep failed")
        return None


# ---------------------------------------------------------------------- turns

def _expired_turns(qs):
    from apps.harness.models import Turn

    return (
        qs.filter(status__in=Turn.TERMINAL, content_purged_at__isnull=True)
        .annotate(aged_at=Coalesce("finished_at", "created_at"))
    )


def _sweep_turns(policy, tally, *, now, horizon, apply, limit, workspace=None) -> None:
    """Agent and project turns. A turn on a chat is the chat's, see _sweep_chats."""
    from apps.harness.models import Turn

    qs = Turn.objects.filter(chat_session__isnull=True)
    if workspace is not None:
        qs = qs.filter(Q(agent__workspace_id=workspace) | Q(agent__isnull=True, workspace_id=workspace))
    rows = (
        _expired_turns(qs)
        .filter(aged_at__lt=horizon)
        .values_list("pk", "origin", "initiator_kind", "agent_id",
                     "agent__workspace_id", "workspace_id", "aged_at")
        .order_by("aged_at")
    )
    picked: list[tuple] = []
    for pk, origin, initiator_kind, agent_id, agent_ws, project_ws, aged_at in rows.iterator():
        rule = policy.resolve(Subject(
            kind=RetentionRule.TURN, workspace=agent_ws or project_ws, source=origin,
            principal=turn_principal(initiator_kind), agent_id=agent_id,
        ))
        cutoff = _cutoff(rule, now)
        if cutoff is None or aged_at >= cutoff:
            continue
        picked.append((pk, rule))
        if limit is not None and len(picked) >= limit:
            break
    for pk, rule in picked:
        tally.add(rule, "turns_scrubbed")
    if apply and picked:
        _scrub_turns([pk for pk, _ in picked], now)


def _scrub_turns(turn_ids: list, now: dt.datetime) -> None:
    from apps.harness.models import CallerToken, Turn, TurnEvent, TurnTranscript
    from apps.slack.models import SlackTurnPost

    for start in range(0, len(turn_ids), 500):
        ids = turn_ids[start:start + 500]
        with transaction.atomic():
            Turn.objects.filter(pk__in=ids).update(
                prompt="", result_note="", report_summary="", content_purged_at=now,
            )
            # What a host site attested on the message (`contact_api.HOST_CONTEXT_KEY`) is
            # content like the prompt it rode with.
            for turn in Turn.objects.filter(pk__in=ids, origin_ref__has_key="host_context").only("origin_ref"):
                ref = {k: v for k, v in (turn.origin_ref or {}).items() if k != "host_context"}
                Turn.objects.filter(pk=turn.pk).update(origin_ref=ref)
            TurnEvent.objects.filter(turn_id__in=ids).delete()
            TurnTranscript.objects.filter(turn_id__in=ids).delete()
            CallerToken.objects.filter(turn_id__in=ids).delete()
            # The status line carries the whole ask.
            SlackTurnPost.objects.filter(turn_id__in=ids).update(rendered="", prefix="")


# ---------------------------------------------------------------------- chats

def _sweep_chats(policy, tally, *, now, horizon, apply, limit, workspace=None) -> None:
    """Chat sessions, and every turn on them, resolved as ONE unit by the
    session's attributes so a conversation's messages and the prompts that
    produced them expire together."""
    from apps.canopy_sessions.models import Session

    sessions = Session.objects.all() if workspace is None else Session.objects.filter(workspace_id=workspace)
    rows = (
        sessions.filter(pk__in=_chat_candidates(horizon))
        .values_list("pk", "workspace_id", "agent_id", "contact_id", "created_by_id",
                     "origin", "metadata")
        .order_by("created_at")
    )
    touched = 0
    for pk, workspace_id, agent_id, contact_id, created_by_id, origin, metadata in rows.iterator():
        rule = policy.resolve(Subject(
            kind=RetentionRule.CHAT, workspace=workspace_id,
            source=chat_source(metadata=metadata, origin=origin),
            principal=chat_principal(contact_id=contact_id, created_by_id=created_by_id),
            agent_id=agent_id,
        ))
        cutoff = _cutoff(rule, now)
        if cutoff is None:
            continue
        if _purge_chat(pk, rule, cutoff, tally, now=now, apply=apply):
            touched += 1
            if limit is not None and touched >= limit:
                return


def sensitive_rule() -> RetentionRule:
    """The forced rule a sensitive conversation is held to — never a row, so no
    admin can edit or delete it. Tallied as rule #0."""
    return RetentionRule(pk=0, kind=RetentionRule.CHAT,
                         keep_days=int(getattr(settings, "CANOPY_SENSITIVE_KEEP_DAYS", 30)))


def _sweep_sensitive(tally, *, now, apply, limit) -> None:
    """Sensitive conversations past the forced period, and the session-less
    turns started from them.
    Runs whatever `CANOPY_RETENTION_ENFORCE` says. A workspace rule that is
    SHORTER still applies through `_sweep_chats` when enforcement is on."""
    from apps.canopy_sessions.models import Session
    from apps.harness import sensitivity
    from apps.harness.models import Turn

    rule = sensitive_rule()
    cutoff = _cutoff(rule, now)
    if apply:
        # A turn no runner started keeps its words in clear only until its deadline;
        # whatever is past it is closed now, prompt wiped, before anything is aged.
        from apps.harness.sweeps import expire_unrun_sensitive_turns  # noqa: PLC0415 — as the harness models above

        tally.add(rule, "turns_scrubbed", expire_unrun_sensitive_turns(now=now))
        # A file's agent copy is held no longer than its turn's words (`private_attachments`).
        from apps.canopy_sessions import private_attachments  # noqa: PLC0415 — as the harness models above

        private_attachments.sweep(now=now)
    # `has_key` narrows in SQL on every backend; the predicate decides.
    rows = (Session.objects.filter(pk__in=_chat_candidates(cutoff),
                                   metadata__has_key=sensitivity.rr.METADATA_KEY)
            .order_by("created_at"))
    touched = 0
    for session in rows.iterator():
        if not sensitivity.is_sensitive(session):
            continue
        if _purge_chat(session.pk, rule, cutoff, tally, now=now, apply=apply):
            touched += 1
            if limit is not None and touched >= limit:
                break
    # A session-less turn is sensitive through its chain (`requirements_of`): the
    # conversation it was started from, or any ancestor turn's. SQL narrows to
    # the turns that have either link; the predicate walks the chain. Expired,
    # unscrubbed turns only, so each is walked once and then drops out.
    turns = (_expired_turns(Turn.objects.filter(chat_session__isnull=True).filter(
        Q(parent_session__metadata__has_key=sensitivity.rr.METADATA_KEY)
        | Q(parent_turn__isnull=False)))
        .filter(aged_at__lt=cutoff)
        .select_related("parent_session", "parent_turn__chat_session",
                        "parent_turn__parent_session"))
    picked = [t.pk for t in turns.iterator(chunk_size=500) if sensitivity.is_sensitive(t)]
    tally.add(rule, "turns_scrubbed", len(picked))
    if apply and picked:
        _scrub_turns(picked, now)


def site_rule(app, keep_days: int) -> RetentionRule:
    """The rule a host site's contacts' conversations are held to: its own
    `site.retention_days` (`site_needs.retention_days_for`) — never a row, so no admin can
    edit it. Tallied as rule #-<site id>."""
    return RetentionRule(pk=-app.pk, kind=RetentionRule.CHAT, workspace_id=app.workspace_id,
                         principal=RetentionRule.CONTACT, keep_days=keep_days)


def _sweep_site_contacts(tally, *, now, apply, limit) -> None:
    """The conversations of a host site's contacts past the days the site itself asks for
    (`site.json`'s `site.retention_days`): the site is the system of record for its people
    (docs/architecture/host-systems-of-record.md), so its word holds whatever
    `CANOPY_RETENTION_ENFORCE` says, as a sensitive conversation's does. A workspace rule
    that is SHORTER still applies through `_sweep_chats` when enforcement is on, so the
    shorter of the two wins. A site whose document cannot be read asks for nothing."""
    from apps.canopy_sessions.models import Session  # noqa: PLC0415 — as the other sweeps: models load with a call
    from apps.host_grants import site_needs  # noqa: PLC0415 — host_grants reads models: loads with a call
    from apps.tokens.models import AppCredential  # noqa: PLC0415 — as above

    app_ids = (Session.objects.filter(contact__app__isnull=False)
               .values_list("contact__app_id", flat=True).distinct())
    touched = 0
    for app in AppCredential.objects.filter(pk__in=list(app_ids)).order_by("pk"):
        try:
            days = site_needs.retention_days_for(app)
        except Exception:  # noqa: BLE001 — one site's unreadable document must not stop the others
            logger.warning("retention: could not read site.retention_days for %s", app.pk, exc_info=True)
            continue
        if not days:
            continue
        rule = site_rule(app, days)
        cutoff = _cutoff(rule, now)
        rows = (Session.objects.filter(pk__in=_chat_candidates(cutoff), contact__app=app)
                .order_by("created_at").values_list("pk", flat=True))
        for pk in rows:
            if _purge_chat(pk, rule, cutoff, tally, now=now, apply=apply):
                touched += 1
                if limit is not None and touched >= limit:
                    return


def _chat_candidates(horizon) -> set:
    """Sessions holding ANYTHING older than the shortest rule, in a handful of
    bulk queries, so the per-session work (~10 queries) runs only where there
    is something to do rather than on every old session every hour. Every
    rule's cutoff is at or before `horizon`, so this is a superset of what any
    rule can expire."""
    from apps.canopy_sessions.models import (
        Attachment,
        Draft,
        HeldReport,
        Message,
        OwnChatNote,
        PageAction,
        ScheduleResult,
        Session,
        TransferRequest,
    )
    from apps.harness.models import Turn

    def ids(qs):
        # `.order_by()`: these models order by a column of their own (`Message` by `turn_index`), and
        # Django adds an ordering column to a DISTINCT's select, so without it the DISTINCT was over
        # (session, that column) — one row per message, not per session. Prod: 551k rows a call.
        return set(qs.order_by().values_list("session_id", flat=True).distinct())

    # Messages are the big table, most of it older than any horizon: ask each session for its OLDEST
    # message, one probe of `message_session_created_idx` (session, -created_at) a session, rather
    # than reading every old message to learn which sessions they belong to (prod: 4 s and 58k blocks
    # a call). A LIMIT 1 subquery, not an EXISTS: Postgres turns an EXISTS into a semi-join, which is
    # that same scan of every old message.
    oldest = Message.objects.filter(session_id=OuterRef("pk")).order_by("created_at").values("created_at")[:1]
    out = set(Session.objects.order_by().annotate(_oldest=Subquery(oldest)).filter(_oldest__lt=horizon)
              .values_list("pk", flat=True))
    out |= ids(Attachment.objects.filter(created_at__lt=horizon))
    out |= ids(Draft.objects.filter(updated_at__lt=horizon).exclude(body=""))
    out |= ids(PageAction.objects.filter(created_at__lt=horizon))
    out |= ids(TransferRequest.objects.filter(created_at__lt=horizon).exclude(brief=""))
    for end in ("session_id", "from_session_id"):  # a note is words of the chat it came from too
        out |= set(OwnChatNote.objects.filter(created_at__lt=horizon).order_by().values_list(end, flat=True).distinct())
    for end in ("session_id", "run_session_id", "turn__canopy_session_id", "turn__chat_session_id"):  # as a result is of its run's
        out |= set(ScheduleResult.objects.filter(created_at__lt=horizon, **{f"{end}__isnull": False})
                   .order_by().values_list(end, flat=True).distinct())
    for end in ("session_id", "parent_id"):
        out |= set(HeldReport.objects.filter(created_at__lt=horizon).order_by().values_list(end, flat=True).distinct())
    out |= set(
        _expired_turns(Turn.objects.filter(chat_session__isnull=False))
        .filter(aged_at__lt=horizon).order_by().values_list("chat_session_id", flat=True).distinct()
    )
    # Not yet emptied and archived: a candidate for the idle close.
    out |= set(
        Session.objects.filter(updated_at__lt=horizon)
        .exclude(title="", status=Session.ARCHIVED, page_state={})
        .values_list("pk", flat=True)
    )
    return out


def _purge_chat(session_id, rule, cutoff, tally, *, now, apply) -> bool:
    """Count (and, applying, drop) one session's expired content. True if it
    had any."""
    from apps.canopy_sessions import held_reports
    from apps.canopy_sessions.models import (
        Attachment,
        Draft,
        HeldReport,
        Message,
        OwnChatNote,
        PageAction,
        RunnerBinding,
        ScheduleResult,
        Session,
        TransferRequest,
    )
    from apps.canopy_sessions.schedule_results import of_words_in
    from apps.harness.models import Turn

    newest_expired = (
        Message.objects.filter(session_id=session_id, created_at__lt=cutoff)
        .aggregate(m=Max("turn_index"))["m"]
    )
    messages = (
        Message.objects.filter(session_id=session_id, turn_index__lte=newest_expired)
        if newest_expired is not None else Message.objects.none()
    )
    attachments = Attachment.objects.filter(session_id=session_id, created_at__lt=cutoff)
    drafts = Draft.objects.filter(session_id=session_id, updated_at__lt=cutoff).exclude(body="")
    actions = PageAction.objects.filter(session_id=session_id, created_at__lt=cutoff)
    briefs = TransferRequest.objects.filter(
        session_id=session_id, created_at__lt=cutoff,
    ).exclude(brief="")
    notes = OwnChatNote.objects.filter(Q(session_id=session_id) | Q(from_session_id=session_id), created_at__lt=cutoff)
    results = ScheduleResult.objects.filter(of_words_in(session_id), created_at__lt=cutoff)
    held = HeldReport.objects.filter(held_reports.of_words_in(session_id), created_at__lt=cutoff)
    turn_ids = list(
        _expired_turns(Turn.objects.filter(chat_session_id=session_id))
        .filter(aged_at__lt=cutoff).values_list("pk", flat=True)
    )
    session = Session.objects.get(pk=session_id)
    binding = RunnerBinding.objects.filter(session_id=session_id).first()
    idle = session.updated_at < cutoff and not (
        binding and any(t and t >= cutoff for t in (binding.last_interacted_at, binding.live_seen_at))
    ) and not Message.objects.filter(session_id=session_id, created_at__gte=cutoff).exists()
    closes = idle and (
        bool(session.title) or session.status == Session.ACTIVE or bool(session.page_state)
        or bool(binding and (binding.tail or binding.summary or binding.pending_question
                     or binding.subagents))
    )

    counts = {
        "chat_messages": messages.count(),
        "chat_attachments": attachments.count(),
        "chat_drafts": drafts.count(),
        "chat_page_actions": actions.count(),
        "chat_transfer_briefs": briefs.count(),
        "chat_notes": notes.count(),
        "chat_schedule_results": results.count(),
        "chat_held_reports": held.count(),
        "chat_turns_scrubbed": len(turn_ids),
        "chats_closed": int(closes),
    }
    if not any(counts.values()):
        return False
    for what, n in counts.items():
        tally.add(rule, what, n)
    tally.add(rule, "chats_touched")
    if not apply:
        return True

    attachments = attachments.exclude(pk__in=_delete_attachment_bytes(attachments))
    with transaction.atomic():
        locked = Session.objects.select_for_update().get(pk=session_id)
        # .update(), not save(): auto_now would bump updated_at, and a purge is
        # not activity. The floor only rises.
        fields = {"content_purged_at": now}
        if newest_expired is not None:
            fields["retention_floor_index"] = max(locked.retention_floor_index, newest_expired + 1)
        if closes:
            fields.update(title="", page_state={}, origin_resource="", page_actions_available=[],
                          status=Session.ARCHIVED, finish_push_due_at=None)
        Session.objects.filter(pk=session_id).update(**fields)
        messages.delete()
        attachments.delete()
        drafts.delete()
        actions.delete()
        briefs.update(brief="")
        notes.delete()
        results.delete()
        held.delete()
        if closes and binding is not None:
            RunnerBinding.objects.filter(pk=binding.pk).update(
                tail=[], summary="", pending_question=None, pending_answer=None,
                subagents=[],
            )
    if turn_ids:
        _scrub_turns(turn_ids, now)
    return True


def _delete_attachment_bytes(attachments) -> set:
    """Bytes before rows, best-effort, as in `sweep_unbound_attachments`.
    Returns the ids whose bytes could NOT be deleted, so the caller keeps their
    rows: a row that outlives a failed byte-delete is retried by the next
    sweep, while a blob that outlives its row is orphaned for good."""
    from apps.canopy_sessions import attachment_storage

    if not attachment_storage.is_configured():
        return set()
    failed = set()
    for pk, key, sealed_key in attachments.values_list("pk", "storage_key", "sealed_blob_key"):
        try:
            for k in (key, sealed_key):
                if k:
                    attachment_storage.delete(k)
        except Exception:  # noqa: BLE001
            logger.warning("retention: could not delete bytes for attachment %s", pk, exc_info=True)
            failed.add(pk)
    return failed


# --------------------------------------------------------- shared transcripts

def _sweep_shared(policy, tally, *, now, horizon, apply, limit) -> None:
    """Uploaded `/canopy:share-session` transcripts carry no workspace, so only
    deployment-wide rules reach them."""
    from apps.session_sharing.models import Session as SharedSession

    rule = policy.resolve(Subject(kind=RetentionRule.SHARED, workspace=None,
                                  principal=RetentionRule.MEMBER))
    cutoff = _cutoff(rule, now)
    if cutoff is None:
        return
    ids = SharedSession.objects.filter(created_at__lt=cutoff).order_by("created_at").values_list("pk", flat=True)
    ids = list(ids[:limit] if limit is not None else ids)
    tally.add(rule, "shared_transcripts_deleted", len(ids))
    if apply and ids:
        SharedSession.objects.filter(pk__in=ids).delete()
