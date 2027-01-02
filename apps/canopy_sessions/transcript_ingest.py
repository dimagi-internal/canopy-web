"""Recording a session's transcript: the ordinal scheme and transcript
identity (a reused emdash name or task is a new session), persisting shipped
rows and backfills, the stream-desired flag, the next free index, and the
projection of the dev stub's ledger into Message rows.
"""
from __future__ import annotations

import datetime as _dt
import logging
import re
import uuid
from dataclasses import dataclass, field

from canopy_transcript import BLOCK_STRIDE, contract
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from apps.harness import provenance, runner_sync
from apps.harness import runner_requirements as rr
from apps.harness.models import Turn

from . import activity as session_activity
from . import attach, authorship, services, transcript_read
from . import lifecycle
from .models import DeletedTranscript, Message, RunnerBinding, Session
from .transcript_noise import checks_that_sent_back, is_reply_sent_back, is_system_noise, scrub_nul

logger = logging.getLogger(__name__)


def storage_content(content: dict, text: str) -> dict:
    """The row's `content` as STORED — the wire payload minus its `text` key.

    The wire and the row deliberately share one shape (the live frame's `block`,
    the backfill payload, and this column are the same dict), and that shape has
    to carry `text` because the client builds a message from the frame alone.
    Storage does not: `plaintext` is its own column, and nothing on the render
    path reads `content["text"]` — MessageItem and ToolCallPair both use
    `plaintext`.

    Keeping the copy would cost about a third of all stored transcript bytes,
    mostly tool result bodies duplicated verbatim. Only the redundant key is dropped: a
    `text` that somehow DIFFERS from plaintext is kept, and every other key
    (`id`, `name`, `input`, `tool_use_id`, `client_id`) is untouched.
    """
    if content.get("text") != text:
        return content
    return {k: v for k, v in content.items() if k != "text"}


# The transcript-ordinal scheme this build writes. Bumped whenever the mapping
# from a transcript record to a `turn_index` changes; see Session.ordinal_scheme.
ORDINAL_SCHEME = 1


def _ensure_current_ordinal_scheme(locked_session, offset: int = 0) -> int:
    """Drop rows written under a superseded ordinal scheme, so the incoming ones
    can't interleave with them.

    Two schemes in one session is not a cosmetic problem: `turn_index` is the
    sort order AND the paging cursor, so an old row at 500 and a new row for the
    same record at 32,000 would render the conversation shuffled, and
    `get_or_create` would never notice they are the same record.

    This is `reset` — the existing first-class action — fired automatically on
    the first write instead of waiting for someone to run it. Derived rows only;
    Turns and their ledger are never touched. Returns rows deleted.

    Scoped to the current epoch (`offset`), for the same reason
    `ensure_transcript_identity` is — and with a stronger justification, because
    the remedy this function relies on is not available across a transfer.
    "Drop and re-derive" is safe only while something can re-derive; the rows a
    transfer carried across were derived from a transcript on a box this server
    may never be able to reach again, so dropping them is final. The
    interleaving hazard does not reach across the boundary either: the offset
    guarantees every inherited row sorts below every new one whatever scheme
    composed their numbers, so epoch order dominates scheme and the render stays
    chronological. Two epochs in two schemes is therefore fine; two SCHEMES in
    ONE epoch is what this still prevents.
    """
    if locked_session.ordinal_scheme == ORDINAL_SCHEME:
        return 0
    deleted, _ = Message.objects.filter(
        session=locked_session, turn_index__gte=offset
    ).delete()
    locked_session.ordinal_scheme = ORDINAL_SCHEME
    locked_session.save(update_fields=["ordinal_scheme", "updated_at"])
    # The dropped rows are about to be re-shipped and folded again; recount from
    # what is left so they are not counted twice.
    session_activity.rebuild(locked_session)
    return deleted


def _open_epoch(binding, session) -> None:
    """Lift `binding.index_offset` past every row `session` already holds, so the
    next transcript's ordinals land ABOVE that history instead of on top of it.

    Rounded UP to a stride boundary past the high-water mark, so a stored index
    minus the offset still decomposes into (record, block). `+ BLOCK_STRIDE`
    rather than a bare ceiling leaves one clear stride of gap between the epochs —
    without it an offset landing exactly on the mark lets the new transcript's
    record 0 sit in the same stride as the old tail. A session with no rows keeps
    its offset. The transcript being left is remembered first
    (`_leave_transcript`). Caller holds the binding lock and saves the binding."""
    _leave_transcript(binding, session)
    high = Message.objects.filter(session=session).aggregate(m=Max("turn_index"))["m"]
    if high is not None:
        binding.index_offset = ((int(high) // BLOCK_STRIDE) + 2) * BLOCK_STRIDE


def _leave_transcript(binding, session) -> None:
    """Remember where the rows of the transcript `binding` is about to leave are held
    (`RunnerBinding.transcript_epochs`), so a return to it adds only what is new.

    A segment nothing landed in is dropped, so a binding that alternates between two
    quiet transcripts does not grow the record."""
    current = binding.transcript_id
    if not current:
        return
    epochs = dict(binding.transcript_epochs or {})
    held = epochs.pop(current, None) or {"segments": [[0, binding.index_offset]], "next": 0}
    segments = [list(s) for s in held["segments"]]
    # A record that does not end where the binding writes is not this transcript's
    # present: forgotten, and a return stores the transcript afresh.
    if segments[-1][1] == binding.index_offset:
        high = Message.objects.filter(
            session=session, turn_index__gte=binding.index_offset).aggregate(m=Max("turn_index"))["m"]
        if high is None:
            segments.pop()
            following = held["next"]
        else:
            following = max(int(high) - binding.index_offset + 1, held["next"])
        if segments:
            epochs[current] = {"segments": segments, "next": following}
    binding.transcript_epochs = epochs


def _return_to(binding, transcript_id: str) -> None:
    """Continue a transcript the session already holds rows of: only the ordinals past
    those go to the epoch just opened. No-op for one it never held."""
    held = (binding.transcript_epochs or {}).get(transcript_id)
    if held is None:
        return
    binding.transcript_epochs = {**binding.transcript_epochs, transcript_id: {
        **held, "segments": [*held["segments"], [held["next"], binding.index_offset]]}}
    logger.info("session %s came back to transcript %s: its first %s ordinals are already held",
                binding.session_id, transcript_id, held["next"])


def _segments(binding) -> list:
    """`[[first ordinal, offset], ...]` of the transcript `binding` is on, in order: one
    segment, the binding's own offset, unless the session came back to it."""
    if binding is None:
        return [[0, 0]]
    held = (binding.transcript_epochs or {}).get(binding.transcript_id) if binding.transcript_id else None
    return held["segments"] if held else [[0, int(binding.index_offset or 0)]]


def ensure_transcript_identity(session, transcript_id: str) -> int:
    """Keep two transcripts from sharing one session's ordinals when the transcript
    being shipped is not the one the held rows came from.

    The sibling of `_ensure_current_ordinal_scheme`, for the other way a session's
    `turn_index` space can be invalidated. `turn_index` is a PER-FILE ordinal, so
    rows from two files in one index space are not merely untidy: the
    first_index/last_index markers derived from the old file are nonsense against
    the new one, and a shorter successor sits entirely below the old high-water
    mark and is suppressed forever.

    A changed id opens a NEW EPOCH — exactly what `transfer_session` does — so the
    new transcript's rows land above the old ones and the old ones stay. Dropping them
    to re-derive would assume the runner re-ships the whole history; that holds
    only when the new file CONTAINS the old conversation, and nothing guarantees
    it (a credential failover can start a fresh claude conversation for the same
    session, leaving nothing to re-derive the earlier rows from). A changed id inside one
    session is the same conversation continuing in a new file (a failover,
    `/clear`, a box that could not resume), and its history is the session's.

    A session can also come BACK to a transcript it left (two conversations under one
    task, the runner naming now one, now the other). The runner then ships that whole
    file again, and the rows already held keep their place: only the new ones go to the
    new epoch (`RunnerBinding.transcript_epochs`).

    A reused emdash task NAME pointing this binding at a genuinely different
    conversation does not reach here: the forks catch it first and move the binding to a new Session, leaving the old
    one whole (`fork_if_name_reused` on the ship path, `fork_if_task_changed` on
    the report path).

    Dropping remains for the one case it is provably safe: a BLANK recorded id
    (a session that predates this field, or a binding a transfer or fork just
    reset). Those rows are of unknown provenance, the shipper sends the full
    history for exactly that reason, and the drop is scoped to the current epoch —
    at or above `binding.index_offset` — so history carried across a transfer is
    never touched.

    Blank incoming `transcript_id` (an old runner) is a no-op: it carries no claim
    about provenance. Returns rows deleted (0 when an epoch was opened instead).
    """
    if not transcript_id:
        return 0
    with transaction.atomic():
        # The BINDING is the only row that needs locking — it holds the flag that
        # makes this idempotent, so serializing on it is what stops two concurrent
        # ships both dropping. Binding before session: the order
        # `harness.replace_reported_sessions` and `record_transcript` use.
        binding = (
            RunnerBinding.objects.select_for_update().filter(session=session).first()
        )
        return _adopt_transcript(binding, session, transcript_id)


def _adopt_transcript(binding, session, transcript_id: str) -> int:
    """`ensure_transcript_identity`'s work, for a caller that already holds the
    binding lock (and not yet the session's). Updates `binding` in place, so the
    caller reads the epoch it may have opened."""
    if not transcript_id or binding is None or binding.transcript_id == transcript_id:
        return 0
    if binding.transcript_id:
        # Same session, new file: keep what is held and shift the new
        # transcript above it. The markers reported back to the runner are
        # scoped to the new epoch (apps/harness/api.py::get_session_streams),
        # so they read empty and the runner ships the new file from its start.
        _open_epoch(binding, session)
        binding.transcript_id = transcript_id
        _return_to(binding, transcript_id)
        binding.save(update_fields=["transcript_id", "index_offset", "transcript_epochs", "updated_at"])
        return 0
    # First sighting (blank) still drops: a session that predates this field
    # is exactly the state of rows of unknown provenance,
    # possibly a previous task's — and the shipper is sending the full history
    # for precisely that reason. Rebuilding once is cheap and self-healing.
    deleted, _ = Message.objects.filter(
        session=session, turn_index__gte=binding.index_offset
    ).delete()
    binding.transcript_id = transcript_id
    _return_to(binding, transcript_id)
    binding.save(update_fields=["transcript_id", "transcript_epochs", "updated_at"])
    # Recount activity from what survived (inherited history below the
    # offset), so the re-shipped rows are not counted twice. Session after
    # binding, the lock order every writer here uses.
    session_activity.rebuild(Session.objects.select_for_update().get(pk=session.pk))
    return deleted


#: Set on a session the runner report UN-ARCHIVED (harness.replace_reported_sessions)
#: and cleared by the first transcript ship that follows. Until then nothing says
#: whether the task was REOPENED or is a NEW task that reused a closed one's name.
REOPENED_KEY = "reopened_unconfirmed"
#: Set on a work session titled after its mail thread's subject
#: (`harness.session_sync._title_after_mail_thread`): a successor keeps that title
#: rather than the runner's task name.
MAIL_TITLE_KEY = "title_from_mail_thread"


def fork_if_name_reused(session, transcript_id: str):
    """The successor Session when a closed session's task NAME was reused by a
    different conversation; None when this ship belongs to `session` after all.

    The binding is keyed on the emdash task name, so a new task named like a
    closed one is matched to the closed one's binding, and the report revives it.
    `ensure_transcript_identity` would then drop the old conversation's rows and
    fill the session with the new one — inheriting everything ELSE the session
    carries too: its Slack thread, participants, turns (a new `slack` task would
    revive an old closed `slack` session, wipe its history, and post "carrying on
    in the agent's session" into a Slack thread that had been told it was closed).

    So a REVIVED session whose transcript then turns out to differ forks instead:
    the binding moves to a new Session and the old one goes back to archived with
    its rows and metadata intact. A revived session whose transcript matches was
    genuinely reopened, and carries on. Only revived sessions fork — a live
    session's transcript can change for ordinary reasons (`/clear`), and its Slack
    thread or chat should follow it. A blank recorded id (legacy, or a transfer
    that cleared it) is no evidence of a different conversation, so it does not
    fork either.
    """
    if not transcript_id or not (session.metadata or {}).get(REOPENED_KEY):
        return None
    with transaction.atomic():
        # Binding first, then session: the lock order replace_reported_sessions
        # and ensure_transcript_identity already use.
        binding = RunnerBinding.objects.select_for_update().filter(session=session).first()
        if binding is None:
            return None
        old = Session.objects.select_for_update().get(pk=session.pk)
        meta = dict(old.metadata or {})
        if not meta.pop(REOPENED_KEY, None):
            return None     # a concurrent ship already decided
        old.metadata = meta
        if not binding.transcript_id or binding.transcript_id == transcript_id:
            old.save(update_fields=["metadata", "updated_at"])
            return None
        return _move_binding_to_successor(old, binding, transcript_id=transcript_id)


def _move_binding_to_successor(old, binding, *, transcript_id: str = "", successor=None):
    """Re-point `binding` from `old` to a successor Session and archive `old` with
    its rows and metadata intact. The successor is `successor` when given (a
    session this binding was moved off earlier — see `fork_if_task_changed`),
    else a new Session. Caller holds the binding lock and `old`'s lock, in that
    order (the order every writer here uses), inside a transaction.

    The binding's derived state belongs to the conversation it was describing,
    so it is reset: the transcript identity (blank makes the runner ship the
    successor's whole history — see `ensure_transcript_identity`), the epoch
    offset, any dialog, the per-viewer flags (a viewer is attached to the OLD
    session's id, not the successor's) and when the box last interacted with it."""
    if successor is None:
        from .autotitle import names_nothing

        meta = old.metadata or {}
        new_meta = {services.TRANSCRIPT_SOURCED: True} if meta.get(services.TRANSCRIPT_SOURCED) else {}
        # The same mail thread carries on: it keeps the thread's name.
        from_mail = bool(meta.get(MAIL_TITLE_KEY) and old.title)
        if from_mail:
            new_meta[MAIL_TITLE_KEY] = True
        successor = Session.objects.create(
            agent=old.agent, project=old.project, workspace=old.workspace,
            origin=old.origin, ordinal_scheme=old.ordinal_scheme,
            title=(old.title if from_mail or names_nothing(binding.session_key)
                   else binding.session_key or old.title)[:200],
            metadata=new_meta,
            # The successor of the session whose task name was reused.
            **provenance.session_fields(parent={"session": old}, forked_from=str(old.pk)),
        )
    elif successor.status != Session.ACTIVE and successor.content_deleted_at is None:
        successor.status = Session.ACTIVE
        successor.save(update_fields=["status", "updated_at"])
    # The successor carries the same box conversation on, so it is held to what
    # `old` required (a new one took it at birth from its parent link,
    # `provenance.inherit_requirements`; a reused one is told here).
    services.add_runner_requirements(successor, rr.requirements_of_session(old))
    old.status = Session.ARCHIVED
    with lifecycle.acting(reason=f"its runner task now belongs to session {successor.pk}"):
        old.save(update_fields=["metadata", "status", "updated_at"])
    binding.session = successor
    binding.transcript_id = transcript_id
    binding.index_offset = 0
    binding.transcript_epochs = {}
    binding.transferred_at = binding.transferred_from = None
    binding.pending_question = None
    binding.pending_answer = None
    # When the box last touched the OLD conversation is not the successor's
    # activity: kept, it is what `last_activity_at` reads first, so a successor
    # created and worked in today sorted as days old (a cloud runner never
    # restamps it — a mail turn's work session dated to its laptop past).
    binding.last_interacted_at = None
    binding.stream_desired = False
    binding.backfill_requested = False
    binding.close_requested = False
    binding.save()
    return successor


#: Stamped on a session whose binding moved to another emdash task of the same
#: name: the task id it WAS for, so the record can be found again if that task
#: comes back to the front (two live namesakes in one project alternate in the
#: report, which keeps only the newest — see harness.replace_reported_sessions).
TASK_UID_KEY = "emdash_task_uid"


def fork_if_task_changed(binding, task_uid: str):
    """The Session `binding` now belongs to, when the emdash TASK behind its name
    changed; None when it is the same task (or either side makes no claim).

    The report-side sibling of `fork_if_name_reused`, keyed on the evidence that
    actually decides the question: emdash's task id (`RunnerBinding.task_uid`).
    A new task that reused a name gets its own session, the old record is
    archived with its rows intact, and `claude --resume` / `--continue` /
    `/clear` inside one task — same id — never fork. Called by the report loop
    while it holds the binding lock; takes the session lock itself.

    A blank on either side is no evidence and only FILLS the column (the first
    report after this deploys adopts whatever task is live, as the binding
    already assumed). If the reported task was this binding's before — it has a
    session archived under its id with no binding of its own — that session is
    re-bound instead of creating a third record.
    """
    if not task_uid:
        return None
    if not binding.task_uid:
        binding.task_uid = task_uid
        return None
    if binding.task_uid == task_uid:
        return None
    old = Session.objects.select_for_update().get(pk=binding.session_id)
    old.metadata = {**(old.metadata or {}), TASK_UID_KEY: binding.task_uid}
    old.metadata.pop(REOPENED_KEY, None)
    # `runner_binding__isnull` is a LEFT OUTER JOIN, and Postgres refuses to lock
    # the nullable side of one ("FOR UPDATE cannot be applied to the nullable side
    # of an outer join") — lock only the Session rows. SQLite ignores FOR UPDATE,
    # so the suite never saw this; every forking report 500'd in production.
    previous = (
        Session.objects.select_for_update(of=("self",))
        .filter(runner_binding__isnull=True, workspace=old.workspace,
                origin=old.origin, **{f"metadata__{TASK_UID_KEY}": task_uid})
        .order_by("-created_at").first()
    )
    binding.task_uid = task_uid
    return _move_binding_to_successor(old, binding, successor=previous)


def conforming_rows(session, rows) -> list[dict]:
    """The rows of `rows` that meet the transcript row contract
    (`canopy_transcript.contract.row_problems`), in order; each one that does not
    is logged and left out, never the batch around it.

    Per row, deliberately: a batch is one transaction, so a row that reached the
    insert malformed (an ordinal past the column, say) failed EVERY row with it,
    and the runner re-shipped the same batch forever. A row with an unknown role
    was always skipped; it is now also logged. The contract is the server's
    tolerant bar, so whatever a runner in the field ships today still passes."""
    out = []
    for row in rows:
        problems = contract.row_problems(row)
        if problems:
            logger.warning(
                "transcript row refused: session=%s index=%r role=%r: %s", session.pk,
                row.get("index") if isinstance(row, dict) else None,
                row.get("role") if isinstance(row, dict) else None, "; ".join(problems))
            continue
        out.append(row)
    return out


@dataclass(frozen=True)
class StoredRow:
    """One shipped row as the session holds it after `record_transcript`: the
    identity every client sees for it, live or reloaded."""

    #: The transcript ordinal it was shipped with (before the epoch shift).
    index: int
    #: Where the session keeps it — the ordinal shifted into its epoch.
    turn_index: int
    message_id: str
    role: str
    author: dict | None
    #: The send's nonce the row carries, "" when it was no web send.
    client_id: str
    #: Written by this call; False when the session already held it.
    fresh: bool
    #: A USER row no person typed (`transcript_read.is_automatic`).
    automatic: bool = False


@dataclass
class Recorded:
    """What `record_transcript` did: the session the rows went to (a reused task
    name moves them to a successor) and each ordinal-keyed row as stored."""

    session: Session
    rows: list[StoredRow] = field(default_factory=list)
    #: Rows written, ordinal-less ones (an old runner) included.
    created: int = 0
    #: The replies this batch showed a check had sent back: id -> what the live frame says of it (`_mark_sent_back`).
    sent_back: dict[str, dict] = field(default_factory=dict)


def refuses_ship(session, transcript_id: str = "") -> bool:
    """Must a ship into `session` under `transcript_id` be dropped? THE upload tombstone,
    read fresh (the caller's instance may predate the delete): the session's words were
    deleted, or this transcript belongs to a session whose words were. A new session row
    the deleted transcript landed in, holding nothing else, is emptied with it at once, so
    its tail and title stop showing that conversation too (`content_deletion.absorb`)."""
    deleted = (Session.objects.filter(pk=session.pk)
               .values_list("content_deleted_at", flat=True).first())
    if deleted is not None:
        return True
    if not transcript_id or not DeletedTranscript.objects.filter(transcript_id=transcript_id).exists():
        return False
    from . import content_deletion  # noqa: PLC0415 — cycle: content_deletion -> session_state -> transcript_read

    content_deletion.absorb(session)
    logger.info("dropped a ship of a deleted transcript into session %s", session.pk)
    return True


def persist_transcript_rows(session, rows, *, attribute: bool = True) -> int:
    """`record_transcript` for a caller that needs only how many rows it wrote."""
    return record_transcript(session, rows, attribute=attribute).created


def record_transcript(session, rows, *, transcript_id: str = "", epoch: int | None = None,
                      attribute: bool = True) -> Recorded:
    """THE durable write path for a runner session's transcript. rows:
    [{"index","role","text"[,"content"]}] chronological.

    `transcript_id` is the file these ordinals index (the Claude session id). A
    reused task name moves the binding to a successor session first
    (`fork_if_name_reused`); a changed id opens a new epoch above the rows held
    (`ensure_transcript_identity`). Both are decided here, under the same binding
    lock the write takes, so the epoch the rows land in is the one just decided.

    `epoch` places the rows at an explicit offset instead of the binding's — a
    confined turn's own transcript, which is never the session's binding
    (`harness.session_sync._turn_end_epoch`). Exactly one offset applies to a row.

    Returns every ordinal-keyed row of the batch the session now holds (written
    now or already held), so a caller fanning the batch out live publishes the
    stored identity — `turn_index` and id — never the raw ordinal.

    `attribute=False` (used only by `write_backfill`) skips the text-match
    half of server-side attribution below — see that half's docstring for
    why a full-history ship cannot use it safely. The vouched-marker path is
    unaffected either way: it names an exact turn id, so it carries no
    ordering risk.

    `index` is the transcript ordinal (`record * BLOCK_STRIDE + block` — see
    `canopy_transcript.compose_index`, imported above so this scheme has exactly
    one definition) — because the stream (forward) and
    backfill (older) both key on it, they produce the SAME rows by identity, so
    every re-ship (retry, overlap, catch-up) is a no-op.
    index < 0 (an old runner) falls back to sequential server-side assignment.
    Returns rows actually created.

    BULK, deliberately. This was one `get_or_create` per row — four round trips
    each (SELECT, SAVEPOINT, INSERT, RELEASE), measured at 805 queries for 200
    rows. On labs a 846-row backfill took ~14.6s end to end while the runner's
    whole share (reading and parsing a 6.5 MB transcript) was 29 ms; the rest was
    sequential round trips to RDS. Every durable path funnels through here — live
    stream, backfill, reset — so the cost was paid on all of them, and it scaled
    with session length, i.e. it was worst exactly where history matters most.
    Now: one existence probe plus batched inserts, regardless of row count.

    Ordinals are shifted by the binding's `index_offset` (or `epoch`) on the way
    in, so a transferred session's new box writes ABOVE the history it inherited
    instead of colliding with it. THE single place for that shift, read under the
    binding lock: live stream, backfill, reset and a confined turn's rows all come
    through here, and no caller shifts an ordinal itself. A transcript the session
    came back to has one offset per stretch of it (`_segments`). A given (transcript
    ordinal, epoch) maps to exactly one `turn_index`, so re-ships stay no-ops.

    **Server-side attribution, the primary path (canopy does not mark a chat
    send's prompt at claim; authorship.py).** A USER row
    with no vouched marker is matched to the EARLIEST of this session's
    claimed, unlinked chat-send turns whose `prompt` equals the row's text
    with ALL whitespace ignored (`_squash` — the laptop runner delivers a
    prompt via CDP `keyboard.insertText`, which drops newlines, so a
    multi-line send comes back with none; `.strip()` alone still needed the
    newline to survive) — lazily loaded and consumed within the batch via
    `_MatchPool` — one query, only when a row actually needs it, so a batch
    of entirely vouched or entirely unmatched rows costs nothing extra). No
    match leaves `author=None`, exactly the right answer for a line typed
    straight into emdash. The vouched-marker path (m3) is checked first and
    wins when present — it is a stronger claim (the transcript named a turn,
    and the turn's own initiator agrees) than a text match ever is.

    **Only the LIVE stream path attributes; a backfill never does**
    (`attribute=False`, above). `_MatchPool` orders candidates by
    `Turn.created_at`, which has no relation to when a transcript ROW
    happened — a backfill ships a session's full history in one shot, and
    neither `canopy_transcript.conversational_messages`/`row_payload` nor
    `write_backfill`'s own `messages` shape carries a per-row timestamp on
    the wire today. Without one, an old backfilled "yes" from last week could
    link to a turn created TODAY, and today's real "yes" would then miss it —
    a live-shipped row has no such gap (it ships as it happens, so ordering
    by claim time is sound). Revisit if the wire ever carries a row
    timestamp: the tighter fix is bounding candidates to
    `claimed_at <= row_ts + 2min` and `created_at >= row_ts - 7d`, not
    disabling the match outright.

    **`held` (which rows are already persisted) is computed BEFORE any
    matching, never after.** Computing it right before `bulk_create` would be too late:
    by then every row, including one whose index already exists (a re-ship:
    reconnect, catch-up, backfill overlap — routine, not an error), has already
    called `pool.claim`. A re-shipped row is dropped at `bulk_create` and is never
    going to consume a candidate, but would steal the match a genuinely NEW row in
    the same batch with the same (squashed) text needs, which then gets
    `author=None` or the wrong turn. Only an explicit ordinal (`index >= 0`)
    can already be held: a row with none always gets a FRESH one from
    `_next_index`, one past the session's high-water mark, so it can never
    collide — the precomputed set below only needs to check those."""
    if refuses_ship(session, transcript_id):
        return Recorded(session=session)
    if transcript_id:
        session = fork_if_name_reused(session, transcript_id) or session
    rows = conforming_rows(session, rows)
    with transaction.atomic():
        # Binding, then session: the lock order every writer here uses. The
        # binding lock is what makes the identity decision and the offset read
        # one step — a concurrent ship that opens an epoch waits for this write.
        binding = RunnerBinding.objects.select_for_update().filter(session=session).first()
        # Read again under the locks a delete takes (`content_deletion`): a ship that
        # raced it either finished first, and its rows went with the rest, or stops here.
        if (Session.objects.select_for_update().filter(pk=session.pk)
                .values_list("content_deleted_at", flat=True).first()) is not None:
            return Recorded(session=session)
        _adopt_transcript(binding, session, transcript_id)
        locked = Session.objects.select_for_update().get(pk=session.pk)
        if epoch is not None:
            offset = int(epoch)
            segments = [[0, offset]]
        else:
            offset = int(binding.index_offset or 0) if binding is not None else 0
            segments = _segments(binding)

        def placed(ordinal: int) -> int:
            """Where a shipped ordinal is kept: in the last segment that starts at or before it."""
            return ordinal + next(off for first, off in reversed(segments) if first <= ordinal)

        shipped: dict[int, int] = {}   # stored turn_index -> shipped ordinal
        # `is not None`, never a truthiness test: index 0 is a real ordinal (the
        # transcript's first record) and `x or -1` would read it as "no ordinal".
        if any(r.get("index") is not None and int(r["index"]) >= 0 for r in rows):
            _ensure_current_ordinal_scheme(locked, offset)
        held = set(
            Message.objects.filter(
                session=locked,
                turn_index__in=[
                    placed(int(r["index"])) for r in rows
                    if r.get("index") is not None and int(r["index"]) >= 0
                ],
            ).values_list("turn_index", flat=True)
        )
        next_index = None
        prepared: list[tuple[int, str, str, dict, dict | None, str | None, dict | None]] = []
        claimed: set[int] = set()
        checks: list[tuple[int, tuple[str, ...]]] = []  # where a check sent a reply back, and its codes
        from apps.harness import sensitivity

        # A sensitive conversation keeps which call and whether it failed, never
        # the result.
        withhold = sensitivity.seals(locked)
        # Which tool each call in this batch is, so a result whose call has not been
        # stored yet is still placed (a sensitive row keeps links only from the site's own).
        calls = sensitivity.calls_in(rows) if withhold else {}
        vouched = _vouched_markers(locked, rows)
        pool = _MatchPool(locked) if attribute else None
        for row in rows:
            role = row.get("role")
            if role not in transcript_read._BACKFILL_ROLES:
                continue
            text = str(row.get("text", ""))
            # A Claude transcript records harness output (task notifications,
            # system reminders, local command stdout) as `type: "user"`, so
            # without this the machine's event stream renders on the HUMAN's side
            # of the chat. Scoped to USER rows: the rule is about records
            # masquerading as human input, and assistant text that happens to
            # quote a marker is still the agent talking.
            #
            # The row is DROPPED, never renumbered — turn_index is the transcript
            # ordinal that the live stream, catch-up and backfill all key on, so
            # closing the gap would make one record arrive under two indices.
            index = row.get("index")
            index = -1 if index is None else int(index)
            if role == Message.USER and is_system_noise(text):
                # `isMeta` is what tells the hook's record from a person typing its first words.
                content = row.get("content")
                record = content.get("record") if isinstance(content, dict) else None
                if (index >= 0 and is_reply_sent_back(text)
                        and isinstance(record, dict) and record.get("meta") is True):
                    # Not in a sensitive conversation: a code says something about the words.
                    checks.append((placed(index), () if withhold else checks_that_sent_back(text)))
                continue
            if index < 0:
                if next_index is None:
                    next_index = _next_index(locked)
                index, next_index = next_index, next_index + 1
            else:
                # Only ordinal-keyed rows shift. The `index < 0` leg above already
                # assigns an ABSOLUTE index off the session's own high-water mark,
                # so offsetting it too would double-count.
                shipped[placed(index)] = index
                index = placed(index)
                if index > contract.ORDINAL_MAX:
                    # In range as shipped, past the column once shifted: one such
                    # row would fail the whole insert, so it alone is dropped.
                    logger.warning("transcript row refused: session=%s index=%s shifted past "
                                   "ORDINAL_MAX", locked.pk, index)
                    continue
            # Retention purged everything below the floor. A re-ship of that
            # history (backfill, reset) must not write it back.
            if index < locked.retention_floor_index:
                continue
            # First occurrence wins, like `get_or_create` would:
            # a repeat within ONE payload finds the row its predecessor wrote. A bulk insert has no such ordering, and the pair would
            # violate the unique constraint, so the dedupe has to be explicit.
            if index in claimed:
                continue
            claimed.add(index)
            content = row.get("content")
            if not isinstance(content, dict):
                content = {}
            # canopy's own mark (`_mark_sent_back`), never a runner's to give.
            content = {k: v for k, v in content.items() if k not in ("sent_back", "sent_back_by")}
            author = turn_hex = None
            client_id = ""
            if role == Message.USER:
                # The marker canopy prepended at claim (authorship.py). Stripped
                # here, the single funnel for live stream, backfill and reset, so
                # every path gets the same text and the same author.
                author, bare, turn_hex = authorship.parse(text)
                if author is not None and vouched.get(turn_hex, ())[:2] == _marker_identity(author):
                    text = bare
                    client_id = vouched[turn_hex][2]
                    if isinstance(content.get("text"), str):
                        content = {**content, "text": authorship.parse(content["text"])[1]}
                else:
                    # Unmarked, or a marker nobody can vouch for: anyone who can
                    # type into the transcript can write the syntax, so a line
                    # naming a turn that is not this session's, or a person who
                    # did not send that turn, stays exactly what it was typed as.
                    author = turn_hex = None
                    # A row whose index is already `held` will be dropped at
                    # bulk_create below (it's a re-ship) — never spend a
                    # match candidate on it.
                    if pool is not None and index not in held:
                        matched = pool.claim(text)
                        if matched is not None:
                            matched_author = authorship.author_of(matched)
                            # Canopy's own line has no author, but it is still that
                            # turn's line: linked, so it stops reading as queued.
                            if matched_author is not None or authorship.is_canopys(matched):
                                author, turn_hex = matched_author, matched.pk.hex
                                client_id = _sent_client_id(matched.origin_ref)
                                # The author says who sent it, so the runner's own
                                # line saying so is not shown as their words. Kept on
                                # an unmatched row, where nothing else names a sender.
                                text = authorship.as_shown(text)
                                if isinstance(content.get("text"), str):
                                    content = {**content, "text": authorship.as_shown(content["text"])}
            # Postgres rejects NUL in text/jsonb, and the batch is ONE
            # transaction — an unscrubbed byte from a binary tool result 500s
            # every other row with it. See transcript_noise.scrub_nul.
            sealed = None
            if withhold:
                # The columns record that something was said (a tool call's name,
                # an id); the words are sealed for the conversation's own people,
                # and a tool's result is not kept at all (`sensitivity.seal`).
                sealed_text = scrub_nul(text)
                text, content, sealed = sensitivity.seal(
                    locked, index, role, sealed_text, storage_content(scrub_nul(content), sealed_text),
                    calls=calls)
            text = scrub_nul(text)
            content = storage_content(scrub_nul(content), text)
            # The send's nonce, as the row the send wrote carried it: the sender's
            # browser knows its own line by it. In a private conversation it is the
            # only way — the words are sealed and the transcript's ordinal is not
            # the one the browser guessed — so without it a person's own first
            # message came back as "locked" (`useSealedConversation`).
            if client_id:
                content = {**content, "client_id": client_id}
            prepared.append((index, role, text, content, author, turn_hex, sealed))
        # `held` was computed above, before matching — reused here, not
        # re-queried.
        fresh = [
            Message(session=locked, turn_index=i, role=r, plaintext=t, content=c,
                    author=a, source_turn_id=uuid.UUID(h) if h else None, sealed=sealed)
            for (i, r, t, c, a, h, sealed) in prepared
            if i not in held
        ]
        # What the session DID (activity.py). Context (cwd / gitBranch) is a set
        # union, so every shipped row may contribute it, re-ships included; the
        # counted signals come from `fresh` only, which is what keeps a re-ship
        # from double-counting. Saved even when nothing is fresh: a re-ship from a
        # newer runner is how a session ingested before this learns its context.
        act = session_activity.Activity(locked.activity)
        for row in rows:
            act.context(row.get("cwd"), row.get("git_branch"))
        session_activity.fold_rows(act, ((m.role, m.plaintext, m.content) for m in fresh))
        session_activity.store(locked, act)
        if fresh:
            # `ignore_conflicts` is belt-and-braces on top of the row lock above
            # (which already serializes writers for THIS session), so a racing
            # writer costs a skipped row rather than a failed batch.
            Message.objects.bulk_create(fresh, batch_size=500, ignore_conflicts=True)
            said = [m.turn_index for m in fresh if m.role == Message.USER]
            if transcript_read.mark_typed(locked, said):
                from . import person_wrote  # noqa: PLC0415 — cycle: person_wrote -> staleness -> this module's readers

                person_wrote.typed_in_the_terminal(locked, said)
        sent_back = _mark_sent_back(locked, checks)
        new_indices = {m.turn_index for m in fresh}
        stored = [
            StoredRow(index=shipped[ti], turn_index=ti, message_id=str(pk), role=role,
                      author=author, client_id=_client_id_of(content), fresh=ti in new_indices,
                      automatic=role == Message.USER and not typed)
            for pk, ti, role, author, content, typed in Message.objects.filter(
                session=locked, turn_index__in=[p[0] for p in prepared if p[0] in shipped],
            ).order_by("turn_index").values_list("pk", "turn_index", "role", "author", "content", "typed")
        ]
        return Recorded(session=locked, rows=stored, created=len(fresh), sent_back=sent_back)


def _mark_sent_back(session, checks: list[tuple[int, tuple[str, ...]]]) -> dict[str, dict]:
    """Mark the reply each of `checks` (its place in the transcript, its codes) sent back, and return
    the ones whose mark changed: id -> `{"check": the first check's place, "by": the codes, if any}`.

    The agent writes that reply again, so the same report stands twice; the check's own
    record, which says why, is harness output and is not stored. `content["sent_back"]` keeps
    the check's place on the reply, and the chat folds it once the corrected one follows
    (canopy-ui `sentBack.ts`). `content["sent_back_by"]` says which checks they were, by place:
    `{"192": ["open-pr"]}`, without those that gave no code. Only a reply directly before the
    check. A check can arrive before its reply does (the history is shipped later): the chat
    ignores a mark with a row between, and the check's next ship moves it here, codes and all."""
    marked = {}
    for at, codes in checks:
        rows = Message.objects.filter(session=session, role=Message.ASSISTANT)
        row = Message.objects.filter(session=session, turn_index__lt=at).order_by("-turn_index").first()
        here = Q(content__sent_back=at) | Q(content__sent_back_by__has_key=str(at))
        for stale in rows.filter(here).exclude(pk=row.pk if row else None):
            stale.content = _without_check(stale.content, at)
            stale.save(update_fields=["content"])
        if row is None or row.role != Message.ASSISTANT:
            continue
        content = row.content if isinstance(row.content, dict) else {}
        if content.get("api_error"):
            continue
        # Two hooks can send one reply back: the first one's place stands, and both are named.
        held = content.get("sent_back")
        mark = {"check": min(held, at) if isinstance(held, int) else at}
        by = {**(content.get("sent_back_by") or {}), **({str(at): list(codes)} if codes else {})}
        if by:
            mark["by"] = by
        changed = {**content, "sent_back": mark["check"], **({"sent_back_by": by} if by else {})}
        if changed == content:
            continue
        row.content = changed
        row.save(update_fields=["content"])
        marked[str(row.pk)] = mark
    return marked


def _without_check(content: dict, at: int) -> dict:
    """A reply's `content` once the check at `at` turns out to be about another reply."""
    by = {k: v for k, v in (content.get("sent_back_by") or {}).items() if k != str(at)}
    out = {k: v for k, v in content.items() if k not in ("sent_back", "sent_back_by")}
    first = min(map(int, by), default=None) if content.get("sent_back") == at else content.get("sent_back")
    return {**out, **({} if first is None else {"sent_back": first}), **({"sent_back_by": by} if by else {})}


def _client_id_of(content) -> str:
    value = content.get("client_id") if isinstance(content, dict) else None
    return value if isinstance(value, str) else ""


def _marker_identity(author: dict) -> tuple[int | None, int | None]:
    return author.get("user_id"), author.get("contact_id")


def _vouched_markers(session, rows) -> dict[str, tuple[int | None, int | None, str]]:
    """turn hex -> (initiator_user_id, initiator_contact_id, client_id), for every
    turn a user row's marker names that really is one of THIS session's turns. One
    query for the whole batch, whatever its size.

    The live frame (`stream_map`) is deliberately not checked the same way — it
    has no cheap query, and the durable row written here is what every reload
    shows."""
    hexes = set()
    for row in rows:
        if row.get("role") != Message.USER:
            continue
        _author, _bare, turn_hex = authorship.parse(str(row.get("text", "")))
        if turn_hex:
            hexes.add(turn_hex)
    if not hexes:
        return {}
    found = Turn.objects.filter(
        chat_session=session, pk__in=[uuid.UUID(h) for h in hexes],
    ).values_list("pk", "initiator_user_id", "initiator_contact_id", "origin_ref")
    return {pk.hex: (uid, cid, _sent_client_id(ref)) for pk, uid, cid, ref in found}


def _sent_client_id(origin_ref) -> str:
    """The send's client nonce, as its turn keeps it (`send._enqueue_chat_turn`)."""
    value = origin_ref.get("client_id") if isinstance(origin_ref, dict) else None
    return value if isinstance(value, str) else ""


def _squash(text: str) -> str:
    """Whitespace-blind comparison key. The laptop runner delivers a prompt via
    CDP `keyboard.insertText` into emdash's Claude Code TUI, which DROPS
    newlines — a two-line send ("line one\nline two") comes back in the
    transcript as "line oneline two", so a plain `.strip()` equality (which
    still requires the newline to survive) missed every multi-line message.
    Squashing ALL whitespace out of both sides makes the match blind to
    exactly the characters the delivery path is known to mangle, at the cost
    of conflating "a b" and "ab" — accepted, because `_MatchPool.claim` still
    resolves that ambiguity the same way as an exact duplicate: earliest
    unlinked candidate, consumed in send order.

    Also blind to the fullwidth `＠` (U+FF20): a runner types a confined turn's
    prompt with every `@` that could be a file mention turned into one
    (canopy_runner `caller.neutralise_mentions`), so the transcript's line has it
    where the person's send has `@`."""
    return re.sub(r"\s+", "", text or "").replace("\uff20", "@")


class _MatchPool:
    """Server-side attribution's candidate pool for ONE `persist_transcript_rows`
    call — the earliest of this session's claimed, unlinked chat-send turns,
    each matched against a row's text at most once.

    Lazily loaded on the FIRST `claim()` call, never in `__init__`: a batch
    that is entirely vouched-marker or entirely genuinely-unattributable rows
    (the common cases) must cost nothing beyond that check, and a batch with
    no user rows at all must issue no query — matching a `_vouched_markers`'s
    own "only when the batch has user rows" rule. One query however many rows
    need it, because every `claim()` after the first is served from the same
    in-memory list.

    `claim()` removes a match from the pool — "consumed within the batch" —
    so two identical-text rows in one batch map to two different turns, in
    the order they appear, exactly like two identical replies from two
    different people ("yes", "yes") should. The same consumption order is
    what resolves the ambiguity `_squash` introduces (a turn "a b" and a turn
    "ab" now compare equal): whichever of the two is earliest and still
    unlinked wins, which is the best any text-only match can do — the marker
    path (m3, checked first and always preferred) is the exact answer for
    when that is not good enough."""

    def __init__(self, session):
        self._session = session
        self._loaded = False
        self._candidates: list[Turn] = []

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        cutoff = timezone.now() - _dt.timedelta(days=7)
        already_linked = Message.objects.filter(
            session=self._session, source_turn_id__isnull=False
        ).values("source_turn_id")
        turns = (
            Turn.objects.filter(
                chat_session=self._session, claimed_at__isnull=False, created_at__gte=cutoff,
            )
            .exclude(pk__in=already_linked)
            .select_related("initiator_user", "initiator_contact")
            .order_by("created_at")
        )
        self._candidates = [t for t in turns if authorship.is_chat_send(t)]

    def claim(self, text: str) -> Turn | None:
        """The earliest remaining candidate whose prompt matches `text` with
        ALL whitespace ignored (see `_squash`) — or None. Removes it from the
        pool."""
        self._load()
        target = _squash(authorship.as_sent(text))
        for i, turn in enumerate(self._candidates):
            if _squash(turn.prompt or "") == target:
                return self._candidates.pop(i)
        return None


def write_backfill(session, messages, *, transcript_id: str = "") -> int:
    """Write a runner's shipped full transcript as Message rows. Ordinal-keyed
    payloads (a current runner) upsert-fill: they add the older rows the live
    stream never saw and skip anything already persisted. A legacy payload (no
    ordinals) keeps the old write-once contract — sequential, and only into an
    empty session. messages: [{"role","text"[,"index"]}] chronological.

    `attribute=False`: a backfill ships a session's full history in one shot
    with no per-row timestamp, so server-side attribution's "earliest claimed
    turn" match (`persist_transcript_rows`) has no way to tell an old row from
    a new one — see that function's docstring. The vouched-marker path still
    runs (it names an exact turn id, not a guess), so a legacy marked row
    backfilled from before this change is still attributed correctly."""
    ordinal = any(int(m.get("index", -1)) >= 0 for m in messages)
    if not ordinal and Message.objects.filter(session=session).exists():
        return 0
    # An ordinal-less payload is numbered from the floor up, so it would write
    # purged history back above the floor. Refuse it for a purged session.
    if not ordinal and session.content_purged_at is not None:
        return 0
    return record_transcript(session, messages, transcript_id=transcript_id, attribute=False).created


def _set_stream_desired(session, desired: bool) -> bool:
    """Flip the bound binding's stream_desired and, on a real change, signal the
    bound runner over its control channel. Returns the resulting desired state
    (False when the session has no binding to stream)."""
    from apps.canopy_sessions.models import RunnerBinding

    binding = RunnerBinding.objects.filter(session=session).first()
    if binding is None:
        return False
    if binding.stream_desired != desired:
        binding.stream_desired = desired
        with transaction.atomic():
            binding.save(update_fields=["stream_desired", "updated_at"])
            runner_sync.bump(binding.runner_id)
    if binding.runner_id:
        from apps.realtime import groups
        groups.publish(groups.runner_group(binding.runner_id), {
            "type": "runner.stream",
            "session_id": str(session.id),
            "session_key": binding.session_key,
            "desired": desired,
        })
    return desired


def seed_stream_desired(binding) -> None:
    """A viewer who arrived BEFORE the session had a runner binding still gets streamed to.

    `attach_session` marks a binding `stream_desired` only on the 0->1 viewer
    edge, and only if a binding exists at that moment. A brand-new chat has
    none yet: the embedded widget sends the first message, opens its socket and
    attaches within a second, while the runner binds the session a moment
    later when it claims the turn. The edge had already fired into nothing, the
    new binding started at False, and `post_session_stream` then persisted every
    event and pushed none — the viewer saw "Thinking…" and never their own
    words or the reply.

    So whoever creates or refreshes a binding calls this after saving it: if
    someone is watching and the binding does not know, it is told — and the
    runner with it, on commit, since the caller is usually inside an atomic
    block. A no-op otherwise, which makes it safe on every save.
    """
    from django.db import transaction

    from . import attach

    if binding.stream_desired or attach.count(binding.session_id) <= 0:
        return
    session = binding.session
    transaction.on_commit(lambda: _set_stream_desired(session, True))


def stream_desired(session) -> bool:
    """Whether the session's runner is currently asked to stream it — a READ, for
    a viewer who may not pull from that box (`access.may_pull`), so it changes
    nothing and signals no one."""
    b = RunnerBinding.objects.filter(session=session).only("stream_desired").first()
    return bool(b and b.stream_desired)


def attach_session(session) -> bool:
    """A viewer attached. On the 0->1 edge, mark streaming desired + signal the runner."""
    n = attach.attach(session.id)
    if n == 1:
        return _set_stream_desired(session, True)
    from apps.canopy_sessions.models import RunnerBinding
    b = RunnerBinding.objects.filter(session=session).first()
    return bool(b and b.stream_desired)


def detach_session(session) -> bool:
    """A viewer detached. On the 1->0 edge, stop streaming + signal the runner."""
    n = attach.detach(session.id)
    if n == 0:
        return _set_stream_desired(session, False)
    from apps.canopy_sessions.models import RunnerBinding
    b = RunnerBinding.objects.filter(session=session).first()
    return bool(b and b.stream_desired)


def _next_index(session: Session) -> int:
    current = Message.objects.filter(session=session).aggregate(m=Max("turn_index"))["m"]
    # Never below the retention floor: a purged session has no rows left, and a
    # new row at 0 would sit under the floor that hides the purged history.
    # Read fresh, because callers pass whatever instance they were handed.
    floor = Session.objects.filter(pk=session.pk).values_list(
        "retention_floor_index", flat=True
    ).first() or 0
    return max(0 if current is None else current + 1, floor)


def project_events(turn: Turn, rows) -> int:
    """Materialize a turn's newly-appended assistant/tool events into Message rows.
    Idempotent per source ledger seq, so a re-delivered signal never doubles a row.

    Runner sessions are excluded: their durable rows come from the transcript
    (ordinal-keyed, via persist_transcript_rows) — the bridged reply lands in the
    ledger too, and projecting it as well would persist it twice in a second
    index space. The ledger frames still stream to the live client unchanged."""
    if not turn.chat_session_id:
        return 0
    if services.transcript_sourced(turn.chat_session):
        return 0
    if turn.chat_session.content_deleted_at is not None:
        return 0
    from apps.harness import sensitivity

    created = 0
    with transaction.atomic():
        session = Session.objects.select_for_update().get(pk=turn.chat_session_id)
        # Decided on the locked session after it has taken on the turn's
        # requirements: a sensitive turn writing into a conversation that was not
        # makes it sensitive, so these rows are sealed AND read back as such.
        sensitive = sensitivity.seals(session, turn)
        act = session_activity.Activity(session.activity)
        index = _next_index(session)
        for row in rows:
            role = transcript_read._ROLE_FOR_KIND.get(row.kind)
            if role is None:
                continue  # status/heartbeat/error etc. are not transcript rows
            if Message.objects.filter(turn=turn, content__source_seq=row.seq).exists():
                continue
            payload = row.payload or {}
            sealed = None
            if sensitive:
                # The signal's rows carry the live words; the stored row keeps
                # metadata, the words sealed (`sensitivity.seal`).
                _, payload, sealed = sensitivity.seal(session, index, role, str(payload.get("text", "")), payload)
            Message.objects.create(
                session=session, turn=turn, turn_index=index, role=role,
                content={**payload, "source_seq": row.seq},
                plaintext=str(payload.get("text", "")), sealed=sealed,
            )
            act.row(role, str(payload.get("text", "")), payload)
            index += 1
            created += 1
        session_activity.store(session, act)
    return created
