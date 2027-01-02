"""A conversation that ended its turn to wait for a pull request is started again when the wait is over.

A turn that waits for a merge queue or a deploy holds a machine for up to hours. Instead the agent sets a watch from
inside its running turn (`register`) and ends the turn. When the pull request merges, conflicts, is closed, fails a
check or leaves the merge queue unmerged, when its deploy finishes, or when the time given runs out, canopy sends the
conversation ONE message saying which, with the link (`_end`). The same conversation goes on, not a new run.

**Authority.** The woken turn is what a one-off schedule set in that same turn would be: a SYSTEM turn accountable to
the person the work is for, else to the agent's own login (`_accountable`), bounded by them (`turn_mode`), and started
only while they could still set such a schedule (`triggers.refusal`) and, in somebody's chat, write in it. Nothing the agent
or GitHub wrote is in the message, only the pull request's address and canopy's own words. A turn an agent sent to fix
one record (`harness.sent_to_fix`) waits as itself when no person asked, and the woken turn is still sent to that record.

**Reading GitHub.** canopy-web receives no GitHub webhook and holds no credential, so it reads public repositories
only (`common.github_public`), on a clock (`tick`). Two requests answer for every watch in a repository: its events
(merged, closed, queued, dropped) and its newest workflow runs, whatever their state: GitHub's own filter for failed
ones leaves some out. A failed run has its pull request's checks read at once; one still going, whose required check may
have failed already, every few minutes (`CHECKS_EVERY_S`). A pull request's own page is read less often, for a conflict.
`PER_HOUR` bounds it all: with many watches each is read later, never more, and the one-by-one reads give way first
(`YIELDS`) but always come round.

**A failed check** ends the wait when the base branch requires it and it is not being run again (`_by_checks`). Checks
that have already failed when the watch is set are answered at once, and no watch is set.

**A workflow run** (`register_run`): a test or a build an agent started by hand, in a public repository. The same watch,
with the run's id for a number, read one by one every `RUN_EVERY_S` until GitHub says it is over.

**A plain time** (`wait_for_a_time`): for what canopy cannot see the end of, or that ends at a known time, like a learning
run or a job on a clock. The same watch with no pull request: same authority, same single message, no read of GitHub. A
conversation may be started so `MAX_TIMES` a day, so none keeps itself going.

**A conversation that began as an email** is the session its turn runs in, which holds the earlier messages, never the
thread's anchor, which holds none. Whoever asked reads their mail, not that session, so the message names the thread to
answer on (`_answer_on`). canopy itself mails nobody.

**What the conversation has seen already** starts no turn. A wait that ends while a turn runs in the conversation, or is
about to, is kept (`_must_wait`: `outcome` and `over_at` set, `ended_at` not) until that is over, and the agent may take it
back meanwhile, by itself (`stop`) or because `canopy wait` read the merge or the deploy (`seen`). Only a turn that takes
messages as it runs is told at once. What is queued there may never run, so it holds a wait for `ABOUT_TO` only. One that
ends while another's message is not read yet joins that message (`_join`).

While a watch is live its conversation is not finished: the turn-end settle, the orphan reaper and the "it went
quiet" message to a managing conversation leave it alone (`PullRequestWatch.live_in_session`).
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import quote

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.common import github_public
from apps.events import services as events
from apps.harness import initiator as who
from apps.harness import mail_anchor, riders, routing, sensitivity, sent_to_fix, shared_lane, triggers, turn_asker
from apps.harness.caller_context import acting_cap
from apps.harness.models import AgentSchedule, SentToFix, Turn
from apps.harness.services import capped_before

from . import access, caller_conversation, mail_work, ownership, send, send_paths
from .models import PullRequestWatch, Session, SessionHandoff

logger = logging.getLogger(__name__)

VIA = "pr_watch"
MERGED, CLOSED, CONFLICT, LEFT_QUEUE = "merged", "closed", "conflict", "left_queue"
CHECK_FAILED, DEPLOYED, DEPLOY_FAILED, NO_DEPLOY, TIMED_OUT = (
    "check_failed", "deployed", "deploy_failed", "no_deploy", "timed_out")
RUN_PASSED, RUN_FAILED = "run_passed", "run_failed"
#: The time a conversation asked for has come.
TIME_UP = "time_up"
#: Ended with nobody to wake: the conversation was closed, or its agent took the watch back.
SESSION_CLOSED, STOPPED = "session_closed", "stopped"

#: Under the reaper's `SESSION_ORPHAN_TTL`, and a wait longer than a day is a question for a person.
MAX_HOURS = 24
MAX_LIVE = 10
#: How often in a day one conversation is started again at a time it set itself.
MAX_TIMES = 12
#: A pull request moving between auto-merge and the queue is briefly in neither.
QUEUE_GRACE = dt.timedelta(seconds=90)
#: How long after the merge (or the watch) a deploy may still be about to be started.
DEPLOY_GRACE = dt.timedelta(minutes=15)
#: A wake that keeps failing on canopy's side is given up this long after the watch ran out.
GIVE_UP_AFTER = dt.timedelta(hours=1)
#: How long after the end a queued turn, or a move to another machine, may still be about to run.
ABOUT_TO = dt.timedelta(minutes=5)
#: A conversation where one turn follows the other is told this long after the watch ran out, behind what runs there.
KEPT_PAST = dt.timedelta(minutes=30)

EVENTS_EVERY_S, RUNS_EVERY_S, DEPLOYS_EVERY_S, PAGE_EVERY_S = 3 * 60, 3 * 60, 5 * 60, 12 * 60
RUN_EVERY_S = 6 * 60
#: A pull request's checks, by what its commit's workflow runs were last seen doing (`_read_runs`).
GOING, OVER = "going", "over"
CHECKS_EVERY_S = {GOING: 4 * 60, None: 12 * 60, OVER: 36 * 60}
#: When there is not enough for all, how many times longer each waits than a read that answers for them all.
YIELDS = {"checks": 1, "page": 2, "run": 2}
#: What a branch requires changes rarely.
REQUIRED_FOR_S = 6 * 3600
#: Of the 60 requests an hour GitHub gives, the most this spends, and the most at once.
PER_HOUR, BURST = 48, 6
_ALLOWANCE = "pr-watch:allowance"

_REPO = re.compile(r"[\w.-]+/[\w.-]+")
_WORKFLOW = re.compile(r"[\w.-]+\.ya?ml")
_FAILED = {"failure", "timed_out", "cancelled", "startup_failure", "action_required"}
#: What an answer that is not the shape GitHub documents raises.
_NOT_ITS_SHAPE = (KeyError, TypeError, AttributeError, ValueError)
_QUEUE_EVENTS = {"added_to_merge_queue", "removed_from_merge_queue", "auto_merge_enabled", "auto_merge_disabled"}


class WatchRefused(Exception):
    """A watch that cannot be set: `status` is the HTTP status that says why."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class End:
    outcome: str
    link: str = ""


def link(watch: PullRequestWatch) -> str:
    if watch.until == PullRequestWatch.RUN:
        return f"https://github.com/{watch.repo}/actions/runs/{watch.number}"
    return f"https://github.com/{watch.repo}/pull/{watch.number}"


# -- setting one -------------------------------------------------------------------

def _serving(user, credential):
    """(the turn the caller is running in, its conversation). Both from the login canopy issued for that turn, never
    from anything the caller says."""
    served = turn_asker.serving(user, credential)
    if served is None:
        raise WatchRefused(403, "only an agent's own running turn sets this wait, with the login canopy "
                                "gave that turn")
    turn, session_id = served
    session = (Session.objects.select_related("agent").filter(pk=session_id).first() if session_id
               else turn.home_session)
    if session is None or mail_anchor.is_unlinked_mail(turn, session):
        raise WatchRefused(409, "this turn's conversation is not known in canopy yet: its runner links it shortly "
                                "after the turn starts. Try again shortly")
    return turn, _where_the_work_is(turn, session, user)


def _where_the_work_is(turn, session: Session, login) -> Session:
    """A child's report to work that began as an email starts its turn on the mail thread's own record, which holds nothing.
    What that turn waits for ends in the thread's work session, when the person it is for may write there and canopy may
    start a turn there; else in `session`, as before. And a mail's own turn, in a work session its person may not write
    in, waits on that record."""
    person = _accountable(turn, login)
    if not mail_anchor.is_thread_record(session):
        elsewhere = turn.origin == Turn.ORIGIN_EMAIL and turn.chat_session_id not in (None, session.pk)
        if elsewhere and person is not None and not _let_in(session, person):
            return turn.chat_session
        return session
    for work in mail_anchor.open_work_of(session):
        if refusal(work, person) is None and access.can_write(person, work):
            return work
    return session


def _accountable(turn, login):
    """Whose authority the woken turn has: the person `turn` answers to, else the agent itself when nobody is behind
    the turn, as for a schedule it sets up (`schedule_services._creator`). None when someone is behind it whom canopy
    cannot vouch for, or who is gone: the agent's own authority may be more than theirs."""
    person = turn_asker.accountable_person(turn)
    if person is not None:
        if turn.initiator_user_id == person.pk:
            acting_cap(turn)  # their own turn's acts_as holds here too
            return turn.initiator_user
        return person
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    if ref.get("on_behalf_of") or turn_asker.reads_for_of(turn) is not None:
        return None
    if turn.initiator_kind == who.AGENT or sent_to_fix.sent_by_an_agent(turn):
        return login
    if turn.initiator_kind == who.SYSTEM and turn.initiator_user_id in (None, login.pk):
        return login
    return None


def refusal(session: Session, person) -> str | None:
    """Why canopy may not start `session`'s next turn for `person`, or None. Asked when the watch is set and again
    when it ends."""
    if session.status == Session.ARCHIVED or access.is_content_deleted(session):
        return "this conversation is closed"
    if session.agent_id is None:
        return "this conversation has no agent"
    if person is None:
        return "canopy cannot tell who this turn works for, so it may not start another one for them"
    if (sensitivity.is_sensitive(session) or caller_conversation.is_confined(session)
            or access.is_brain_conversation(session) or access.is_review_conversation(session)):
        return "canopy starts no turn of its own in this kind of conversation"
    why = triggers.refusal(AgentSchedule(agent=session.agent, created_by=person, kind=AgentSchedule.CRON))
    if why is not None:
        return why
    if not _let_in(session, person):
        return f"{person.email} may not write in this conversation"
    return None


def _let_in(session: Session, person) -> bool:
    """An agent's own run (no creator: a schedule's, a dispatch's) is nobody's chat: the turn that set the watch ran in it
    for this same person. In somebody's chat they must still be let in."""
    of_someone = session.created_by_id is not None or session.contact_id is not None
    return not of_someone or session.agent.is_own_login(person) or access.can_write(person, session)


def _may_wait(user, credential):
    """(the caller's turn, its conversation, whose authority the woken turn has), or WatchRefused."""
    turn, session = _serving(user, credential)
    person = _accountable(turn, user)
    if (why := refusal(session, person)) is not None:
        raise WatchRefused(403, f"{why}. Wait for it in this turn instead: canopy wait")
    return turn, session, person


def wait_for_a_time(user, credential, *, minutes: int, now=None) -> PullRequestWatch | None:
    """Start the caller's conversation again in `minutes`: the watch, or None when 0 took back the one there was. One a
    conversation: setting it again moves it. How short or long is `WakeUpIn`'s to say. Raises WatchRefused."""
    now = now or timezone.now()
    if minutes == 0:
        _turn, session = _serving(user, credential)
        _end_live(session.pull_request_watches, "", 0, STOPPED)
        return None
    turn, session, person = _may_wait(user, credential)
    if session.pull_request_watches.filter(outcome=TIME_UP, ended_at__gt=now - dt.timedelta(days=1)).count() >= MAX_TIMES:
        raise WatchRefused(409, f"this conversation was already started {MAX_TIMES} times in a day at a time it set "
                                "itself. Say in your reply what is left, or set up a schedule for it")
    return _keep(PullRequestWatch(session=session, turn=turn, accountable=person, until=PullRequestWatch.TIME, repo="",
                                  number=0, created_at=now, expires_at=now + dt.timedelta(minutes=minutes)))


def _keep(watch: PullRequestWatch) -> PullRequestWatch:
    """Save it as its conversation's one live watch of what it waits for, in place of the one there is, whose end is
    then its `replaced`."""
    with transaction.atomic():
        Session.objects.select_for_update().get(pk=watch.session_id)
        live = PullRequestWatch.objects.filter(session=watch.session_id, ended_at__isnull=True)
        mine = live.filter(repo=watch.repo, number=watch.number).first()
        going = live.filter(outcome="")     # not those that are over and only kept
        if (mine is None or mine.outcome) and going.count() >= MAX_LIVE:
            raise WatchRefused(409, f"this conversation already waits for {MAX_LIVE} things")
        watch.replaced = mine.expires_at if mine is not None and not mine.outcome else None
        if mine is not None:
            watch.pk, watch.created_at = mine.pk, mine.created_at
            watch.save(force_update=True)
        else:
            watch.save(force_insert=True)
    return watch


def _named(repo: str) -> str:
    repo = (repo or "").strip().lower()
    if not _REPO.fullmatch(repo) or ".." in repo:
        raise WatchRefused(422, "name the repository as owner/name")
    return repo


def register_run(user, credential, *, repo: str, run_id: int, hours: int = 6,
                 now=None) -> tuple[PullRequestWatch | None, End | None]:
    """`register` for a workflow run. Raises WatchRefused."""
    now = now or timezone.now()
    turn, session, person = _may_wait(user, credential)
    repo = _named(repo)
    watch = PullRequestWatch(session=session, turn=turn, accountable=person, repo=repo, number=run_id,
                             until=PullRequestWatch.RUN, created_at=now, expires_at=now + dt.timedelta(hours=hours))
    try:
        end = _by_run(_get(_run_path(watch), fresh=True))
    except github_public.NotPublic:
        raise WatchRefused(422, "canopy can only see workflow runs in public repositories, and this is not one it can "
                                "see. Set a time instead: canopy wait time") from None
    except (github_public.Unread, *_NOT_ITS_SHAPE):
        end = None  # the clock reads it later, and the time limit holds whatever GitHub does
    else:
        _mark_read(f"run:{repo}#{run_id}", now)
    if end is not None:
        _end_live(session.pull_request_watches, repo, run_id, STOPPED)
        return None, end
    return _keep(watch), None


def register(user, credential, *, repo: str, number: int, until: str = PullRequestWatch.MERGED,
             workflow: str = "deploy-labs.yml", hours: int = 6, now=None) -> tuple[PullRequestWatch | None, End | None]:
    """Watch a pull request for the caller's conversation: `(watch, None)`, or `(None, how it stands)` when there is
    nothing left to wait for. One live watch per pull request and conversation: setting it again changes that one.
    Raises WatchRefused."""
    now = now or timezone.now()
    turn, session, person = _may_wait(user, credential)
    repo = _named(repo)
    deploys = until == PullRequestWatch.DEPLOYED
    if deploys and not _WORKFLOW.fullmatch(workflow or ""):
        raise WatchRefused(422, "name the deploy workflow by its file, as in deploy-labs.yml")
    watch = PullRequestWatch(session=session, turn=turn, accountable=person, repo=repo, number=number, until=until,
                             workflow=workflow if deploys else "", created_at=now,
                             expires_at=now + dt.timedelta(hours=hours))
    _spend(1, debt=False)
    try:
        page = github_public.pull_request(repo, number)
    except github_public.NotPublic:
        raise WatchRefused(422, "canopy can only see pull requests in public repositories, and this is not one it can "
                                "see. Wait for it in this turn instead: canopy wait") from None
    except github_public.Unread:
        page = None  # the clock reads it later, and the time limit holds whatever GitHub does
    if page is not None:
        watch.base = str((page.get("base") or {}).get("ref") or "")[:255]
        if (end := _by_page(watch, page)) is not None:
            _end_live(session.pull_request_watches, repo, number, STOPPED)
            return None, end
        _mark_read(f"page:{repo}#{number}", now)
        try:
            end = None if watch.merged_at else _checks(repo, number, watch.base, fresh=True)[0]
        except (github_public.Unread, *_NOT_ITS_SHAPE):
            pass  # the clock reads them as soon as it can, and never does a check stand in the way of a wait
        else:
            _mark_read(f"checks:{repo}#{number}", now)
        if end is not None:
            _end_live(session.pull_request_watches, repo, number, STOPPED)
            return None, end
    return _keep(watch), None


def stop(user, credential, *, repo: str, number: int) -> bool:
    """Take the caller's conversation's watch back. False when there was none."""
    _turn, session = _serving(user, credential)
    return _end_live(session.pull_request_watches, (repo or "").strip().lower(), number, STOPPED)


def seen(user, credential, *, repo: str, number: int, until: str, workflow: str = "") -> bool:
    """The caller's conversation has read that the pull request is merged, or that a deploy of it by `workflow` went well:
    take back what would only tell it that. A wait for the deploy outlives the merge, and one set for another person stays
    theirs: this turn does not go on with their work. False when there was none."""
    turn, session = _serving(user, credential)
    told = Q(until=PullRequestWatch.MERGED)
    if until == PullRequestWatch.DEPLOYED:
        told |= Q(until=PullRequestWatch.DEPLOYED, workflow=workflow)
    mine = session.pull_request_watches.filter(told, accountable=_accountable(turn, user))
    return _end_live(mine, (repo or "").strip().lower(), number, STOPPED)


def _end_live(watches, repo: str, number: int, outcome: str) -> bool:
    return bool(watches.filter(repo=repo, number=number, ended_at__isnull=True)
                .update(ended_at=timezone.now(), outcome=outcome))


# -- how it stands -----------------------------------------------------------------

def _merged(watch: PullRequestWatch, at: str | None) -> End | None:
    if watch.until == PullRequestWatch.MERGED:
        return End(MERGED)
    if watch.merged_at is None:
        watch.merged_at = parse_datetime(at or "") or timezone.now()
        if watch.pk:
            PullRequestWatch.objects.filter(pk=watch.pk).update(merged_at=watch.merged_at)
    return None


def _by_page(watch: PullRequestWatch, page: dict) -> End | None:
    if page.get("merged"):
        return _merged(watch, page.get("merged_at"))
    if page.get("state") == "closed":
        return End(CLOSED)
    if page.get("mergeable_state") == "dirty":
        return End(CONFLICT)
    return None


def _run_path(watch: PullRequestWatch) -> str:
    return f"/repos/{watch.repo}/actions/runs/{watch.number}"


def _by_run(run: dict) -> End | None:
    if run["status"] != "completed":
        return None
    return End(RUN_PASSED if run["conclusion"] in ("success", "neutral", "skipped") else RUN_FAILED)


def _by_events(watch: PullRequestWatch, rows: list, now) -> End | None:
    """From the repository's newest events, newest first."""
    mine = [e for e in rows if (e.get("issue") or {}).get("number") == watch.number]
    for e in mine:
        if e.get("event") == "merged":
            return _merged(watch, e.get("created_at"))
    if next((e["event"] for e in mine if e.get("event") in ("closed", "reopened")), "") == "closed":
        return End(CLOSED)
    last = next((e for e in mine if e.get("event") in _QUEUE_EVENTS), None)
    if last is None:
        return None
    queued = last["event"] == "added_to_merge_queue"
    if queued != watch.in_queue:
        watch.in_queue = queued
        PullRequestWatch.objects.filter(pk=watch.pk).update(in_queue=queued)
    if last["event"] in ("added_to_merge_queue", "auto_merge_enabled"):
        return None
    at = max(filter(None, (parse_datetime(last.get("created_at") or ""), watch.created_at)))
    if now - at >= QUEUE_GRACE:
        return End(LEFT_QUEUE)
    _mark_read(f"events:{watch.repo}", at + QUEUE_GRACE - dt.timedelta(seconds=EVENTS_EVERY_S))  # due when it is over
    return None


def _by_checks(runs: list, required: set) -> tuple[End | None, bool]:
    """(the end, when a check in `required` has failed; whether one is being run again, which may undo that).

    `runs` has every attempt, and the newest of each check counts. A second attempt lists a check only once those
    before it are done, so until then the old failure is still the newest. What shows it is a check that had run before
    and is running again, or has been run more often than the failed one and since it failed."""
    newest, times = {}, Counter()
    for run in sorted(runs, key=lambda r: (r.get("started_at") or "", r.get("id") or 0)):
        newest[_key(run)] = run
        times[_key(run)] += 1
        times[_key(run), _suite(run)] += 1
    failed = next((r for r in newest.values() if r.get("name") in required and r.get("conclusion") in _FAILED), None)
    if failed is None:
        return None, False
    suite = _suite(failed)
    for key, run in newest.items():
        if run.get("status") != "completed":
            again = times[key] > 1
        else:
            again = (_suite(run) == suite and times[key, suite] > times[_key(failed), suite]
                     and (run.get("started_at") or "") > (failed.get("completed_at") or ""))
        if again:
            return None, True
    return End(CHECK_FAILED, failed.get("html_url") or ""), False


def _key(run: dict) -> tuple:
    return run.get("name"), (run.get("app") or {}).get("id")


def _suite(run: dict):
    return (run.get("check_suite") or {}).get("id")


def _by_deploys(watch: PullRequestWatch, runs: list, now) -> End | None:
    """A deploy that began after the merge carries it. One asked for earlier may have begun later (deploys queue), and
    then its first job says when."""
    failed, waiting = None, False
    for run in sorted(runs, key=lambda r: r.get("id") or 0):
        done = run.get("status") == "completed"
        if (run.get("conclusion") in ("cancelled", "skipped") or (watch.base and run.get("head_branch") != watch.base)
                or (done and parse_datetime(run["updated_at"]) < watch.merged_at)):
            continue
        if not done:
            waiting = True
            continue
        if parse_datetime(run["created_at"]) < watch.merged_at:
            jobs = _get(f"/repos/{watch.repo}/actions/runs/{run['id']}/jobs").get("jobs") or []
            began = parse_datetime((jobs[0].get("started_at") if jobs else "") or "")
            if began is None or began < watch.merged_at:
                continue
        if run.get("conclusion") == "success":
            return End(DEPLOYED, run.get("html_url") or "")
        failed = End(DEPLOY_FAILED, run.get("html_url") or "")
    if waiting:
        return None
    if failed is not None:
        return failed
    return End(NO_DEPLOY) if now - max(watch.merged_at, watch.created_at) >= DEPLOY_GRACE else None


# -- the clock ---------------------------------------------------------------------

def tick(now=None) -> list[PullRequestWatch]:
    """End every watch whose wait is over. Returns those it ended."""
    now = now or timezone.now()
    live = list(PullRequestWatch.objects.filter(ended_at__isnull=True).select_related("session").order_by("pk"))
    ended = []

    def over(watch, end):
        live.remove(watch)
        try:
            if _end(watch.pk, end, now=now):
                ended.append(watch)
        except Exception:  # noqa: BLE001 — one conversation never stops the others; it stays live for the next tick
            logger.exception("could not end pull request watch %s", watch.pk)

    for watch in list(live):
        if watch.outcome and watch.session.status != Session.ARCHIVED:
            over(watch, None)
        elif watch.session.status == Session.ARCHIVED or watch.expires_at <= now:
            over(watch, End(SESSION_CLOSED if watch.session.status == Session.ARCHIVED
                            else TIME_UP if watch.until == PullRequestWatch.TIME else TIMED_OUT))
    live = [w for w in live if w.until != PullRequestWatch.TIME]
    for watches, read in _due(live, now):
        if not _may_read(now):
            break
        watches = [w for w in watches if w in live]
        try:
            for watch, end in read(watches) if watches else ():
                if end is not None:
                    over(watch, end)
        except github_public.Unread:
            continue
        except _NOT_ITS_SHAPE:
            logger.exception("could not make sense of what GitHub said")
    return ended


def _due(live: list, now) -> list:
    """`(watches, read)` for each read whose time has come, the most overdue first."""
    reads: dict[str, tuple[float, int, list, object]] = {}

    def add(key, every, watch, read):
        reads.setdefault(key, (every, YIELDS.get(key.partition(":")[0], 1), [], read))[2].append(watch)

    for watch in live:
        repo = watch.repo
        if watch.until == PullRequestWatch.RUN:
            add(f"run:{repo}#{watch.number}", RUN_EVERY_S, watch, _read_run)
            continue
        if watch.merged_at is not None:
            add(f"deploys:{repo}:{watch.workflow}", DEPLOYS_EVERY_S, watch,
                lambda ws: _read_deploys(ws, now))
            add(f"runs:{repo}", RUNS_EVERY_S, watch, lambda ws: _read_runs(ws, now))
            continue
        add(f"events:{repo}", EVENTS_EVERY_S, watch, lambda ws: _read_events(ws, now))
        if not watch.in_queue:  # there, what happens to it is an event
            pull = f"{repo}#{watch.number}"
            add(f"runs:{repo}", RUNS_EVERY_S, watch, lambda ws: _read_runs(ws, now))
            add(f"checks:{pull}", CHECKS_EVERY_S[cache.get(f"pr-watch:runs-of:{pull}")], watch, _read_checks)
            add(f"page:{pull}", PAGE_EVERY_S, watch, _read_page)
    late = []
    for key, (every, yields, watches, read) in reads.items():
        at = cache.get(f"pr-watch:read:{key}")
        overdue = (now.timestamp() - at) / every if at is not None else float("inf")
        if overdue >= 1:
            late.append((overdue / yields, key, watches, read))
    late.sort(key=lambda r: -r[0])

    def marked(key, read):
        def run(watches):
            _mark_read(key, now)  # also when it cannot be read: the next try waits its turn
            return read(watches)
        return run
    return [(watches, marked(key, read)) for _overdue, key, watches, read in late]


def _read_events(watches: list, now) -> list:
    rows = _get(f"/repos/{watches[0].repo}/issues/events", {"per_page": 100},
                keep=False)  # each event carries its whole pull request
    return [(w, _by_events(w, rows, now)) for w in watches]


def _read_runs(watches: list, now) -> Iterator[tuple[PullRequestWatch, End | None]]:
    """The repository's newest workflow runs: how those of each watched pull request's commit are doing, the checks of
    one that has a failed run, and the deploys that are among them. A failure that holds nothing is looked into once."""
    repo = watches[0].repo
    listed = _get(f"/repos/{repo}/actions/runs", {"per_page": 50}, keep=False)["workflow_runs"]
    waiting = [w for w in watches if w.merged_at is None]
    for number in {w.number for w in waiting}:
        pull, mine, base = f"{repo}#{number}", [], ""
        for run in listed:
            for of in run.get("pull_requests") or []:
                if of["number"] == number and of["head"]["sha"] == run["head_sha"]:  # its commit now, and the run's
                    mine.append(run)
                    base = of["base"]["ref"]
        doing = None if not mine else GOING if any(r.get("status") != "completed" for r in mine) else OVER
        cache.set(f"pr-watch:runs-of:{pull}", doing, 24 * 3600)
        seen = [key for r in mine if r.get("conclusion") in _FAILED
                if cache.get(key := f"pr-watch:looked:{pull}:{r['id']}:{r.get('run_attempt')}") is None]
        if not seen:
            continue
        _mark_read(f"checks:{pull}", now)
        end, again = _checks(repo, number, base)
        if end is None and not again:  # a wake that did not go through is tried again
            cache.set_many(dict.fromkeys(seen, True), 24 * 3600)
        yield from ((w, end) for w in waiting if w.number == number)
    for watch in watches:
        deploys = [r for r in listed if str(r.get("path") or "").endswith(f"/{watch.workflow}")]
        if watch.merged_at is not None and deploys:
            _mark_read(f"deploys:{repo}:{watch.workflow}", now)  # which would say the same
            yield watch, _by_deploys(watch, deploys, now)


def _read_run(watches: list) -> list:
    end = _by_run(_get(_run_path(watches[0])))
    return [(w, end) for w in watches]


def _read_checks(watches: list) -> list:
    end, _again = _checks(watches[0].repo, watches[0].number, next((w.base for w in watches if w.base), ""))
    return [(w, end) for w in watches]


def _read_page(watches: list) -> list:
    page = _get(f"/repos/{watches[0].repo}/pulls/{watches[0].number}")
    for watch in watches:
        if not watch.base:  # GitHub could not be read when it was set
            watch.base = str(page["base"]["ref"])[:255]
            PullRequestWatch.objects.filter(pk=watch.pk).update(base=watch.base)
    return [(w, _by_page(w, page)) for w in watches]


def _checks(repo: str, number: int, base: str, *, fresh: bool = False) -> tuple[End | None, bool]:
    """`_by_checks` for the pull request's commit as it is now."""
    runs = _get(f"/repos/{repo}/commits/refs/pull/{number}/head/check-runs", {"filter": "all", "per_page": 100},
                fresh=fresh).get("check_runs") or []
    if not base or not any(r.get("conclusion") in _FAILED for r in runs):
        return None, False
    return _by_checks(runs, _required(repo, base))


def _required(repo: str, base: str) -> set[str]:
    """The checks a pull request into `base` must pass: by the repository's rules, and by classic branch protection."""
    key = f"pr-watch:required:{repo}:{quote(base, safe='')}"
    if (known := cache.get(key)) is not None:
        return set(known)
    names, branch = set(), quote(base, safe="")
    for rule in _get(f"/repos/{repo}/rules/branches/{branch}", {"per_page": 100}):
        if rule.get("type") == "required_status_checks":
            names |= {c["context"] for c in rule["parameters"]["required_status_checks"]}
    if not names:
        protection = _get(f"/repos/{repo}/branches/{branch}").get("protection") or {}
        names |= set((protection.get("required_status_checks") or {}).get("contexts") or [])
    cache.set(key, sorted(names), REQUIRED_FOR_S)
    return names


def _read_deploys(watches: list, now) -> list:
    path = f"/repos/{watches[0].repo}/actions/workflows/{watches[0].workflow}/runs"
    runs = _get(path, {"per_page": 20}).get("workflow_runs") or []
    return [(w, _by_deploys(w, runs, now)) for w in watches]


def _mark_read(key: str, now) -> None:
    cache.set(f"pr-watch:read:{key}", now.timestamp(), 24 * 3600)


def _get(path: str, params: dict | None = None, *, fresh: bool = False, **kw):
    """`fresh`: for a watch being set. It takes from the clock what is there, and leaves it no debt: many set at once
    would stop the clock for all."""
    _spend(1, debt=not fresh)
    return github_public.get(path, params, fresh=fresh, **kw)


def _allowance(now) -> float:
    kept = cache.get(_ALLOWANCE)
    if kept is None:
        return BURST
    left, at = kept
    return min(BURST, left + max(0.0, now.timestamp() - at) * PER_HOUR / 3600)


def _may_read(now) -> bool:
    left = _allowance(now)
    cache.set(_ALLOWANCE, (left, now.timestamp()), 24 * 3600)
    return left >= 1


def _spend(n: int, *, debt: bool = True) -> None:
    left, at = cache.get(_ALLOWANCE) or (BURST, timezone.now().timestamp())
    cache.set(_ALLOWANCE, (left - n if debt else min(left, max(left - n, 0)), at), 24 * 3600)


# -- the wake ----------------------------------------------------------------------

_SAYS = {
    MERGED: "is merged.",
    CLOSED: "was closed without being merged.",
    CONFLICT: "conflicts with its base branch, so it cannot merge as it is.",
    LEFT_QUEUE: "is out of the merge queue and its auto-merge is off, unmerged: nothing will merge it now.",
    CHECK_FAILED: "failed a check it must pass, so it will not merge as it is.",
    DEPLOYED: "is merged, and a deploy that began after the merge finished.",
    DEPLOY_FAILED: "is merged, and the deploy that began after the merge failed.",
    NO_DEPLOY: "is merged, and no deploy has been started since.",
    RUN_PASSED: "is over, and it passed.",
    RUN_FAILED: "is over, and it did not pass.",
    TIMED_OUT: "is not settled as far as canopy could see, and the time you gave the wait is up.",
}


def message(watch: PullRequestWatch, end: End) -> str:
    if watch.until == PullRequestWatch.TIME:
        return ("Automatic message from canopy: the time you set here has come. Look first at what you were waiting for, "
                "then go on. Nobody has approved anything by this message. It comes once: set a time again if you still "
                "need one.")
    says, look = _says(watch, end)
    return (f"Automatic message from canopy: the wait you set here is over. {says}"
            f" Look for yourself first (`{look}`), then go on with what was waiting for it. Nobody has approved "
            "anything by this message. It comes once: set the wait again if you still need one.")


def _also(watch: PullRequestWatch, end: End) -> str:
    """What is added to a message that nobody has read yet."""
    if watch.until == PullRequestWatch.TIME:
        return "\n\nThe time you set here has come too."
    says, look = _says(watch, end)
    return f"\n\nAnother wait you set here is over too. {says} Look for yourself first (`{look}`)."


def _says(watch: PullRequestWatch, end: End) -> tuple[str, str]:
    """(how it ended, the command that shows it)."""
    look = f"canopy wait pr {watch.number} --repo {watch.repo} --merged --seconds 0"
    if watch.until == PullRequestWatch.RUN:
        look = f"canopy wait run {watch.number} --repo {watch.repo} --seconds 0"
    if watch.merged_at is not None:
        look = f"canopy wait deploy {watch.number} --repo {watch.repo} --workflow {watch.workflow} --seconds 0"
    return f"{link(watch)} {_SAYS[end.outcome]}" + (f" {end.link}" if end.link else ""), look


def _end(watch_id: int, end: End | None, *, now) -> bool:
    """End a live watch and start its conversation's next turn, together or not at all. `end` is None for one that was over
    before and is kept. False when it had ended, or is kept (`_must_wait`).

    The conversation's row is held throughout: a send into a closed conversation would open it again, so it must not
    close between the look and the send. It is locked before the watch, as in `_keep`."""
    with transaction.atomic():
        session = Session.objects.select_for_update(of=("self",)).filter(pull_request_watches=watch_id).first()
        watch = PullRequestWatch.objects.select_for_update().filter(pk=watch_id, ended_at__isnull=True).first()
        if watch is None or (end.outcome in (TIME_UP, TIMED_OUT) and watch.expires_at > now if end is not None
                             else not watch.outcome):   # moved meanwhile, or set again
            return False
        end = end or End(watch.outcome, watch.end_link)
        why = refusal(session, watch.accountable)
        watch.over_at = watch.over_at or now
        if why is None and _must_wait(session, watch, now):
            watch.outcome, watch.end_link = end.outcome, end.link[:500]
            watch.save(update_fields=["outcome", "end_link", "over_at"])
            return False
        watch.ended_at, watch.outcome = now, end.outcome
        if why is None:
            try:
                with transaction.atomic():
                    watch.woke = _join(session, watch, _also(watch, end)) or _send(
                        session, watch, message(watch, end) + mail_work.answer_on(session))
            except (ValueError, send_paths.NotInIt) as exc:  # the conversation takes nothing: trying again won't help
                why = str(exc)
            except Exception:
                # One that was kept may be past its limit at the first try.
                if now < watch.expires_at + (GIVE_UP_AFTER if watch.over_at == now else dt.timedelta(hours=MAX_HOURS)):
                    raise
                logger.exception("gave up waking conversation %s", session.pk)
                why = "canopy could not start the turn"
        elif session.status == Session.ARCHIVED:
            watch.outcome = SESSION_CLOSED
        watch.not_woken = ownership.one_line(why or "")
        watch.save(update_fields=["ended_at", "outcome", "over_at", "woke", "not_woken"])
    # A closed chat is nobody's surprise. Work asked for by email is: its person is told too (`attention_waits`).
    if why is not None and (watch.outcome != SESSION_CLOSED or mail_work.thread_of(session)):
        _record_not_woken(session, watch)
    return True


def _send(session: Session, watch: PullRequestWatch, text: str) -> Turn:
    _message, woke = send_paths.send_from(
        "canopy", session=session, user=watch.accountable, runner_requirements=(), chat_surface=False,
        initiator=who.system(via=VIA, accountable=watch.accountable), client_id=f"{VIA}-{watch.pk}", text=text)
    sent_to_fix.carry_on(watch.turn, woke)
    return woke


def _must_wait(session: Session, watch: PullRequestWatch, now) -> bool:
    """A message sent now would only wait behind a turn of this conversation, which may see the end of the wait itself.
    Asked as the claim will (`routing.blocking_turn`), so a turn that takes messages as it runs is given it. Not when a
    message that it can join waits there, nor for a parked session, which only a message brings back."""
    binding = getattr(session, "runner_binding", None)
    would_be = Turn(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, status=Turn.QUEUED,
                    origin_ref={"thread_key": (binding and binding.thread_key) or str(session.pk)},
                    **who.system(via=VIA, accountable=watch.accountable).fields())
    soon = watch.over_at + ABOUT_TO
    ahead = routing.blocking_turn(would_be)
    if ahead is not None and ahead.status in routing.EXECUTING:
        return now < watch.expires_at + KEPT_PAST or (ahead.claimed_at or watch.over_at) < soon
    if now >= soon:
        return False
    return (ahead is not None or SessionHandoff.objects.filter(session=session, settled_at__isnull=True).exists()
            or (_unread(session, watch) is None and _queued_ahead(would_be)))


def _queued_ahead(turn: Turn) -> bool:
    """A turn waits in the conversation of `turn`, or in the same Claude session from another one, as a mail on its
    thread's own record does (`shared_lane`)."""
    session, lane = turn.chat_session, shared_lane.key_of(turn)
    queued = (Turn.objects.filter(status=Turn.QUEUED, chat_session__agent=session.agent_id)
              .select_related("chat_session__runner_binding"))
    return any(t.chat_session_id == session.pk or shared_lane.key_of(t) == lane for t in queued)


def _unread(session: Session, watch: PullRequestWatch) -> Turn | None:
    """The message of another wait that no machine has taken yet and `watch` may join: for the same person, and sent to
    fix the same record, if any. Not one whose machine may still say that it was read (`riders.delivered_late`)."""
    waiting = Turn.objects.filter(chat_session=session, status=Turn.QUEUED, initiator_via=VIA,
                                  initiator_user=watch.accountable).order_by("created_at")
    for turn in waiting:
        set_in = set(PullRequestWatch.objects.filter(woke=turn).values_list("turn_id", flat=True)) | {watch.turn_id}
        one_errand = len(set_in) == 1 or not SentToFix.objects.filter(turn__in=[pk for pk in set_in if pk]).exists()
        late = riders.UNREPORTED in (turn.origin_ref or {})
        if one_errand and not late and not capped_before(turn):      # that one was read, and its run was cut off
            return turn
    return None


def _join(session: Session, watch: PullRequestWatch, text: str) -> Turn | None:
    """Add `text` to that message. None when there is none, or a machine has taken it since."""
    turn = _unread(session, watch)
    return turn if turn is not None and send.add_to_queued(turn, text) else None


def _record_not_woken(session: Session, watch: PullRequestWatch) -> None:
    """A wait nobody is told the end of is loud in the workspace's event log, as a refused trigger is."""
    try:
        events.record([{
            "source": "canopy_sessions.pr_watches", "kind": "pr_watch.not_woken", "level": "warn",
            "key": f"pr-watch:{watch.pk}",
            "summary": f"A conversation waiting for a pull request, a workflow run or a time was not started again: {watch.not_woken}"[:500],
            "payload": {"session_id": str(session.pk), "outcome": watch.outcome},
        }], workspace=session.workspace)
    except Exception:  # noqa: BLE001 — a log line must never undo the end of the wait
        logger.exception("could not record that conversation %s was not woken", session.pk)
