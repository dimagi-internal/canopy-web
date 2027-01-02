"""Session housekeeping: the sweeps that close or hand on what nobody is driving, each
runnable by hand with a dry run, each with a kill switch.

* **The managed-child reaper** — `reaper.reap` (judges a managed child by its progress:
  reported back and done → closed; quiet without reporting back → needs judgment).
* **The long-quiet close** — `close_quiet`, part of the reaper's run: a top-level session a
  cloud runner holds (`staleness.cloud_held_q`; its openness is never observed, so a manual-mode
  one stays open until someone closes it) that has been quiet `SESSION_QUIET_CLOSE_AFTER` (72 h; no
  activity, no turn created or finished) is archived through the reaper's own close
  (`control.archive_session`, history kept). Never one with a turn queued, running or waiting on
  a person, a dialog up, a handoff (unless someone's to themselves, `reaper.own_handoff_q`)
  or a `needs_judgment` decision open, one set to stay open (`close_policy`), a managed child (the
  orphan reaper's; `reopened.py` has the exception), a Slack thread, a learning run's own conversation, or a sensitive one.
* **The turn-end settle** — `settle`: a TOP-LEVEL session whose last turn ran unattended
  (`staleness.unattended_q`) is archived when clearly done (`reap_state=settled`), and left
  alone when canopy cannot tell. When its last reply asks a person something, the question goes on the board and the
  session then closes: it is never handed to anyone (`ask_on_board.py`). Run when a turn ends
  (`settle_after_turn`, from `harness.turn_close.close_turn`) and on the clock as the
  backstop for a transcript that had not arrived yet (`settle_tick`). Never a session bound
  to a Slack thread: a plain reply into a closed thread is not delivered
  (`slack.services._closed_notice`), so closing one would break the conversation. Never a
  learning run's own conversation (`access.is_brain_conversation`): the run archives it
  itself when it ends (`brain.runs.finish`), and no one may read its words. One whose
  agent stopped mid-work is not done: it opens a failure investigation (`stopped_midwork`).
  A session with `close_when_finished` on is judged by its work instead of its words, attended or not
  (`close_policy.judge`); one with it off is never archived here. A person's own mail closes too, once its
  agent has answered it in auto mode and said `finished` (`staleness.answered_mail_q`,
  `close_policy.judge_answered_mail`); new mail on the thread reopens it.
* **Stale-handoff nudges** — `nudge_stale_handoffs`: a handoff open longer than
  `SESSION_HANDOFF_STALE` and untouched (`reaper.stale_handoffs`) gets ONE push to its
  person, and its attention row rises again (`attention.items` reads the nudge's time).

The clock and the manual trigger call the SAME function (`reap`, `settle`,
`nudge_stale_handoffs`); a dry run decides and writes nothing. A kill switch
(`SessionSweepSwitch`, `REAPER` / `SETTLE`) stops the clock and refuses a manual run that
would act (409 `reaper_paused` / `settle_paused`). Who may run them by hand and switch them:
`operator_slugs` — `perms.SESSIONS_OPERATE` (workspace admins), or whoever administers a
runner (`harness.runners.can_administer_runner`, the readiness-drill gate) for the workspaces
that box serves. Every action is an ownership event naming the caller, or `system:<sweep>`.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.utils import timezone

from apps.api.errors import TYPE_CONFLICT, TYPE_FORBIDDEN, ProblemError
from apps.harness import sensitivity
from apps.harness.models import Runner, Turn
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.links import scoped_path

from . import access, ask_on_board, blocked, close_policy, control, judging, ownership, reaper, reopened, staleness, stopped_midwork
from . import transcript_read
from .models import BRAIN_RUN_METADATA_KEY, PullRequestWatch, Session, SessionOwnershipEvent, SessionSweepSwitch

logger = logging.getLogger(__name__)

REAPER, SETTLE = "reaper", "settle"
SWEEPS = (REAPER, SETTLE)
_PAUSED = {REAPER: ownership.REAPER_PAUSED, SETTLE: ownership.SETTLE_PAUSED}

#: What a settle or nudge row says it did (beside the reaper's `reaped` / `needs_judgment`).
TO_BOARD, LEFT_OPEN, SKIPPED, NUDGED = "to_board", "left_open", "skipped", "nudged"
INVESTIGATED = "investigated"
BATCH = 200
SETTLE_WINDOW = timedelta(hours=24)


class SweepPaused(ProblemError):
    """A run that would act while its sweep's kill switch is off."""

    def __init__(self, sweep: str) -> None:
        code = _PAUSED[sweep]
        super().__init__(409, "Session sweep paused", type_=TYPE_CONFLICT, members={"error": code},
                         detail=f"the {sweep} is paused ({code}): a dry run still answers; "
                         f"resume it with POST /api/canopy-sessions/{sweep}/state")
        self.code = code


class NotOperator(ProblemError):
    def __init__(self) -> None:
        super().__init__(403, "Not a session operator", type_=TYPE_FORBIDDEN,
                         members={"error": ownership.NOT_OPERATOR},
                         detail="running the session housekeeping needs a workspace admin "
                         "(sessions.operate) or someone who may start a runner's readiness drill "
                         "(its owner or a runner admin), for the workspaces that box serves")


# -- the switches ----------------------------------------------------------------

def is_on(sweep: str) -> bool:
    """Whether `sweep` may act. On unless someone turned it off (no row is on)."""
    return not SessionSweepSwitch.objects.filter(name=sweep, enabled=False).exists()


def state(sweep: str) -> dict:
    row = SessionSweepSwitch.objects.select_related("changed_by").filter(name=sweep).first()
    return {"sweep": sweep, "enabled": row.enabled if row else True, "reason": row.reason if row else "",
            "changed_by": row.changed_by.email if row and row.changed_by_id else None,
            "changed_at": row.changed_at if row else None, "configured": configured(sweep)}


def configured(sweep: str) -> bool:
    """Whether the deployment runs this sweep at all (its setting), apart from the switch."""
    if sweep == SETTLE:
        return settle_enabled()
    return float(getattr(settings, "SESSION_ORPHAN_REAP_TICK_S", 600) or 0) > 0


def set_state(sweep: str, *, enabled: bool, reason: str, user) -> dict:
    row, _ = SessionSweepSwitch.objects.get_or_create(name=sweep)
    row.enabled, row.reason = bool(enabled), ownership.one_line(reason)
    row.changed_by = user if getattr(user, "is_authenticated", False) else None
    row.changed_at = timezone.now()
    row.save()
    logger.info("session sweep %s %s by %s: %s", sweep, "resumed" if enabled else "paused",
                getattr(user, "pk", None), row.reason)
    return state(sweep)


def require_on(sweep: str, *, dry_run: bool) -> None:
    if not dry_run and not is_on(sweep):
        raise SweepPaused(sweep)


def settle_enabled() -> bool:
    return bool(getattr(settings, "SESSION_SETTLE_ENABLED", True))


# -- who may run them -------------------------------------------------------------

def operator_slugs(user, within: set[str] | None) -> set[str]:
    """The workspaces (of `within`) where `user` may run the housekeeping by hand: where
    they hold `sessions.operate`, and every workspace a runner they administer serves
    (`can_administer_runner` — the readiness-drill gate — and `runner_tenant_slugs`)."""
    from apps.harness import runners as harness_runners  # noqa: PLC0415 — harness.runners reaches canopy_sessions
    from apps.harness.routing_orders import runner_tenant_slugs_of  # noqa: PLC0415 — routing reaches canopy_sessions

    if not getattr(user, "is_authenticated", False):
        return set()
    slugs = perms.slugs_with(user, perms.SESSIONS_OPERATE, within=within)
    boxes = list(Runner.objects.exclude(status=Runner.RETIRED).filter(Q(owner=user) | Q(admins__user=user))
                 .distinct().select_related("owner").prefetch_related("enrollments"))
    mine = harness_runners.administered_runner_ids(user, boxes)
    for served in runner_tenant_slugs_of([b for b in boxes if b.pk in mine]).values():
        slugs |= served if within is None else (served & within)
    return slugs


def require_operator(request) -> set[str]:
    slugs = operator_slugs(request.user, wsvc.request_workspace_slugs(request))
    if not slugs:
        raise NotOperator()
    return slugs


def rows_out(rows: list[reaper.Row], viewer) -> list[dict]:
    """What a run answers, per session. Its title only to someone who may read the session
    (a private conversation is never titled): running the housekeeping is not reading."""
    ids = [r.session.pk for r in rows]
    readable = set(access.readable_sessions(viewer).filter(pk__in=ids).values_list("pk", flat=True)) if ids else set()
    out = []
    for r in rows:
        s = r.session
        title = ""
        if sensitivity.is_sensitive(s):
            title = "A private conversation"
        elif s.pk in readable:
            title = s.title or ""
        agent = s.agent.slug if s.agent_id else (s.owner_agent.slug if s.owner_agent_id else "")
        out.append({"id": s.pk, "title": title[:200], "agent": agent, "action": r.action, "why": r.why})
    return out


# -- the reaper, by hand ----------------------------------------------------------

def run_reaper(*, dry_run: bool, workspace_slugs, session_ids=None, ignore_ttl: bool = False,
               actor=None) -> list[reaper.Row]:
    """The manual trigger: `reaper.reap`, the tick's own function, narrowed."""
    require_on(REAPER, dry_run=dry_run)
    rows = reaper.reap(dry_run=dry_run, session_ids=session_ids, ignore_ttl=ignore_ttl,
                       workspace_slugs=workspace_slugs, actor=actor)
    rows += close_quiet(dry_run=dry_run, session_ids=session_ids, workspace_slugs=workspace_slugs,
                        actor=actor)
    if session_ids is None:
        return rows
    # A session named by hand that the reaper passed over still gets a row saying why: a
    # silent empty answer reads as "the reaper is broken" (it was the smoke's step g).
    seen = {r.session.pk for r in rows}
    named = Session.objects.filter(pk__in=list(session_ids)).exclude(pk__in=seen)
    if workspace_slugs is not None:
        named = named.filter(workspace_id__in=list(workspace_slugs))
    for s in named.select_related("parent_turn", "agent", "owner_agent"):
        rows.append(reaper.Row(s, SKIPPED, _why_not_orphan(s, ignore_ttl=ignore_ttl)))
    return rows


def _why_not_orphan(s: Session, *, ignore_ttl: bool) -> str:
    """Why `reaper.reap` passed over `s`, in the order its filters apply."""
    if s.ownership != ownership.MANAGED:
        return (f"not a managed child (ownership {s.ownership or 'none'}), and not a cloud-held session "
                "quiet for SESSION_QUIET_CLOSE_AFTER with nothing waiting on it")
    if s.status == Session.ARCHIVED:
        return "already closed"
    if reopened.taken_up(s):
        return ("somebody wrote in it after it was closed, so it is theirs, not its parent's: closed only when quiet for "
                "SESSION_QUIET_CLOSE_AFTER")
    if s.reap_state:
        return f"already decided by the reaper ({s.reap_state})"
    if s.parent_turn_id and s.parent_turn.status not in Turn.TERMINAL:
        return f"its parent turn is still {s.parent_turn.status}: the parent is driving it"
    if staleness.driving_turns_of(s).filter(status__in=list(Turn.NON_TERMINAL)).exists():
        return "a turn on it is in flight: it is still working, not an orphan"
    if reaper.has_reported(s):
        return ("it reported back but is not clearly done yet; judged after SESSION_ORPHAN_TTL "
                "(pass ignore_ttl to judge it now)")
    if not ignore_ttl:
        return "active within SESSION_ORPHAN_TTL: still working (pass ignore_ttl to judge it now)"
    return "not eligible (see reaper.reap)"


def reaper_tick() -> list[reaper.Row]:
    if not is_on(REAPER):
        return []
    return reaper.reap() + close_quiet(dry_run=False)


# -- the long-quiet close ------------------------------------------------------------

QUIET_CLOSED = "closed_quiet"


def quiet_close_after() -> timedelta | None:
    """`SESSION_QUIET_CLOSE_AFTER`, or None when it is off (0)."""
    seconds = int(getattr(settings, "SESSION_QUIET_CLOSE_AFTER", 72 * 3600) or 0)
    return timedelta(seconds=seconds) if seconds > 0 else None


def answers_to_nobody_q() -> Q:
    """No person was handed it and no parent hears of it, so a sweep may close it when it is
    done: an agent's own work (`ownership.OWN`, whatever it came from), or a session with no
    parent and no ownership."""
    return Q(ownership=ownership.OWN) | Q(ownership="", parent_session__isnull=True, parent_turn__isnull=True)


def quiet_candidates_q() -> Q:
    """A session that answers to nobody, or that someone handed to themselves
    (`reaper.own_handoff_q`), which a cloud runner holds and nothing waits on: open (any other
    handoff waits on its person, a managed child is the orphan reaper's unless somebody else took it up after it was
    closed, `reopened.py`), no decision
    left for a person, no dialog up, not bound to a Slack thread (a reply into a closed
    thread is not delivered) and not a learning run's own conversation."""
    no_dialog = Q(runner_binding__pending_question__isnull=True) | Q(runner_binding__pending_question={})
    to_themselves = Q(parent_session__isnull=True, parent_turn__isnull=True) & reaper.own_handoff_q()
    return ((answers_to_nobody_q() | to_themselves | reopened.taken_up_q()) & ~blocked.unanswered_q()
            & (Q(close_when_finished__isnull=True) | Q(close_when_finished=True))
            & ~Q(status=Session.ARCHIVED) & ~Q(reap_state=ownership.NEEDS_JUDGMENT)
            & ~Q(metadata__has_key="slack_thread") & ~Q(metadata__has_key=BRAIN_RUN_METADATA_KEY)
            & staleness.cloud_held_q() & no_dialog)


def close_quiet(*, dry_run: bool, session_ids=None, workspace_slugs=None, actor=None,
                now=None) -> list[reaper.Row]:
    """Archive the sessions of `quiet_candidates_q` quiet longer than
    `SESSION_QUIET_CLOSE_AFTER`: no activity (`transcript_read.with_activity`) and no turn
    on them created or finished since, and none queued, running or waiting on a person.
    A sensitive conversation is left alone. Through the reaper's own close, as the reaper
    (`ownership.REAPER`); each a `reaped` event. Returns a row per session closed."""
    after = quiet_close_after()
    if after is None:
        return []
    now = now or timezone.now()
    cutoff = now - after
    recent = staleness.driving_turns().filter(
        Q(status__in=list(Turn.NON_TERMINAL)) | Q(created_at__gte=cutoff) | Q(finished_at__gte=cutoff))
    rows = (transcript_read.with_activity(Session.objects.filter(quiet_candidates_q()))
            .filter(_activity__lt=cutoff).exclude(Exists(recent)))
    if session_ids is not None:
        rows = rows.filter(pk__in=list(session_ids))
    if workspace_slugs is not None:
        rows = rows.filter(workspace_id__in=list(workspace_slugs))
    rows = rows.select_related("agent", "owner_agent", "runner_binding__runner").order_by("_activity")[:BATCH]
    out: list[reaper.Row] = []
    for session in rows:
        if sensitivity.is_sensitive(session):
            continue
        why = f"quiet since {session._activity:%Y-%m-%d}, nothing queued or waiting on a person: closed"
        if not dry_run:
            try:
                with transaction.atomic():
                    control.archive_session(session, by=ownership.REAPER, user=actor)
                    session.reap_state, session.reaped_at = ownership.REAPED, now
                    Session.objects.filter(pk=session.pk).update(reap_state=ownership.REAPED, reaped_at=now)
                    ownership.log_event(session, SessionOwnershipEvent.REAPED, before=session.ownership, actor=actor,
                                        reason=why, system=ownership.SYS_REAPER)
            except Exception:  # noqa: BLE001 — one row must not stop the sweep
                logger.exception("quiet close could not close %s", session.pk)
                continue
        out.append(reaper.Row(session, QUIET_CLOSED, why))
    return out


# -- the turn-end settle ------------------------------------------------------------

def candidates_q() -> Q:
    """An open session, not yet decided (or settled once and reopened since), not bound to a Slack thread and not a
    learning run's own conversation nor one waiting for a pull request (`pr_watches`), that either answers to nobody and
    was unattended or is mail its agent finished answering, or is set to close when finished (`close_policy`).
    Not one somebody reopened after a settle, until a turn has run in it. One handed to a person is a candidate again only once it was set anew after that."""
    unattended = (answers_to_nobody_q() & (staleness.unattended_q() | staleness.answered_mail_q())
                  & staleness.worked_in_since_decided_q())
    set_anew = Q(ownership=ownership.HANDOFF) & Q(reaped_at__lt=F("close_when_finished_at"))
    closes = Q(close_when_finished=True) & (Q(ownership__in=("", ownership.OWN)) | set_anew)
    return (~Q(status=Session.ARCHIVED) & ~blocked.unanswered_q() & (Q(reap_state="") | Q(reap_state=ownership.SETTLED))
            & ~Q(metadata__has_key="slack_thread") & ~Q(metadata__has_key=BRAIN_RUN_METADATA_KEY)
            & ~Q(PullRequestWatch.live_in_session()) & (unattended | closes))


def _why_not(session: Session) -> str:
    """Why `session` is not a settle candidate, in a few words."""
    if session.status == Session.ARCHIVED:
        return "already closed"
    if session.ownership not in ("", ownership.OWN):
        return f"already {session.ownership}"
    if blocked.is_unanswered(session):
        return "it told its parent it is blocked, and nobody has answered"
    if not session.ownership and (session.parent_session_id or session.parent_turn_id):
        return "a child session nobody said who owns: take it over, or close it"
    if "slack_thread" in (session.metadata or {}):
        return "bound to a Slack thread: a reply into a closed thread would not reach it"
    if access.is_brain_conversation(session):
        return "a learning run's own conversation: the run closes it, and no one is handed it"
    if session.pull_request_watches.filter(ended_at__isnull=True).exists():
        return "waiting for a pull request or a time: canopy starts its next turn when that is over"
    if session.reap_state:
        return f"already decided: {session.reap_state}"
    if session.reaped_at and not staleness.driving_turns_of(session).filter(created_at__gt=session.reaped_at).exists():
        return "reopened since it was settled, and no turn has run in it"
    return ("not unattended: a person's conversation or work, or not run in auto mode (mail closes once its agent "
            "answered it in auto mode and said `finished`, unless a person has written in the session)")


def person_asked(session: Session):
    """Who a finished run's question is for, when canopy files the card itself: who started it when it was
    set to close when finished, the person who set up the
    trigger or schedule that started it, else its agent's owner — a member here and where its agent's
    board is, never an agent's login. None when there is nobody."""
    from apps.harness import triggers  # noqa: PLC0415 — triggers reaches harness services

    first = staleness.driving_turns_of(session).order_by("created_at").first()
    candidates = [session.created_by] if session.close_when_finished and session.created_by_id else []
    if first is not None:
        trigger = triggers.of_turn(first)
        if trigger is not None:
            candidates.append(triggers.accountable(trigger))
    agent = session.agent if session.agent_id else None
    if agent is not None and agent.owner_id:
        candidates.append(agent.owner)
    for person in candidates:
        if (person is not None and person.is_active and ownership.agent_of_login(person) is None
                and wsvc.is_member(person, session.workspace_id)
                and (agent is None or wsvc.is_member(person, agent.workspace_id))):
            return person
    return None


def _stopped_row(session: Session, turn, *, may_open: bool, dry_run: bool, actor) -> reaper.Row:
    """The row of a session that stopped mid-work (`stopped_midwork`), its investigation opened."""
    if stopped_midwork.investigated(session, turn):
        return reaper.Row(session, LEFT_OPEN, "it stopped mid-work: already under investigation")
    if not may_open:
        return reaper.Row(session, LEFT_OPEN, "it stopped mid-work: this run opened its most investigations")
    if dry_run or stopped_midwork.investigate(session, turn, actor=actor):
        return reaper.Row(session, INVESTIGATED, "it stopped mid-work with no closing reply")
    return reaper.Row(session, LEFT_OPEN, "it stopped mid-work, and auto-debug takes no investigation for it")


def _put_on_board(session: Session, words: str, *, closes: bool, dry_run: bool) -> reaper.Row | None:
    """A finished session asks a person something (`words`). The row that says what came of it, or None when the
    question was dealt with and the session may close."""
    starter = session.created_by
    if starter is not None and ownership.agent_of_login(starter) is None:
        return reaper.Row(session, LEFT_OPEN, f"it asks {starter.email}, who started it: {words}")
    if staleness.driving_turns_of(session).filter(staleness.person_turn_q()).exclude(origin=Turn.ORIGIN_EMAIL).exists():
        return reaper.Row(session, LEFT_OPEN, f"a person wrote in it, and it asks them: {words}")
    if ask_on_board.asked(session):
        # One that closes itself closes on its work, never on its words.
        return reaper.Row(session, LEFT_OPEN, "its question was put on the board, and its work is not done") if closes else None
    if dry_run:
        return reaper.Row(session, TO_BOARD, words)
    refused = ask_on_board.ask(session, words)
    if not refused:
        return reaper.Row(session, TO_BOARD, words)
    person = person_asked(session)
    if person is None:
        return reaper.Row(session, LEFT_OPEN, f"it asks something, but nobody here to ask, and {refused}")
    key = ask_on_board.file(session, person)
    return reaper.Row(session, TO_BOARD, f"{key}: {words}") if closes else None


def _settle_one(session: Session, *, dry_run: bool, actor, now, may_investigate: bool = True) -> reaper.Row:
    try:
        stopped, turn = stopped_midwork.judge(session, now)
        if stopped == stopped_midwork.QUIETING:
            return reaper.Row(session, LEFT_OPEN, "it stopped mid-work a moment ago")
        if stopped:
            return _stopped_row(session, turn, may_open=may_investigate, dry_run=dry_run, actor=actor)
        closes = session.close_when_finished
        mail = not closes and Session.objects.filter(staleness.answered_mail_q(), pk=session.pk).exists()
        verdict, why = (close_policy.judge(session) if closes
                        else close_policy.judge_answered_mail(session) if mail
                        else judging.classify(session, empty_is_inert=False))
    except Exception:  # noqa: BLE001 — doubt leaves it open, never closes
        logger.exception("settle could not classify %s", session.pk)
        return reaper.Row(session, LEFT_OPEN, "could not be read: left open")
    if verdict == judging.UNSURE:
        return reaper.Row(session, LEFT_OPEN, why)
    if verdict == judging.INERT and closes is False:
        return reaper.Row(session, LEFT_OPEN, "it is set to stay open until a person closes it")
    if verdict == judging.ASKS:
        row = _put_on_board(session, why, closes=bool(closes), dry_run=dry_run)
        if row is not None:
            return row
        why = "its question is on the board, or needed nobody"
    if not dry_run:
        with transaction.atomic():
            control.archive_session(session, by=ownership.REAPER, user=actor)
            session.reap_state, session.reaped_at = ownership.SETTLED, now
            Session.objects.filter(pk=session.pk).update(reap_state=ownership.SETTLED, reaped_at=now)
            ownership.log_event(session, SessionOwnershipEvent.SETTLED, before=session.ownership, actor=actor,
                                reason=ownership.one_line(why) if closes or mail else "unattended and done: archived",
                                system=ownership.SYS_SETTLE)
    return reaper.Row(session, ownership.SETTLED, why)


def settle(*, dry_run: bool, session_ids=None, since=None, agent: str = "", workspace_slugs=None,
           actor=None, now=None) -> list[reaper.Row]:
    """Settle finished unattended top-level sessions (the module docstring). `session_ids`:
    just those (one not a candidate comes back `skipped` with why); else every candidate
    active since `since` (default `SETTLE_WINDOW` ago). Returns a row per session."""
    require_on(SETTLE, dry_run=dry_run)
    now = now or timezone.now()
    base = Session.objects.all()
    if workspace_slugs is not None:
        base = base.filter(workspace_id__in=list(workspace_slugs))
    if agent:
        base = base.filter(agent__slug=agent)
    rows = transcript_read.with_activity(base.filter(candidates_q()))
    out: list[reaper.Row] = []
    if session_ids is not None:
        ids = list(session_ids)
        rows = rows.filter(pk__in=ids)
        found = {s.pk for s in rows}
        for s in base.filter(pk__in=ids).exclude(pk__in=found).select_related("agent", "owner_agent"):
            out.append(reaper.Row(s, SKIPPED, _why_not(s)))
    else:
        rows = rows.filter(_activity__gte=since or (now - SETTLE_WINDOW))
    rows = rows.select_related("agent", "owner_agent", "runner_binding__runner").order_by("-_activity")[:BATCH]
    for session in rows:
        try:
            opened = sum(1 for r in out if r.action == INVESTIGATED)
            out.append(_settle_one(session, dry_run=dry_run, actor=actor, now=now,
                                   may_investigate=opened < stopped_midwork.MAX_PER_RUN))
        except Exception:  # noqa: BLE001 — one row must not stop the sweep
            logger.exception("settle could not settle %s", session.pk)
    return out


def closing_of(session: Session) -> dict:
    """Whether `session` closes itself, and what the settle would do with it now (the Session info panel)."""
    now = ""
    if session.close_when_finished and session.status != Session.ARCHIVED:
        rows = settle(dry_run=True, session_ids=[session.pk])
        now = rows[0].why if rows else ""
    return {"enabled": session.close_when_finished, "set_at": session.close_when_finished_at,
            "work_kind": session.work_kind, "now": now}


def settle_after_turn(turn_id) -> None:
    """A turn ended done: settle the session it ran in, if it is one the settle may close. Never raises."""
    try:
        if not settle_enabled() or not is_on(SETTLE):
            return
        turn = Turn.objects.filter(pk=turn_id).only("chat_session_id", "canopy_session_id", "status").first()
        sid = turn and turn.home_session_id
        if not sid or turn.status != Turn.DONE:
            return
        if Session.objects.filter(candidates_q(), pk=sid).exists():
            settle(dry_run=False, session_ids=[sid])
    except Exception:  # noqa: BLE001 — tidying a session is never worth a failed close
        logger.exception("settle after turn %s failed", turn_id)


def settle_tick() -> list[reaper.Row]:
    if not settle_enabled() or not is_on(SETTLE):
        return []
    return [r for r in settle(dry_run=False) if r.action != LEFT_OPEN]


# -- stale-handoff nudges -------------------------------------------------------------

def _nudged_since_handed():
    return SessionOwnershipEvent.objects.filter(session=OuterRef("pk"), kind=SessionOwnershipEvent.NUDGED,
                                                at__gte=OuterRef("_handed"))


def last_nudge():
    """For a Session queryset: when it was last nudged (the attention row's time)."""
    return Subquery(SessionOwnershipEvent.objects.filter(
        session=OuterRef("pk"), kind=SessionOwnershipEvent.NUDGED).order_by("-at").values("at")[:1])


def nudge_stale_handoffs(*, dry_run: bool, workspace_slugs=None, actor=None, now=None) -> list[reaper.Row]:
    """One push per stale handoff to its person (`reaper.stale_handoffs`), never a
    second for the same handoff; recorded as a `nudged` event, which lifts its attention
    row again. Returns a row per session."""
    now = now or timezone.now()
    rows = Session.objects.all()
    if workspace_slugs is not None:
        rows = rows.filter(workspace_id__in=list(workspace_slugs))
    rows = (reaper.stale_handoffs(rows, now).exclude(Exists(_nudged_since_handed()))
            .select_related("agent", "owner_agent", "handoff_to").order_by("_handed")[:BATCH])
    out = []
    for s in rows:
        person = s.handoff_to
        if person is None:
            continue
        hours = int((now - s._handed).total_seconds() // 3600)
        why = f"handed to {person.email} {hours}h ago and untouched"
        if not dry_run:
            try:
                with transaction.atomic():
                    ownership.log_event(s, SessionOwnershipEvent.NUDGED, before=s.ownership, actor=actor,
                                        reason=why, system=ownership.SYS_NUDGE)
                    transaction.on_commit(lambda s=s, person=person: _push(s, person))
            except Exception:  # noqa: BLE001
                logger.exception("could not nudge handoff %s", s.pk)
                continue
        out.append(reaper.Row(s, NUDGED, why))
    return out


def _push(session: Session, person) -> None:
    """The nudge itself: the push a person already gets for what waits on them."""
    from apps.push.services import send_to_user  # noqa: PLC0415 — push imports canopy_sessions

    try:
        private = sensitivity.is_sensitive(session)
        title = "Still waiting on you"
        body = ("A private conversation was handed to you" if private
                else f"{(session.title or 'A session')[:80]}: {session.handoff_reason or 'handed to you'}")
        send_to_user(person, title, body, scoped_path(session.workspace_id, f"/sessions/{session.pk}"))
    except Exception:  # noqa: BLE001 — a push is never worth a failed sweep
        logger.exception("could not push the nudge for %s", session.pk)


def nudge_tick() -> list[reaper.Row]:
    return nudge_stale_handoffs(dry_run=False)
