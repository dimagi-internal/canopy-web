"""Deterministic inbox trigger: read an agent's gmail and enqueue one email-origin
turn per NEW thread state. Runs in the runner loop — NO Ada, NO LLM judgment in the
hot path; "new email on a thread → a turn" is a fixed rule.

`gog gmail search --json` returns {threads: [{id (=thread_id), from, subject, date,
messageCount, labels}]}. Idempotency is keyed on (thread, messageCount) so each new
reply fires exactly one turn and re-polling the SAME state never double-fires. The
enqueued turn carries the thread_id, so execute_turn resolves it to the existing
session (continuity) or a fresh one.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

from . import inbox_rules

# UNREAD only — the "new email" signal. Critically NOT "all recent threads":
# every matched thread becomes a turn → a claude session, so an over-broad query
# is a cost bomb. Idempotency (thread+messageCount) means an unread thread fires
# exactly once until its state changes.
DEFAULT_QUERY = "in:inbox is:unread newer_than:14d"

#: A CloudWatch/SNS alarm notification subject: `ALARM: "<name>" in <region>`, and its
#: matching `OK: "<name>" in <region>`. The quoted alarm name is what pairs the two.
_ALARM_SUBJECT = re.compile(r'^\s*(ALARM|OK):\s*"([^"]+)"')

#: The prior state named by an `OK:` notification's body — the `X` in `X -> OK`.
#:
#: CloudWatch emails every alarm carrying `OKActions` the moment it is created, and the
#: subject is indistinguishable from a real recovery — same `OK: "<name>" in <region>`
#: shape, same SNS sender. Only the body separates them.
#:
#: So every monitoring change that adds an alerting alarm would otherwise dispatch a full
#: agent session on a non-event.
#:
#: Keying on `N/A -> OK` alone is not enough: creation has TWO spellings, and which one
#: you get is a timing accident. An alarm created while its evaluation window already has
#: datapoints evaluates immediately and says `N/A -> OK`; one created a few minutes ahead
#: of its data lands in `INSUFFICIENT_DATA` first and says `INSUFFICIENT_DATA -> OK` for
#: the very same non-event (an alarm that was never in ALARM, with plenty of headroom
#: against its threshold).
#:
#: Nothing in the body distinguishes that from a genuine metric-went-dark-and-came-back —
#: both carry a threshold-crossed reason. So do not try to detect *creation*. Detect what
#: this check is actually for, which is strictly checkable and cannot swallow a real
#: recovery: **an `OK:` is only work when it recovers from `ALARM`.**
#:
#: The apparent counterexample — ALARM -> INSUFFICIENT_DATA -> OK, where a real incident's
#: recovery reports `INSUFFICIENT_DATA -> OK` — never reaches this check: `_alarm_incident_is_owned`
#: coalesces that `OK:` into its `ALARM:` turn first. And if a runner restart lost that
#: memory, the `ALARM:` thread is still unread and enqueues on its own, which is the right owner.
_OK_PRIOR_STATE = re.compile(r"^\s*-?\s*State Change:\s*(\S+)\s*->\s*OK\s*$",
                             re.MULTILINE)


def alarm_key(thread: dict) -> tuple[str, str] | None:
    """``(state, alarm_name)`` for a CloudWatch alarm notification, else ``None``.

    Deliberately narrow on BOTH axes, because everything downstream of it suppresses a
    turn and a false positive here is a silently-dropped message:

    * the sender must be SNS — a human writing ``OK: "the deploy" in staging`` is not an
      alarm and must never be coalesced;
    * the subject must match the CloudWatch shape exactly.

    Anything unrecognised returns ``None``, which every caller treats as "enqueue
    normally". That is the fail-open direction.
    """
    if "sns.amazonaws.com" not in (thread.get("from") or "").lower():
        return None
    m = _ALARM_SUBJECT.match(thread.get("subject") or "")
    return (m.group(1).upper(), m.group(2)) if m else None


def _alarm_incident_is_owned(box: str, key: tuple[str, str], alarming: set[str],
                             now: float) -> bool:
    """Does a turn already own this alarm notification's incident?

    ``key`` is an `alarm_key()` result, so this is only ever asked about a genuine SNS
    CloudWatch notification — everything else short-circuits before here and enqueues
    normally. Returning True suppresses a turn, so every branch is written to fail toward
    enqueueing when it does not KNOW.
    """
    state, name = key
    last = _alarm_enqueued.get((box, name))
    if state == "OK":
        # The `ALARM:` is unread in this same batch OR the same alarm fired
        # recently enough that this is plainly its recovery.
        return name in alarming or (last is not None and now - last < OK_PAIRING_WINDOW_S)
    # A repeat `ALARM:` inside the window is the same incident re-notifying. The FIRST one
    # always enqueues — there is no entry to compare against until we have enqueued once.
    return last is not None and now - last < ALARM_REPEAT_WINDOW_S


#: A no-reply sender address. Kept for `is_automated`, which predates the table; the
#: decision in `check_inbox` is `inbox_rules.classify`'s.
_NOREPLY_ADDRESS = re.compile(
    r"(?:^|[<\s\"])(?:noreply|no-reply|donotreply|do-not-reply|mailer-daemon|postmaster)@",
    re.I)


def is_automated(headers: dict) -> bool:
    """Did a machine write this message? From its headers alone, and conservatively.

    RFC 3834 `Auto-Submitted` (anything but `no`), `Precedence: bulk|list|junk|auto_reply`,
    `X-Autoreply`, or a no-reply `From:`. These are the signals canopy's own
    `agent_email._automation_of` reads; the runner is the layer that can act on them before a
    session exists, where a Gmail filter cannot match headers at all.
    """
    auto_submitted = (headers.get("auto-submitted") or "").strip().lower()
    precedence = (headers.get("precedence") or "").strip().lower()
    x_autoreply = (headers.get("x-autoreply") or "").strip().lower()
    return bool(
        (auto_submitted and auto_submitted != "no")
        or precedence in {"bulk", "list", "junk", "auto_reply"}
        or (x_autoreply and x_autoreply != "no")
        or _NOREPLY_ADDRESS.search(headers.get("from") or "")
    )


class InboxError(Exception):
    pass


class GogFailed(InboxError, subprocess.SubprocessError):
    """gog ran and could not read the mailbox: Gmail did not answer, or refused the token. A program that failed, so
    `error_report.NOT_OURS` covers it; a mailbox that stays unreadable shows in the runner's `mailboxes_readable`."""


#: What gog says when Google will not take a stored sign-in, or there is none.
_REFUSED = re.compile(r"\bno auth\b|invalid_grant|expired or revoked|\berror 401\b|invalid credentials|"
                      r"\b(?:unauthorized|invalid|deleted|disabled)_client\b|gog not installed", re.I)


def sign_in_refused(errors: list) -> bool:
    """Whether a mailbox that failed under every client tried cannot be read for want of a sign-in. One
    failure of another kind (a lost network, a limit, a timeout) leaves it unknown: it may read again."""
    return all(_REFUSED.search(str(e)) for e in errors)


def search_threads(mailbox: str, gog_client: str, query: str = DEFAULT_QUERY,
                   max_threads: int = 15, *, runner=subprocess.run) -> list[dict]:
    try:
        r = runner(
            ["gog", "gmail", "search", "--account", mailbox, "--client", gog_client,
             query, "--max", str(max_threads), "--json"],
            capture_output=True, text=True, timeout=45,
        )
    except FileNotFoundError as exc:
        raise InboxError("gog not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise GogFailed("gog gmail search timed out") from exc
    if r.returncode != 0:
        raise GogFailed(r.stderr.strip() or "gog gmail search failed")
    try:
        return json.loads(r.stdout or "{}").get("threads", []) or []
    except ValueError as exc:
        raise InboxError(f"non-JSON from gog gmail search: {(r.stdout or '')[:150]!r}") from exc


class ThreadFacts(NamedTuple):
    """What one `gog gmail thread get` tells us about a thread's NEWEST message.

    Both fields fail OPEN — `newest_from=None` and `recovers_from_alarm=None` are the
    "we don't know" values, and every caller treats them as "enqueue normally".
    """

    #: The newest message's `From`, lowercased, or None if undeterminable.
    newest_from: str | None = None
    #: For an `OK:` body carrying a parseable `X -> OK` state change: whether `X` is
    #: `ALARM`, i.e. whether this is a real recovery. `None` means the body named no
    #: prior state we could read — the fail-open value (see `_OK_PRIOR_STATE`).
    #: Never a guess.
    recovers_from_alarm: bool | None = None
    #: The newest message's `From`, as written (case kept, for display).
    newest_from_header: str | None = None
    #: The newest message's `Authentication-Results` headers, verbatim and in
    #: order. Shipped UNJUDGED: which receiver's verdict counts is canopy's call
    #: (`apps/contacts/email_auth.py`), so the runner forwards evidence and
    #: never a grade.
    auth_results: tuple[str, ...] = ()
    #: Machine-generated per `is_automated`. `None` is "unknown" — fail open, enqueue.
    automated: bool | None = None
    #: The newest message's Gmail id: the message this turn is FOR. Goes into the
    #: turn's `origin_ref`, and from there into the caller envelope.
    message_id: str | None = None
    #: The inbound-email table's row for this thread (`inbox_rules`): the
    #: newest message's, unless an earlier UNREAD inbound message in the same thread would
    #: wake — then that one's, so a trailing auto-reply can never archive a person's
    #: unanswered mail. `None` is "unknown" — fail open, enqueue.
    verdict: "inbox_rules.Verdict | None" = None
    #: The newest message's `To` and `Cc` headers, verbatim. Who else is on the
    #: thread: canopy admits the members among them to the thread's session, and
    #: only when this same message's From is aligned (canopy decides that too).
    to_header: str = ""
    cc_header: str = ""
    #: For a Google Docs comment that TAGS the agent (the newest message woke it through
    #: `wanted/doc-interaction`): the Doc it is on, read off Google's own links
    #: (`inbox_rules.doc_comment_of`). canopy-web binds the turn to that one Doc only when
    #: this same message is DMARC-aligned for docs.google.com. None otherwise.
    doc_comment: dict | None = None


def _decoded_body(msg: dict) -> str:
    """The newest message's text body, or "" when it can't be decoded.

    `gog gmail thread get --json` hands back the raw Gmail payload, so the body is
    base64url in `payload.body.data` for a `text/plain` mail and in a part for a
    multipart one. Anything unexpected returns "" — which reads as "not a creation
    notice" and enqueues, the fail-open direction.
    """
    payload = msg.get("payload") or {}
    chunks = [payload] + list(payload.get("parts") or [])
    out = []
    for p in chunks:
        if (p.get("mimeType") or "").startswith("text/") or p is payload:
            data = (p.get("body") or {}).get("data")
            if not data:
                continue
            try:
                out.append(base64.urlsafe_b64decode(data + "==").decode("utf-8", "replace"))
            except (binascii.Error, ValueError):
                continue
    return "\n".join(out)


def thread_facts(mailbox: str, gog_client: str, thread_id: str, *,
                 runner=subprocess.run) -> ThreadFacts:
    """ONE `gog gmail thread get`, every fact the enqueue decision needs.

    This subprocess is the expensive call in this module, and it already returns the
    whole message — headers AND body. The alarm-creation check reads the body from this
    same fetch, so it costs no extra read: the read is already paid for, only the parse
    is new. Keep it that way — anything else the hot path needs from a thread belongs
    here, not in a second fetch.
    """
    try:
        r = runner(
            ["gog", "gmail", "thread", "get", thread_id, "--account", mailbox,
             "--client", gog_client, "--json"],
            capture_output=True, text=True, timeout=45,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ThreadFacts()
    if r.returncode != 0:
        return ThreadFacts()
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        return ThreadFacts()
    msgs = data.get("messages") or (data.get("thread") or {}).get("messages") or []
    if not msgs:
        return ThreadFacts()
    newest = msgs[-1]
    sender = None
    auth: list[str] = []
    first: dict[str, str] = {}
    for h in (newest.get("payload") or {}).get("headers") or []:
        name = h.get("name", "").lower()
        if name == "from" and sender is None:
            sender = h.get("value") or ""
        elif name == "authentication-results":
            auth.append(h.get("value") or "")
        first.setdefault(name, h.get("value") or "")
    m = _OK_PRIOR_STATE.search(_decoded_body(newest))
    verdict = thread_verdict(msgs, mailbox) if sender is not None else None
    return ThreadFacts(newest_from=sender.lower() if sender is not None else None,
                       recovers_from_alarm=(m.group(1).upper() == "ALARM") if m else None,
                       newest_from_header=sender,
                       auth_results=tuple(auth),
                       automated=is_automated(first) if sender is not None else None,
                       message_id=newest.get("id") or None,
                       verdict=verdict,
                       to_header=first.get("to", ""), cc_header=first.get("cc", ""),
                       doc_comment=_doc_comment(newest, mailbox, verdict))


def _doc_comment(newest: dict, mailbox: str, verdict) -> dict | None:
    """The Doc of a tagged comment, only when the NEWEST message is the one that woke the
    thread through the Docs row: an earlier message's verdict says nothing about this one."""
    if verdict is None or verdict.row != "wanted/doc-interaction":
        return None
    parsed = inbox_rules.message_from_gmail(newest, mailbox)
    if inbox_rules.classify(parsed).row != "wanted/doc-interaction":
        return None
    try:
        return inbox_rules.doc_comment_of(parsed)
    except Exception:  # noqa: BLE001 — a turn without ids is the read-mode turn it always was
        return None


def thread_verdict(msgs: list[dict], mailbox: str) -> "inbox_rules.Verdict":
    """The table row that decides this thread: its newest message's row, unless another
    UNREAD message from someone other than the agent lands in a wake row. Archiving acts on
    the whole thread, so it is only safe when nothing unread in it would wake."""
    box = mailbox.lower()
    newest = inbox_rules.classify(inbox_rules.message_from_gmail(msgs[-1], mailbox))
    if newest.bucket == inbox_rules.WAKE:
        return newest
    for msg in reversed(msgs[:-1]):
        if "UNREAD" not in (msg.get("labelIds") or ()):
            continue
        parsed = inbox_rules.message_from_gmail(msg, mailbox)
        if box and box in parsed.from_.lower():
            continue
        earlier = inbox_rules.classify(parsed)
        if earlier.bucket == inbox_rules.WAKE:
            return inbox_rules.Verdict(earlier.row, earlier.bucket,
                                       f"an earlier unread message: {earlier.evidence} "
                                       f"(the newest is {newest.row})")
    return newest


def archive_thread(mailbox: str, gog_client: str, thread_id: str, label: str, *,
                   runner=subprocess.run) -> str | None:
    """Archive, mark read and label a thread with its table row. Returns ``None`` on
    success, else the error — the caller then falls back to skipping it unread, so a
    missing label or a gog failure costs a stale unread
    thread, never a lost message."""
    try:
        r = runner(["gog", "gmail", "thread", "modify", thread_id, "--remove=INBOX,UNREAD",
                    f"--add={label}", "--account", mailbox, "--client", gog_client,
                    "--no-input"], capture_output=True, text=True, timeout=45)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return f"gog: {exc}"
    if r.returncode != 0:
        return (r.stderr or "").strip()[:200] or f"gog exited {r.returncode}"
    return None


def newest_sender(mailbox: str, gog_client: str, thread_id: str, *,
                  runner=subprocess.run) -> str | None:
    """Return the From value of a thread's NEWEST message, lowercased — or None if it
    can't be determined (gog missing/failed/timed-out, or an unparseable thread). None
    is the fail-open signal: the caller enqueues rather than risk dropping a real reply."""
    return thread_facts(mailbox, gog_client, thread_id, runner=runner).newest_from


#: Thread states this runner has already turned into a turn, as
#: ``{(mailbox, thread_id): messageCount}``. Process-local and deliberately not
#: persisted: the SERVER is the authority on idempotency (the enqueue is keyed on
#: ``email-<agent>-<thread>-<count>``), so losing this on restart costs one
#: redundant round of work, never a duplicate turn.
#:
#: It exists purely to stop paying for what we already know. `newest_sender()` is
#: a `gog gmail thread get` SUBPROCESS; without this it would run for every unread
#: thread on every poll — before the idempotency check — then POST an enqueue the
#: server dedupes anyway. With four unread threads sitting in two mailboxes that is
#: eight subprocess round-trips every five minutes, forever, all concluding
#: "already tracked".
_seen_state: dict[tuple[str, str], int] = {}

#: A re-fired `ALARM:` for the same alarm name inside this window is the SAME incident.
#:
#: CloudWatch re-evaluates a metric alarm roughly every 60s over a SLIDING window, so a
#: condition sitting near its threshold flips ALARM->OK->ALARM every few minutes for as
#: long as it lasts. Each flip is a fresh notification, and because Gmail threads by
#: subject they all land on ONE thread with a bumped `messageCount` — which is a new
#: idempotency key, so each one enqueued another turn.
#:
#: Without the window, one incident that flips to ALARM three times dispatches THREE turns
#: onto one thread, and the third has nothing left to find: the first already diagnosed
#: it, shipped the fix and closed the storm out.
#:
#: 15 minutes covers the observed re-fire spacing (~5 min) with margin. It is deliberately
#: NOT open-ended: a genuinely sustained incident re-notifies after the window, which is
#: the right behaviour — one look per quarter hour, not one per flip.
ALARM_REPEAT_WINDOW_S = 15 * 60

#: How long after an `ALARM:` its matching `OK:` is still that incident's recovery.
#:
#: Much longer than the repeat window, because the two are not the same judgment. An `OK:`
#: is never work ON ITS OWN — its `ALARM:` owns the incident, and the agent-side rule is
#: explicit that the `OK:` turn's whole job is to discover it should stand down. So the
#: only question is "did this alarm recently fire", and a generous answer is the safe one.
#:
#: "Is the `ALARM:` in THIS batch" holds only while both are unread in the same poll. An
#: `OK:` can land well after its `ALARM:` (24 minutes has happened), by which time the
#: `ALARM:` thread has been read and closed out — the batch is empty of it, the `OK:`
#: would enqueue a turn, and that session would spend its time reading the turn
#: procedure before stalling with nothing to do.
OK_PAIRING_WINDOW_S = 2 * 60 * 60

#: ``{(mailbox, alarm_name): wall-clock time we last ENQUEUED a turn for it}``. Written
#: only on a real enqueue, never when coalescing — so a flapping alarm is quiet for one
#: window and then genuinely re-notifies, rather than being suppressed forever by its own
#: repeats.
#:
#: PERSISTED, unlike `_seen_state` — and the difference is the whole point.
#: `_seen_state` is cheap to lose because *the server is the authority on idempotency*.
#: But the enqueue key is `email-<agent>-<thread>-<count>`: **nothing anywhere is keyed
#: on the alarm NAME**, so when this dict is lost, nothing else in the system knows the
#: incident already has an owner.
#:
#: And losing it is not a rare, random cost. The runner SELF-UPDATES, so restarts are
#: routine and scheduled, and the blast radius is every alarm storm in flight at that
#: moment: right after a restart the first poll would enqueue a suppressed `OK:` thread
#: as a fresh session whose entire job is to rediscover it should stand down, and when
#: its `messageCount` has bumped after the owner's last sweep the server key is novel,
#: so server-side dedup cannot help either.
#:
#: Loading stays fail-OPEN in every direction: a missing, unreadable, malformed or
#: partially-corrupt file yields an empty dict, i.e. the behaviour without persistence. Entries
#: older than the longest window are dropped on load, so the file is self-limiting and a
#: long downtime cannot resurrect stale ownership.
_alarm_enqueued: dict[tuple[str, str], float] = {}

#: Set once per process by the first `check_inbox` call that is given a path; `None` keeps
#: the dict purely in-memory, which is what every test and any embedding caller gets by
#: default.
_alarm_state_path: Path | None = None
_alarm_state_loaded = False

#: Entries this old cannot affect any decision — both windows have expired — so they are
#: dropped rather than written back forever.
_ALARM_STATE_TTL_S = max(OK_PAIRING_WINDOW_S, ALARM_REPEAT_WINDOW_S)


def _load_alarm_enqueued(path: Path, now: float) -> None:
    """Seed `_alarm_enqueued` from `path`, dropping expired entries.

    Every failure mode — no file, bad JSON, wrong shape, a non-numeric timestamp — leaves
    the dict as it was. Suppressing a turn requires an entry, so an empty dict enqueues,
    which is the safe direction.
    """
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(raw, list):
        return
    for row in raw:
        # Row-level tolerance: one corrupt entry must not discard the rest.
        if not isinstance(row, list) or len(row) != 3:
            continue
        box, name, ts = row
        if not isinstance(box, str) or not isinstance(name, str):
            continue
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            continue
        if now - ts >= _ALARM_STATE_TTL_S:
            continue
        _alarm_enqueued[(box, name)] = float(ts)


def _save_alarm_enqueued(path: Path, now: float) -> None:
    """Write `_alarm_enqueued` to `path`, expired entries omitted. Best-effort: a failed
    write costs at most the redundant turn this file exists to prevent, so it must never
    take the poll loop down."""
    rows = [[box, name, ts] for (box, name), ts in _alarm_enqueued.items()
            if now - ts < _ALARM_STATE_TTL_S]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows))
    except (OSError, ValueError):
        pass


def check_inbox(client, agent: str, *, mailbox: str, gog_client: str,
                query: str = DEFAULT_QUERY, max_threads: int = 15, runner=subprocess.run,
                sender_of=None, facts_of=None, discovered_by: str = "poll",
                clock=time.time, alarm_state_path=None) -> dict:
    """Enqueue an email-origin turn for each new thread state. Returns
    {"new": [thread_ids that became a NEW turn], "seen": [ids already tracked],
    "skipped": [ids whose newest message is the agent's own reply],
    "coalesced": [SNS alarm ids folded into an existing incident's turn — an `OK:`
    recovery, or an `ALARM:` re-firing inside ALARM_REPEAT_WINDOW_S],
    "archived": [ids whose table row (`inbox_rules`) is an archive row, now
    archived + marked read + labelled with it — no person is waiting, so no session],
    "automated": [archive-row ids whose labelled archive FAILED, left unread and skipped —
    the fallback; see "archive_errors"],
    "rows": {thread id: table row, for every thread this call classified},
    "archive_errors": {thread id: the gog error behind an "automated" fallback},
    "ok_without_alarm": [SNS `OK:` ids whose body recovers from something other than
    `ALARM` — an alarm announcing its own creation, or a merely-dark metric. A non-event,
    in its own bucket because there is no incident to fold it into]}
    — the split matters
    for logging: re-polling the same unread mail is idempotent server-side, so it must
    read as "nothing new", not as fresh work.

    The `skipped` guard closes a real bug: idempotency is keyed on (thread, messageCount),
    but the agent's OWN reply bumps the count to a value the watcher never registered
    (the thread was read by the time it replied). If anything later re-marks that thread
    unread WITHOUT a new inbound message (a human nudge, a Gmail label reshuffle), the
    watcher would see a fresh (thread, count) and fire a turn whose "trigger" is the
    agent's own last reply. So: if the newest message in a thread is from the agent
    itself, it has already had the last word — skip it. `facts_of(thread_id) ->
    ThreadFacts` is injectable for tests; it defaults to a live `thread_facts` lookup
    and fails open (unknown -> enqueue) so an unreadable thread never silently drops a
    real reply. `sender_of(thread_id) -> str|None` is the narrower legacy seam, kept
    because existing callers and tests inject it; supplying it opts out of every fact
    that needs the body, so a `sender_of`-injected call behaves exactly as before.

    `alarm_state_path` is where the alarm incident-ownership record (`_alarm_enqueued`)
    is persisted so an upgrade restart cannot re-dispatch an already-owned `OK:`.
    Read once per process and rewritten only when an alarm turn is actually enqueued.
    Omit it and the record stays purely in memory."""
    global _alarm_state_path, _alarm_state_loaded
    if alarm_state_path is not None and not _alarm_state_loaded:
        # Once per process: the file is the previous process's memory, not a cache to be
        # re-read on every poll (this process is the only writer while it lives).
        _alarm_state_path = Path(alarm_state_path)
        _alarm_state_loaded = True
        _load_alarm_enqueued(_alarm_state_path, clock())
    if facts_of is None:
        if sender_of is not None:
            def facts_of(tid: str) -> ThreadFacts:
                return ThreadFacts(newest_from=sender_of(tid))
        else:
            def facts_of(tid: str) -> ThreadFacts:
                return thread_facts(mailbox, gog_client, tid, runner=runner)
    threads = search_threads(mailbox, gog_client, query, max_threads, runner=runner)
    new: list[str] = []
    seen: list[str] = []
    skipped: list[str] = []
    coalesced: list[str] = []
    ok_without_alarm: list[str] = []
    automated: list[str] = []
    archived: list[str] = []
    rows: dict[str, str] = {}
    archive_errors: dict[str, str] = {}
    box = mailbox.lower()
    # ONE INCIDENT, ONE TURN. CloudWatch emits `ALARM:` and `OK:` as two Gmail threads
    # (the subjects differ), so without coalescing one alarm transition enqueues two turns — and the
    # `OK:` half can never produce a finding: its `ALARM:` already owns the incident, so
    # the second session's whole job is to discover it should stand down.
    #
    # Without it, the `OK:` halves burn a large share of all transcript events to
    # conclude "not mine".
    #
    # So an `OK:` whose alarm ALSO has an `ALARM:` thread in this batch is coalesced into
    # that turn. Deterministic and free — both threads are already in hand, so this costs
    # no extra subprocess and no LLM judgment, preserving this module's "fixed rule, no
    # judgment in the hot path" contract.
    alarming = {k[1] for k in (alarm_key(t) for t in threads) if k and k[0] == "ALARM"}
    for t in threads:
        tid = t.get("id")
        if not tid:
            continue
        count = t.get("messageCount", 1)
        # Already turned this exact thread state into a turn. Skip BEFORE the
        # `gog gmail thread get` subprocess and before the enqueue — both would
        # be no-ops, and the subprocess is the expensive one.
        if _seen_state.get((box, tid)) == count:
            seen.append(tid)
            continue
        # Coalesce BEFORE `sender_of`, which is a `gog gmail thread get` subprocess —
        # the same cost-ordering reason the idempotency check sits above.
        #
        # Two ways one incident can still reach us as several turns; both are closed by
        # remembering WHEN we last enqueued for an alarm name rather than only looking
        # inside the current batch:
        #
        #   * a re-fired `ALARM:` — the flip lands on the SAME Gmail thread with a bumped
        #     messageCount, which is a new idempotency key, so it enqueued again;
        #   * an `OK:` whose `ALARM:` was in an EARLIER batch — `alarming` is per-poll, so
        #     a recovery arriving after its `ALARM:` was read fell straight through it.
        key = alarm_key(t)
        if key and _alarm_incident_is_owned(box, key, alarming, clock()):
            coalesced.append(tid)
            # Remember it so the next poll doesn't re-evaluate the same state. NOTE:
            # `_seen_state` is process-local (see its docstring), so a runner restart
            # while this `OK:` is still unread can fire one turn for it. That is exactly
            # today's behaviour — strictly never worse — and closing it properly belongs
            # on the agent side: the `ALARM:` owner groups the storm by alarm name and
            # marks the whole storm read.
            _seen_state[(box, tid)] = count
            continue
        facts = facts_of(tid)
        # An `OK:` that recovers from something other than `ALARM` — an alarm announcing
        # its own creation (`N/A -> OK`, or `INSUFFICIENT_DATA -> OK` when it was created
        # ahead of its data), or a metric that was merely dark. None of those is an
        # incident: there was no ALARM to recover from. This is the one check that needs
        # the body, and it is deliberately placed AFTER the two cheap guards above and on
        # the SAME fetch as the sender — so it costs no subprocess this path was not
        # already paying for (see `thread_facts`). A real recovery says `ALARM -> OK` and
        # still fires; an unreadable body says None and still fires.
        if key and key[0] == "OK" and facts.recovers_from_alarm is False:
            ok_without_alarm.append(tid)
            _seen_state[(box, tid)] = count
            continue
        latest = facts.newest_from
        if latest and box in latest:
            skipped.append(tid)
            # Remember it, so a thread the agent already answered does not cost a
            # `thread get` on every poll for the next fourteen days.
            _seen_state[(box, tid)] = count
            continue
        # The inbound-email table: one row per message, wake or archive. An
        # archive row means nobody is waiting — a receipt, a bounce, an auto-reply, a Doc
        # FYI — and a session on such a message can only conclude exactly that.
        #
        # ARCHIVED, not merely skipped: a skipped thread stays unread in the inbox, so it
        # keeps taking one of the `max_threads` slots in `in:inbox is:unread newer_than:14d`
        # for two weeks. The label is the row's name, so the thread itself says which rule
        # moved it (`canopy email why <thread>` prints the evidence). If the archive fails,
        # fall back to the old skip — a stale unread thread, never a lost one.
        #
        # Alarms never reach here as archive (`wanted/cloudwatch-alarm` is a wake row), and
        # `key` guards it twice. `verdict is None` (unreadable) enqueues.
        verdict = facts.verdict
        if verdict is not None:
            rows[tid] = verdict.row
        if verdict is not None and verdict.bucket == inbox_rules.ARCHIVE and not key:
            err = archive_thread(mailbox, gog_client, tid, verdict.label, runner=runner)
            if err is None:
                archived.append(tid)
            else:
                automated.append(tid)
                archive_errors[tid] = err
            _seen_state[(box, tid)] = count
            continue
        if verdict is None and facts.automated and not key:
            # A `facts_of` seam that predates the table (tests, embedding callers).
            automated.append(tid)
            _seen_state[(box, tid)] = count
            continue
        subj = t.get("subject", "")
        # The turn is FOR whoever wrote the newest message — that is who the agent
        # is about to answer — and the headers below describe that same message.
        # Grading one message's verdict against another message's sender would
        # attribute a pass to the wrong person, so the two must come as a pair.
        frm = facts.newest_from_header or t.get("from", "")
        # `backend`/`mailbox` say which of the agent's mailboxes this thread is in — an
        # agent may have several, and a Gmail thread id means nothing without its account.
        origin_ref = {"thread_id": tid, "backend": "gmail", "mailbox": box, "from": frm,
                      "subject": subj, "discovered_by": discovered_by, "message_count": count}
        if facts.message_id:
            origin_ref["message_id"] = facts.message_id
        if verdict is not None:
            origin_ref["inbox_row"] = verdict.row
        # Who else the newest message was addressed to, as written: canopy parses
        # them and admits the members among them to the thread's session.
        if facts.to_header:
            origin_ref["to"] = facts.to_header
        if facts.cc_header:
            origin_ref["cc"] = facts.cc_header
        if facts.doc_comment:
            origin_ref["doc_comment"] = facts.doc_comment
        if facts.auth_results:
            origin_ref["headers"] = [{"name": "Authentication-Results", "value": v}
                                     for v in facts.auth_results]
        # Clean command only — the agent's namespaced /<slug>:turn command does everything (reads the
        # thread, triages under guardrails, marks it read). The runner hands the exact
        # thread it already resolved so the agent doesn't re-scan the inbox.
        res = client.enqueue_turn(
            agent, "email", f"email-{agent}-{tid}-{count}",
            # `discovered_by` is what makes the 300s timer an AUDITOR of the push
            # path: the server compares it against the mailbox's Gmail watch, and
            # a `poll`-discovered message on a mailbox with a live watch means
            # push is registered but not delivering.
            origin_ref=origin_ref,
            prompt=f"/{agent}:turn --thread {tid}",
        )
        _seen_state[(box, tid)] = count
        # Stamp the incident only on a real enqueue, so the window is measured from the
        # turn that owns it. Deliberately NOT refreshed when coalescing: a re-fire must
        # not extend its own suppression, or an alarm flapping for an hour would be
        # reported once and then silently held down for the whole hour.
        if key and key[0] == "ALARM":
            now = clock()
            _alarm_enqueued[(box, key[1])] = now
            # Persist immediately: the gap this closes is a restart, and a restart is not
            # something we get to flush before. Only on a real stamp, so a quiet poll
            # writes nothing.
            if _alarm_state_path is not None:
                _save_alarm_enqueued(_alarm_state_path, now)
        (new if (res or {}).get("_created") else seen).append(tid)
    return {"new": new, "seen": seen, "skipped": skipped, "coalesced": coalesced,
            "ok_without_alarm": ok_without_alarm, "automated": automated,
            "archived": archived, "rows": rows, "archive_errors": archive_errors}
