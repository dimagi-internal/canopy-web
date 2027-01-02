"""A transfer carries the WORK, not just the conversation.

`placement.transfer_session` moves the binding; this module moves what the source
box had in its worktree. The flow, each step a durable row the runners drain on
their poll tick (`SessionHandoff`; a WS frame would vanish on a dead channel):

1. **Ask.** `begin` (inside the transfer) records the source's session identity
   and, when the source is reachable, asks it to pack its worktree. A box that
   is out of Claude TOKENS still has a working runner — the pack is plain git,
   and the drain runs above the pause gate — so a rate-limited account can hand
   its work over. The transfer turn is NOT enqueued yet.
2. **Settle.** When the source reports (packed, or could not), or `CAPTURE_WAIT`
   passes, `settle` enqueues the transfer turn pinned to the target. Its prompt
   says plainly what came with it — or NO SNAPSHOT, and why.
3. **Restore.** The target runner unpacks the snapshot into its new worktree
   before the agent acts (the agent's first command waits for the runner's
   report), checks `git status` against the source's, and reports.
4. **Close.** Only after a verified restore does the source close its task, so a
   failed restore never costs the only copy. Until then the source's session
   report must not re-file the open task as a NEW session (`suppressed_tasks`).
   A close that fails, or a task kept open on purpose, raises an alert
   (`alerts_handoff.py`) instead of sitting in a column nobody reads.

A source that was asleep transfers with NO SNAPSHOT; if it comes back it packs
then ("late"), the snapshot is held, and its task is closed — the work is safe on
canopy-web and `restore_late` can put it into the session on demand.

A QUIET move (a machine being emptied, `runner_leave`) of an idle session wakes no
agent: it settles PARKED, with no turn (`_park`). The snapshot is the held copy, so the
source closes and its machine can go. The next message (`wake`, from `enqueue_turn`)
enqueues the transfer turn ahead of itself, and the restore happens then. A parked session
moved again takes the same handoff along (`_retarget`).

A git clone the target could not put in, when it was all that was missing, does not need a
person: the chat's next turn on a cloud box carries it (`late_clones_for`), it goes beside
whatever is there, and the source closes once every one is in (`record_late_clones`).

A sensitive conversation's work is never packed: canopy-web would hold it in the
clear, which is the one thing a sensitive conversation promises it does not.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import logging
from pathlib import PurePosixPath

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.harness import clis, machine_names, repeat, runner_sync, sensitivity, turn_close
from apps.harness import initiator as who
from apps.harness import services as harness_services
from apps.harness.models import Runner, Turn

from . import authorship, carry_on, handoff_store, lifecycle, person_wrote, services, transcript_ingest
from .models import HandoffArchive, Message, RunnerBinding, Session, SessionHandoff, TransferRequest

logger = logging.getLogger(__name__)

#: How long a transfer waits for the source to pack before going without.
CAPTURE_WAIT = dt.timedelta(minutes=3)
#: And when nobody is waiting for it: a quiet move, or a run stopped to be moved, whose files
#: matter more than minutes. While the source still answers.
PATIENT_WAIT = dt.timedelta(minutes=15)
#: How long canopy-web holds a snapshot nobody has restored, when it holds nothing that is not on a
#: remote. One that does is the only copy of someone's work and has no time limit (`undecided_q`).
ARCHIVE_KEEP = dt.timedelta(days=7)
#: And one whose work is verified on the target: only a requeued transfer turn reads it again.
RESTORED_KEEP = dt.timedelta(days=1)
#: How long a transferred-away task stays out of its old box's session list.
SUPPRESS_FOR = dt.timedelta(days=14)
#: The most canopy-web holds for one snapshot (the runner caps itself the same).
MAX_ARCHIVE_BYTES = 24 * 1024 * 1024
MAX_PARTS = 32
#: Where the runner restores the session's clones (`canopy_runner.handoff.CLONES_DIR`).
CLONES_DIR = ".canopy-clones"
#: And its scratch files (`canopy_runner.handoff.SCRATCH_DIR`).
SCRATCH_DIR = ".canopy-scratch"

#: How often the chat's turns try to put in clones its move could not, before a person is asked.
LATE_CLONE_TRIES = 3
#: A leaving machine's clones are fetched without telling anyone for this long (`fetching_late_clones`).
FETCH_WITHIN = dt.timedelta(hours=1)
#: The turn that brings them when nobody writes in the chat and the old machine is leaving. Its agent starts once
#: they are in, or once every try has failed, and `{missing}` lets it tell which.
LATE_CLONES_PROMPT = (
    "<!-- canopy:moved -->\n"     # MOVE_MARK
    "Canopy tried again to bring over code this chat had been working on before it moved: {names}.\n\n"
    "canopy sent this message only to say how that went: nothing is asked of you. Do no work, and change, push "
    "or delete nothing. Still missing before this try: {missing}. What a line below says has arrived is here now. "
    "What no line below names, and is not under `.canopy-clones/` in your folder, has not arrived: its old "
    "copy is kept, and canopy sees to it. Your whole reply is one short line saying which arrived and which did not.")
#: `Session.metadata`: the turn a closed chat was opened for (`fetch_late_clones`). It is closed again after it.
OPENED_FOR_CLONES_KEY = "opened_for_late_clones"

#: The agent's first command on the target: wait for the runner's restore report.
WAIT_COMMAND = (
    # In the git dir for a checkout, beside the files (`.canopy-handoff.json`) for a
    # folder that is not one (runner/canopy_runner/canopy_runner/handoff.py::marker_path).
    'for i in $(seq 180); do for m in "$PWD/.canopy-handoff.json" '
    '"$(git rev-parse --absolute-git-dir 2>/dev/null)/canopy-handoff.json"; do '
    '[ -s "$m" ] && break 2; done; sleep 1; done; '
    'cat "$m" 2>/dev/null || echo "NO RESTORE REPORT after 3 minutes"'
)
#: Said under every WAIT_COMMAND block. The loop can wait 180 s, longer than the Bash tool's
#: default 120 s timeout, and canopy's sleep-cap rail refuses a wait that outlives its timeout.
WAIT_TIMEOUT_NOTE = "Run it with the Bash call's `timeout` set to 200000: it can wait up to 3 minutes.\n\n"


# ---- 1. ask ---------------------------------------------------------------

def why_not_capture(session: Session, binding: RunnerBinding, source) -> str:
    """Why the source cannot be asked to pack, or "" when it can. Each reason is
    what the target agent is told, so it reads as a sentence."""
    if source is None:
        return "the session was not on any runner"
    if sensitivity.is_sensitive(session):
        return ("this is a sensitive conversation, and canopy-web never holds a sensitive "
                "conversation's work")
    if not binding.session_key:
        return f"{source.name} had no open session to pack"
    if not source.is_reachable:
        return f"{source.name} is {source.live_status} — not answering, so nothing was packed"
    return ""


def _initiator_fields(initiator) -> dict | None:
    if initiator is None:
        return None
    return {"kind": initiator.kind, "via": initiator.via, "assurance": initiator.assurance,
            "user_id": getattr(initiator.user, "pk", None), "agent_slug": initiator.agent_slug,
            "written_by": initiator.written_by}


def _initiator_from(fields: dict | None, user):
    if not fields:
        return who.for_user(user, via="transfer", assurance="") if user else who.unknown(via="transfer")
    person = (get_user_model().objects.filter(pk=fields.get("user_id")).first()
              if fields.get("user_id") else None)
    return who.Initiator(fields.get("kind") or who.UNKNOWN, fields.get("via") or "transfer",
                         fields.get("assurance") or "", user=person,
                         agent_slug=fields.get("agent_slug") or "", written_by=fields.get("written_by") or None)


def _last_run(h: SessionHandoff) -> Turn | None:
    """The run `h`'s session goes on from: the one cut off to move it, else the newest that ran there. The move took the
    source's key off the binding, and each move of the session kept the one it took; a key is used again, so it counts
    only on that machine, before that move, for a run of no other session. One that never started says nothing."""
    if h.carries_on_from_id:
        return h.carries_on_from
    ran = Q(chat_session=h.session_id) | Q(canopy_session=h.session_id)
    if h.session.agent_id is not None:
        for move in h.session.handoffs.exclude(source_session_key=""):
            ran |= Q(agent=h.session.agent_id, session_key=move.source_session_key, claimed_by=move.source_runner_id,
                     created_at__lte=move.created_at, canopy_session__isnull=True)
    started = Q(claimed_at__isnull=False) | Q(claimed_by__isnull=False)     # its runner may be gone since
    return Turn.objects.filter(ran & started).order_by("-created_at").first()


def _canopys(initiator, h: SessionHandoff) -> who.Initiator:
    """`initiator`, for a turn whose words canopy wrote: nothing in it is that person's yes, and it is scoped to one
    person when the run `h` goes on from was (`repeat.limited`)."""
    return repeat.limited(dataclasses.replace(initiator, written_by=initiator.written_by or who.BY_CANOPY), _last_run(h))


def begin(*, session: Session, binding: RunnerBinding, source, target, brief: str, user,
          initiator, to_cli: str = "", cut_off: bool = False, cut_off_turn=None,
          quiet: bool = False, closed: bool = False) -> SessionHandoff:
    """Record the handoff for a transfer that is happening now (the caller holds
    the binding lock and has NOT yet cleared the source's identity off it).

    Asks the source to pack when it can; otherwise settles at once (NO SNAPSHOT),
    leaving a close pending so a source that comes back later packs and closes.

    A session that never started on `source` (`_not_started`) has nothing there: the
    handoff that brought it is pointed at the new target instead of making another."""
    held = _not_started(session, binding, source, quiet=quiet)
    if held is not None:
        return _retarget(held, target=target, brief=brief, user=user, initiator=initiator,
                         to_cli=to_cli, quiet=quiet)
    reason = why_not_capture(session, binding, source)
    capturable = not reason
    holds_task = source is not None and bool(binding.session_key)
    if not holds_task:
        close_status, close_error = "", ""
    elif sensitivity.is_sensitive(session):
        close_status = SessionHandoff.KEPT
        close_error = ("left open: a sensitive conversation's work is never packed, so this "
                       "task holds the only copy — close it by hand once nothing in it is needed")
    else:
        close_status, close_error = SessionHandoff.PENDING, ""
    h = SessionHandoff.objects.create(
        session=session, source_runner=source, target_runner=target,
        source_session_key=binding.session_key, source_project=(
            binding.emdash_project or session.emdash_project or ""),
        source_transcript_id=binding.transcript_id, requested_by=user if getattr(
            user, "pk", None) else None,
        brief=brief, initiator=_initiator_fields(initiator),
        carry_on=cut_off, carries_on_from=cut_off_turn if cut_off else None,
        # Only onto a cloud box: a laptop's sessions are open because it reports them,
        # and it cannot report one it was never told to start.
        # A closed one must start no agent anywhere, whatever drove it.
        quiet=closed or (quiet and not cut_off and target.kind == Runner.CLOUD
                         and not _agent_thread(session)),
        closed_session=closed,
        # The target resumes the conversation itself only if it runs Claude itself
        # (a cloud box); emdash owns its Claude process and cannot be told to. A
        # move to another agent CLI never resumes: that CLI has no such session.
        want_transcript=capturable and target.kind == Runner.CLOUD and not to_cli,
        to_cli=to_cli,
        capture_status=SessionHandoff.PENDING if capturable else (
            SessionHandoff.UNREACHABLE if holds_task and not source.is_reachable
            else SessionHandoff.NOT_ASKED),
        capture_note="" if capturable else reason,
        deadline=timezone.now() + CAPTURE_WAIT if capturable else None,
        # Something to close only when the source holds a task by this name. An
        # unreachable source that comes back packs late, THEN closes (`due_for`).
        close_status=close_status, close_error=close_error,
    )
    if holds_task:
        # This move now carries the task's close: an earlier move out of the SAME
        # task (the session came back into it, then left again) is settled by it.
        (SessionHandoff.objects.filter(session=session, source_runner=source,
                                       source_session_key=binding.session_key,
                                       close_status__in=OPEN_CLOSES)
         .exclude(pk=h.pk)
         .update(close_status=SessionHandoff.SUPERSEDED, close_forced=False,
                 close_error=f"superseded: a later move ({h.pk}) carries this task's close"))
    return h


#: A close still to happen: the runner closes it, or a person decides.
OPEN_CLOSES = (SessionHandoff.PENDING, SessionHandoff.KEPT)
SUPERSEDED_BACK = ("superseded: the session came back into this task, so it is the live one "
                   "again — nothing was closed")


def bound_task_q(*, same_session: bool) -> Q:
    """Rows whose source task is one a live binding points at now. Either way the
    task must never be closed. `same_session` asks whether it is the SAME session's —
    it moved away and came back into its old task, which is then not left-over work
    but the live conversation.

    What "the task" is depends on the source. An emdash box closes a task by its name
    (`session_key`, within its project), so it is that runner's binding to that name.
    A cloud box closes by the SESSION (it sets aside the session's worktree,
    `cloud_runner._close_handoff`), so it is the session being bound to that runner
    at all, whatever its key is now."""
    b = RunnerBinding.objects.filter(runner_id=OuterRef("source_runner_id"),
                                     session_key=OuterRef("source_session_key"))
    if same_session:
        b = b.filter(session_id=OuterRef("session_id"))
    by_name = (~Q(source_session_key="")
               & (Exists(b.filter(Q(emdash_project=OuterRef("source_project")) | Q(emdash_project="")))
                  | (Q(source_project="") & Exists(b))))
    by_session = Q(source_runner__kind=Runner.CLOUD) & Exists(RunnerBinding.objects.filter(
        runner_id=OuterRef("source_runner_id"), session_id=OuterRef("session_id")))
    # A closed session's work kept on its machine (`closed_work._keep`) never moved: it is bound there still.
    return (Q(source_runner__isnull=False) & ~Q(closed_session=True, target_runner__isnull=True)
            & (by_name | by_session))


def task_is_live(h: SessionHandoff, *, same_session: bool = False) -> bool:
    return SessionHandoff.objects.filter(pk=h.pk).filter(
        bound_task_q(same_session=same_session)).exists()


def settle_superseded(rows=None) -> int:
    """Settle every open close whose task the same session is bound to again: it moved
    away and came back into it. Closing it would close the live conversation, and
    keeping it "kept" would hold its box forever. Returns how many were settled."""
    rows = SessionHandoff.objects.all() if rows is None else rows
    return (rows.filter(close_status__in=OPEN_CLOSES).filter(bound_task_q(same_session=True))
            .update(close_status=SessionHandoff.SUPERSEDED, close_forced=False,
                    close_error=SUPERSEDED_BACK))


def suppressed_tasks(runner) -> set[tuple[str, str]]:
    """(task, project) pairs `runner` still holds open after transferring them away.
    Its session report must not file these as new sessions — a ghost of the one
    that moved. Only while the `transfer_left_open` alert can still speak for one
    (`SUPPRESS_FOR`): a task kept open past that, holding work, shows up again as
    the session it is rather than staying invisible."""
    rows = (SessionHandoff.objects.filter(source_runner=runner,
                                          created_at__gte=timezone.now() - SUPPRESS_FOR)
            .exclude(source_session_key="")
            .exclude(close_status__in=["", SessionHandoff.CLOSED, SessionHandoff.SUPERSEDED])
            .values_list("source_session_key", "source_project"))
    return {(k, p) for k, p in rows}


# ---- 2. settle ------------------------------------------------------------

def _names(paths, limit: int = 12) -> str:
    paths = list(paths or [])
    shown = ", ".join(f"`{p}`" for p in paths[:limit])
    return shown + (f" and {len(paths) - limit} more" if len(paths) > limit else "")


def _clone_names(paths: list[str], limit: int = 3) -> str:
    """The clones by their folder's name, on the one line a person reads: a name can hold a line break."""
    shown = ", ".join(" ".join(PurePosixPath(p).name.split()) for p in paths[:limit])
    return shown + (f" and {len(paths) - limit} more" if len(paths) > limit else "")


def describe_work(manifest: dict) -> str:
    """What the snapshot holds, in sentences — the target agent reads this."""
    return "\n".join([_describe_folder(manifest), *_describe_clones(manifest), *_describe_scratch(manifest)])


def _describe_scratch(manifest: dict) -> list[str]:
    """The session's scratch files: which came, which did not and why. None from a runner too old to look."""
    scratch = manifest.get("scratch")
    if not scratch:
        return []
    files, left = sorted(scratch.get("files") or {}), scratch.get("left") or []
    lines = []
    if files:
        lines.append(f"- {len(files)} file(s) of your scratch folder, now under `{SCRATCH_DIR}/` in your folder "
                     f"(your new scratch folder starts empty): {_names(files)}.")
    if left:
        more = int(scratch.get("left_count") or len(left)) - 12
        lines.append("- **Scratch files that did NOT come:** "
                     + "; ".join(f"`{x.get('path')}` ({x.get('why')})" for x in left[:12])
                     + (f"; and {more} more" if more > 0 else "") + ". Make again what you still need.")
    lines.append("- Anything you wrote elsewhere under `/tmp` did not come.")
    return lines


def _describe_clones(manifest: dict) -> list[str]:
    """The git clones the session made outside its folder: which came, which did not and why."""
    lines = []
    for c in manifest.get("clones") or []:
        files = sum(len(c.get(k) or []) for k in ("staged_files", "unstaged_files", "untracked_files"))
        more = f", and its branches {_names(c['branches'])}" if c.get("branches") else ""
        lines.append(f"- A clone you made at `{c.get('path')}` ({c.get('repo') or 'no origin'}), on "
                     f"`{c.get('branch') or 'a detached HEAD'}` with {c.get('local_commits') or 0} unpushed commit(s) "
                     f"and {files} changed file(s){more}. It is now at `{CLONES_DIR}/{c.get('name')}` in your "
                     "folder; if an older copy already had that name, it is beside it, where the report's `to` for this clone says.")
        for s in c.get("skipped") or []:
            lines.append(f"  - Left behind on purpose: `{s.get('path')}` ({s.get('why')}).")
    for c in manifest.get("clones_left") or []:
        lines.append(f"- **LEFT BEHIND:** the clone `{c.get('path')}` ({c.get('repo') or 'no origin'}): {c.get('why')}. "
                     "Its work is only on the old machine.")
    if tests := manifest.get("clones_tests"):
        lines.append("- Test copies of repos in the temporary folder (made by pytest, or with nowhere to push to and too much to "
                     f"pack) stayed behind and go with the old machine: {_names(c.get('path') for c in tests)}.")
    if clean := manifest.get("clones_clean"):
        lines.append(f"- Clones with nothing unpushed did not travel; clone them again if you need them: "
                     f"{_names(c.get('path') for c in clean)}.")
    return lines


def _describe_folder(manifest: dict) -> str:
    if manifest.get("kind") == "folder":
        files = sorted(manifest.get("files") or {})
        lines = ["- A plain folder (not a git checkout)"
                 + (f" of {len(files)} file(s): {_names(files)}." if files else ", with no files.")]
        for s in manifest.get("skipped") or []:
            lines.append(f"- Left behind on purpose: `{s.get('path')}` ({s.get('why')}).")
        return "\n".join(lines)
    branch = manifest.get("branch") or "a detached HEAD"
    head = str(manifest.get("head") or "")[:12]
    lines = [f"- Branch `{branch}` at `{head}`"
             + (f", with {manifest['local_commits']} local commit(s) that were never pushed"
                if manifest.get("local_commits") else
                (f" (tracking `{manifest['upstream']}`)" if manifest.get("upstream") else ""))
             + "."]
    for key, label in (("staged_files", "Staged"), ("unstaged_files", "Unstaged changes to"),
                       ("untracked_files", "Untracked files")):
        if manifest.get(key):
            lines.append(f"- {label}: {_names(manifest[key])}.")
    if not (manifest.get("staged_files") or manifest.get("unstaged_files")
            or manifest.get("untracked_files") or manifest.get("local_commits")):
        lines.append("- No uncommitted or unpushed work: only the branch needed restoring.")
    for s in manifest.get("skipped") or []:
        lines.append(f"- Left behind on purpose: `{s.get('path')}` ({s.get('why')}).")
    lines.append("- Ignored files (`.env`, build output, `node_modules`) never travel; "
                 "recreate them if the work needs them.")
    return "\n".join(lines)


#: The most of the conversation a transfer prompt recaps, in characters.
RECAP_BUDGET = 24_000
#: Of that, the most the person's own messages take; each is cut to its share of it,
#: between these bounds, so every one of them is in the recap however long the thread.
RECAP_USER_BUDGET = 16_000
RECAP_USER_MAX, RECAP_USER_MIN = 2_000, 200
#: The longest one agent reply is in the recap. The last one is kept whole instead, up to what the
#: person's messages leave of the budget: it is where unfinished work is listed.
RECAP_REPLY_MAX = 1_500
#: How an earlier move's own prompt starts (`TRANSFER_PREAMBLE`, `CARRY_ON_PREAMBLE`,
#: the resumed head, `restore_late`): a recap of a recap is noise.
_HANDOFF_PROMPT_OPENINGS = ("**This session has been transferred from ",
                            "**This conversation has moved from ", "<!-- canopy:moved -->")

#: The first line of a move's prompt. What follows it, up to the first blank line,
#: is the one line the PERSON reads (`move_notice`); the chat draws the rest folded,
#: as what the agent was told (`frontend/packages/canopy-ui/src/chat/MessageItem.tsx::describeMove`). Keep the two in
#: step.
MOVE_MARK = "<!-- canopy:moved -->"

#: What an idle session's agent is told about its reply. The person did not ask for a
#: report: they see one line saying the conversation moved, so a clean move needs no
#: more than one line back. `{line}`: `WHERE_IT_STANDS`, or `PICKED_UP` when a message waits.
REPLY_RULE = (
    "The person sees only a one-line note that this conversation moved. If the restore "
    "report is `\"ok\": true` (or there was nothing to restore) and nothing was in flight, "
    "your whole reply is ONE short line{line} Only when something is wrong or unfinished, say what, briefly. A file "
    "listed below as left behind that this work needs is something wrong: name it, never say nothing was lost.\n")
#: That line is the last thing the person reads, so it stands in for the reply before the move.
WHERE_IT_STANDS = (
    ", and it says what this conversation is waiting for: what your last reply before the move asked the person "
    "for, or else what it waits for (a build, a review, another agent), or, when it waits for nothing, what was done. "
    "For example: \"Still waiting for your yes to send the summary.\" or \"Waiting for the tests of the pull request to "
    "finish.\" or \"The report is finished; nothing is waiting for you.\" Never only that you moved or that "
    "nothing changed. If what came with you does not show what it waits for, say so.")
#: The answer to the waiting message follows it and says where things stand.
PICKED_UP = ", for example: \"Picked up on the new machine; nothing changed.\""
#: Added when nothing else is about to run here. A move is canopy's doing, so it takes back nothing the person
#: asked for; told only to wait, an agent asked for a go-ahead it already had. Never with a message queued
#: behind the move: that message is its own turn, and this would do it twice. Nor when the work did not come.
UNFINISHED_NOTE = (
    "The move does not cancel what the person already asked for. If their latest message asked for something and "
    "it is not done, do it now instead of asking for a go-ahead they already gave. First check what was already "
    "done, and repeat nothing that reached outside this machine (a message sent, a post, a merge). \"Wait\" above "
    "means only: start nothing nobody asked for.\n")
#: Added for a parked session (`wake`): a message came, and that is why it starts now. `wake` runs before the message's
#: turn exists, and canopy's own messages (a wait over, an approval decided) come the same way, so it names no writer.
WOKEN_NOTE = (
    "This conversation was idle when it moved, and it starts here now because a message has come in it, from a person "
    "or from canopy itself. The message reaches you right after this one: once the state above is checked, act on it. "
    "\"Wait\" above means only: nothing before that message.\n")
#: Added whenever a message waits behind the move. It joins this turn or runs after it, and is answered with where
#: things stand: said before it too, the person reads one long report twice. Not after a cut-off run (`SAYS_HOW_FAR`).
MESSAGE_FIRST_NOTE = (
    "A message is waiting in this conversation, and it decides what happens next. It reaches you while you check the "
    "state above, or right after. Do not say where things stand or list unfinished work before it. Say only what went "
    "wrong with the move itself, if anything did, or else the one short line. If the message is here, answer it in "
    "full. If it is not here when you have checked, end your turn: it starts the next one, so never wait for it.\n")
#: Briefs that ask how far a cut-off run got: nobody has been told that yet.
SAYS_HOW_FAR = (carry_on.WITHDRAWN_BRIEF, carry_on.STOPPED_BRIEF, carry_on.WROTE_BRIEF, carry_on.TYPED_BRIEF,
                carry_on.NOT_ALLOWED_BRIEF)
#: A parked move can be pointed back at the machine it left (`_retarget`) before anything started elsewhere.
SAME_MACHINE_NOTE = (
    "**The machine did not change.** This conversation was set to move, and came back to the machine it was on before it "
    "started anywhere else. Files listed below as left behind, and what you wrote under `/tmp`, may still be where you "
    "put them: look there before you say they are lost or make them again. A note below that this machine is being "
    "retired is from before it came back.\n")
_HANDOFF_TURN_KEYS = ("transfer:", "handoff-restore:")


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit].rstrip()}\n[… cut: {len(text) - limit} more characters]"


def _speaker(m) -> str:
    from . import transcript_read  # noqa: PLC0415 — only a transfer's settle needs it

    if m.role != Message.USER:
        return "Agent"
    if authorship.canopy_said(m):
        return authorship.CANOPY["name"]
    if name := authorship.automatic_name(m.author):
        return name
    flags = transcript_read.record_flags(m)
    if flags and not m.author and not transcript_read.typed_by_flags(flags):
        return "Automatic message"
    name = (m.author or {}).get("name") if isinstance(m.author, dict) else ""
    return f"Person ({name})" if name else "Person"


def _may_read_on(session: Session, initiator) -> bool:
    """Whether the agent of a turn in `session` that `initiator` asks for could open this conversation with
    canopy's own tools: as its asker when its token is theirs (`caller_tokens.is_caller_scoped`), else as the
    agent's own login, which does not read a person's chat with it."""
    from apps.agents import turn_context  # noqa: PLC0415 — cycle: turn_context -> harness -> this
    from apps.harness import caller_tokens  # noqa: PLC0415 — as above

    from . import access  # noqa: PLC0415 — only a transfer's settle needs it

    if initiator is None:
        return False
    turn = Turn(chat_session=session, origin=_origin(session), **initiator.fields())
    agent = turn.acting_agent
    if agent is not None and turn_context.for_turn(turn, agent).access != turn_context.FULL:
        return False
    reader = (turn.initiator_user if caller_tokens.is_caller_scoped(turn)
              else agent.user if agent is not None else None)
    return reader is not None and access.readable_sessions(reader).filter(pk=session.pk).exists()


def conversation_recap(session: Session, *, initiator=None) -> str:
    """The conversation so far, for an agent that starts fresh on another box.

    The new box cannot resume the old one's Claude session, so without this the agent
    knows only the git state and the brief while the person, reading the history in
    canopy-web, assumes it knows the rest. Read from canopy-web's own copy (the
    session page's `conversation` view): every message the person sent, in order, and
    the agent's replies newest first within `RECAP_BUDGET`, the oldest dropped first and
    the last one whole. When something was cut, it names the call that reads the rest, only
    to a turn (`initiator`'s) that can make it (`_may_read_on`).

    A sensitive conversation's words reach only its own people: none are recapped,
    and the agent is told to ask. Nor are a deleted conversation's, a sealed row's (it
    stores no plaintext; a `cc1:` envelope in the text is skipped too), or
    an earlier move's own prompt, nor text Claude Code loaded itself
    (`transcript_read.is_loaded_text`: a compaction summary, a skill's body). Secrets are scrubbed (`common.redact`): this text is
    stored again, as the transfer turn's prompt.
    """
    from apps.common import redact  # noqa: PLC0415 — only a transfer's settle needs it

    from . import conversation_keys, transcript_read  # noqa: PLC0415 — only a transfer's settle needs them

    if sensitivity.is_sensitive(session):
        return ("\n**The conversation was NOT carried.** It holds a host's sensitive data, so "
                "canopy-web does not copy its words into this prompt. You do not know what was "
                "said: ask the person for what you need instead of guessing.\n")
    if session.content_deleted_at is not None:
        return ("\n**The conversation was NOT carried:** its words were deleted. Ask the person "
                "for what you need instead of guessing.\n")
    handoff_prompts = {
        transcript_read._normalized_prompt(p) for key in _HANDOFF_TURN_KEYS
        for p in Turn.objects.filter(chat_session=session, idempotency_key__startswith=key)
        .values_list("prompt", flat=True)}
    rows, injected = [], transcript_read.InjectedPrompts(session)
    for m in transcript_read.view_rows(session, transcript_read.CONVERSATION):
        # A sealed row keeps no plaintext (`sensitivity.seal`), so the view never yields
        # one; a row whose text is itself an envelope is skipped all the same.
        text = (m.plaintext or "").strip()
        if conversation_keys.is_envelope(text):
            continue
        if m.role == Message.USER and (
                text.startswith(_HANDOFF_PROMPT_OPENINGS)
                or transcript_read._normalized_prompt(text) in handoff_prompts
                or transcript_read.is_loaded_text(m, injected)):
            continue
        rows.append((m, redact.redact_text(text)[0]))
    if not rows:
        return ("\n**No conversation came with you.** canopy-web holds none of this "
                "conversation's words. If the person refers to something earlier, ask them.\n")

    asks = [i for i, (m, _t) in enumerate(rows) if m.role == Message.USER]
    share = max(RECAP_USER_MIN, min(RECAP_USER_MAX, RECAP_USER_BUDGET // max(len(asks), 1)))
    entries = {i: _cut(rows[i][1], share) for i in asks}
    left = RECAP_BUDGET - sum(len(t) for t in entries.values())
    replies = [i for i, (m, _t) in enumerate(rows) if m.role != Message.USER]
    omitted = 0
    for n, i in enumerate(reversed(replies)):
        text = _cut(rows[i][1], RECAP_REPLY_MAX if n else max(left, RECAP_BUDGET - RECAP_USER_BUDGET))
        if n and len(text) > left:
            omitted = len(replies) - n
            break
        entries[i], left = text, left - len(text)

    lines = ["\n**What was said before the move** (a recap from canopy-web's copy of the "
             "conversation, oldest first; long messages are cut):\n"]
    if omitted:
        lines.append(f"[{omitted} earlier agent repl{'y' if omitted == 1 else 'ies'} omitted to "
                     "fit; every message from the person is below.]\n")
    if (omitted or any(entries[i] != rows[i][1] for i in entries)) and _may_read_on(session, initiator):
        lines.append("To read what was cut or left out: canopy-web's "
                     f"`list_messages(session_id=\"{session.pk}\", before={rows[-1][0].turn_index + 1})`. For "
                     "earlier ones, pass the lowest `turn_index` you got as `before`.\n")
    for i in sorted(entries):
        m = rows[i][0]
        when = timezone.localtime(m.created_at, dt.UTC).strftime("%Y-%m-%d %H:%M UTC")
        lines.append(f"--- {_speaker(m)}, {when} ---\n{entries[i]}\n")
    lines.append("--- end of recap ---\n")
    return "\n".join(lines)


def _short(runner) -> str:
    """A fleet machine as people read it, `i-0ae8edb64bda2e39b` -> `0ae8ed`."""
    return (runner.instance_id or "").removeprefix("i-")[:6]


def _where(runner, *, same_fleet: bool) -> str:
    if runner is None:
        return "another machine"
    fleet = machine_names.fleet_name(runner)
    if fleet and _short(runner):
        return (f"a new machine in {fleet} ({_short(runner)})" if same_fleet
                else f"{fleet} ({_short(runner)})")
    return runner.name


#: Why a scratch folder was left that nobody misses: it is made again by an install or a build.
_REMADE = "dependencies, caches or build output"
#: And what a move leaves on purpose (`canopy_runner.handoff.PILED_UP`). The agent is told of both.
_BY_DESIGN = (_REMADE, "large or old scratch files stay behind")


def _left_behind(manifest: dict, limit: int = 3) -> str:
    """The clones and working files the old machine could not send, by name, for the person's one
    line; "" when all came. What stays by design is not counted: nobody's work is in it."""
    scratch = manifest.get("scratch") or {}
    listed = scratch.get("left") or []
    # `<Claude session>/<path>`: the session's id says nothing to a person.
    files = [str(x.get("path") or "").partition("/")[2] or "a scratch folder"
             for x in listed if x.get("why") not in _BY_DESIGN]
    clones = [f"the clone {PurePosixPath(str(c.get('path') or '')).name}" for c in manifest.get("clones_left") or []]
    names = clones + files
    # Past the runner's own cap on names the rest are only counted.
    total = len(names) + max(0, int(scratch.get("left_count") or 0) - len(listed))
    if not total:
        return ""
    if not names:
        return f"{total} working file(s)"
    # One line: a name can hold a line break, and a blank line ends what the person is shown.
    shown = ", ".join(" ".join(n.split()) for n in names[:limit])
    return shown + (f" and {total - len(names[:limit])} more" if total > len(names[:limit]) else "")


def _came_back(h: SessionHandoff) -> bool:
    return h.source_runner_id is not None and h.source_runner_id == h.target_runner_id


def move_notice(h: SessionHandoff) -> str:
    """The one line the person reads when their conversation moves: where to, why when
    it is a machine being replaced, and whether the unsaved work came with it, naming what did not. Fleet
    names, never a runner's full name."""
    from apps.harness.models import RunnerFleetReplacement, RunnerLeave  # noqa: PLC0415 — only a move's prompt needs it

    if _came_back(h):
        return "This chat was set to move to another machine, and is back on the machine it was on."

    source, target = h.source_runner, h.target_runner
    same = bool(source and target and source.fleet_id and source.fleet_id == target.fleet_id)
    from .cap_pause import is_cap_pause  # noqa: PLC0415 — cap_pause reaches transfer_requests -> this

    idle = same and RunnerFleetReplacement.objects.filter(
        fleet_id=source.fleet_id, instance_id=source.instance_id,
        status__in=RunnerFleetReplacement.OPEN, reason=RunnerFleetReplacement.IDLE).exists()
    why = (" because the old one was shut down while this chat was idle"
           if h.parked_at is not None and same else
           " because the old one had been idle and is being shut down" if idle else
           " while the old one is replaced"
           if same and RunnerLeave.objects.filter(runner=source).exists() else
           f" because {source.name} hit its Claude usage cap" if source is not None and is_cap_pause(source)
           else "")
    if h.capture_status == SessionHandoff.CAPTURED:
        left = _left_behind(h.manifest or {})
        work = f"Your work came with it, except {left}." if left else "Your work came with it."
    elif h.capture_status == SessionHandoff.NOTHING or (
            h.capture_status == SessionHandoff.NOT_ASKED and not h.source_session_key):
        work = "There was no unsaved work to bring."
    elif sensitivity.is_sensitive(h.session):
        work = "Its unsaved work stays on the old machine: a private conversation's work is never copied."
    else:
        work = "Some unsaved work could not come with it — see what the agent was told."
    return f"Moved to {_where(target, same_fleet=same)}{why}. {work}"


def build_prompt(h: SessionHandoff, *, source_name: str, target_name: str, resumed: bool, initiator=None) -> str:
    """What the agent is told on the target, in a turn `initiator` asks for. A session that was idle reports and waits;
    one that was cut off to be moved (`h.carry_on`) does what its brief says."""
    from .placement import CARRY_ON_PREAMBLE, TRANSFER_PREAMBLE  # noqa: PLC0415 — cycle: placement imports this module

    if resumed:
        head = (f"**This conversation has moved from {source_name} to {target_name}.**\n\n"
                "The conversation above was carried over and you have it in context. The "
                "MACHINE changed: this is a new checkout, so paths in the conversation under "
                f"`{(h.manifest or {}).get('cwd') or 'the old checkout'}` now live under your "
                "current directory. Verify the state below yourself, "
                + ("then do what the note at the end says.\n" if h.carry_on else
                   "report where things stand, and wait — do not start new work.\n"))
    else:
        head = (CARRY_ON_PREAMBLE if h.carry_on else TRANSFER_PREAMBLE).format(
            source=source_name, target=target_name)
    if _came_back(h):
        head = SAME_MACHINE_NOTE + ("The conversation above is the one you had. " if resumed else
                                    "You are a fresh session: a recap of the conversation is below. ") + (
            "Verify the state below yourself, then do what the note at the end says.\n" if h.carry_on else
            "Verify the state below yourself, and wait: do not start new work.\n")
    if not h.carry_on:
        came = h.capture_status == SessionHandoff.NOTHING or (h.capture_status == SessionHandoff.CAPTURED and h.manifest)
        # A parked one starts because somebody writes: `wake` runs just before that message's turn exists.
        waits = bool(h.parked_at) or Turn.objects.filter(chat_session_id=h.session_id, status=Turn.QUEUED).exists()
        head += "\n" + REPLY_RULE.format(line=PICKED_UP if waits else WHERE_IT_STANDS)
        if came and not waits:
            head += "\n" + UNFINISHED_NOTE
        if h.parked_at:
            head += "\n" + WOKEN_NOTE
        if waits and h.brief not in SAYS_HOW_FAR:
            head += "\n" + MESSAGE_FIRST_NOTE
    head = f"{MOVE_MARK}\n{move_notice(h)}\n\n{head}"
    if h.to_cli:
        head += (f"\nIt also moved to {clis.label(h.to_cli)}"
                 + (f" from {clis.label(src)}" if (src := getattr(h, "from_cli", "")) else "")
                 + ": you are running in a different agent CLI from the one that held "
                 "this conversation.\n")
    if h.capture_status == SessionHandoff.NOTHING:
        work = (f"\n**Nothing to restore.** {h.capture_note}. This checkout starts from what was "
                "pushed; the conversation is context, not a record of the files.\n")
    elif h.capture_status == SessionHandoff.CAPTURED and h.manifest:
        work = (
            f"\n**The work came with you.** The runner restores {source_name}'s snapshot "
            "into this worktree before you act. Your FIRST command, before anything else, "
            f"reads its report (it waits for it if the restore is still running):\n\n"
            f"```\n{WAIT_COMMAND}\n```\n\n"
            f"{WAIT_TIMEOUT_NOTE}"
            f"What {source_name} had:\n{describe_work(h.manifest)}\n\n"
            '`"ok": true` in the report means the work here (`git status`, or every file\'s '
            f"checksum for a plain folder) is exactly what it was on "
            f"{source_name}. Anything else — an error, a mismatch, no report — STOP and say "
            "what it says. Do not rebuild the work from the conversation: the conversation "
            "is not a record of the files.\n")
    else:
        why = h.capture_note or f"{source_name} did not hand over its work"
        work = (
            f"\n**NO SNAPSHOT.** {why}. None of {source_name}'s uncommitted or unpushed "
            "work is in this checkout. The conversation is context only — it is NOT a "
            "record of the files, and rebuilding the work from it is a guess. Check what was "
            "pushed (`git fetch` and look for the branch)"
            + (". If work you need is missing, say so and wait instead of making it again.\n"
               if h.carry_on else ", report what you find, and wait.\n"))
    prompt = head + work
    if not resumed:
        prompt += conversation_recap(h.session, initiator=initiator)
    if h.brief.strip():
        cut = ""
        if h.brief in (carry_on.WROTE_BRIEF, carry_on.TYPED_BRIEF, carry_on.WITHDRAWN_BRIEF):   # made after the stop
            cut = carry_on.what_was_cut(h.carries_on_from, stopped=(h.initiator or {}).get("via") != "cap_pause",
                                        goes_on=h.brief == carry_on.WROTE_BRIEF)
        prompt = f"{prompt}\n{h.brief.strip()}{cut}\n"
    return prompt


def lock_session(session_id) -> None:
    """Session, then binding, then handoff: the order of everything that takes more than
    one. A send holds the session's row when it reaches `wake`, so a move that took it
    last (`_merge_metadata`) could deadlock with it, and the send would fail."""
    Session.objects.select_for_update(no_key=True).filter(pk=session_id).values_list("pk").first()


def settle(h: SessionHandoff) -> SessionHandoff:
    """Enqueue the transfer turn, exactly once, now that the capture is decided — or
    park the session, when its move is quiet and no message waits in it. No-op when
    already settled, or when the session has since moved elsewhere."""
    with transaction.atomic():
        lock_session(h.session_id)
        binding = RunnerBinding.objects.select_for_update().filter(session_id=h.session_id).first()
        h = SessionHandoff.objects.select_for_update().get(pk=h.pk)
        if h.settled_at is not None:
            return h
        session = Session.objects.get(pk=h.session_id)
        target = h.target_runner
        if binding is None or target is None or binding.runner_id != target.id:
            h.settled_at, h.quiet = timezone.now(), False
            h.capture_note = (h.capture_note or "superseded: the session moved again before "
                              "this transfer settled")[:500]
            h.save(update_fields=["settled_at", "quiet", "capture_note"])
            return h
        if h.capture_status == SessionHandoff.PENDING:
            h.capture_status = SessionHandoff.TIMED_OUT
            h.capture_note = (f"{h.source_runner.name if h.source_runner else 'the source'} "
                              f"did not hand over its work within "
                              f"{min(PATIENT_WAIT, max(CAPTURE_WAIT, timezone.now() - h.created_at)) // dt.timedelta(minutes=1)} minutes")
        # After a usage limit `_launch` decides it.
        if (h.carry_on and session.status == Session.ARCHIVED
                and (h.initiator or {}).get("via") != "cap_pause"):
            carry_on.withdraw(h)   # closed on the way: its files arrive, and nobody starts
        if h.quiet and not Turn.objects.filter(chat_session=session, status=Turn.QUEUED).exists():
            return _park(h, session, binding)
        return _launch(h, session, binding)


def _launch(h: SessionHandoff, session: Session, binding: RunnerBinding) -> SessionHandoff:
    """Enqueue `h`'s transfer turn. The caller holds the locks (`lock_session`)."""
    target = h.target_runner
    with transaction.atomic():
        captured = h.capture_status == SessionHandoff.CAPTURED
        resume = bool(captured and h.want_transcript and (h.manifest or {}).get("transcript")
                      and target.kind == Runner.CLOUD and h.source_transcript_id)
        if resume:
            # The target resumes the SAME Claude session (its transcript, under its
            # own id), so its ordinals continue the held rows: keep the epoch and
            # the transcript id. If the box cannot resume after all, its fresh
            # session's new id opens an epoch on first ship
            # (`ensure_transcript_identity`), so nothing is lost either way.
            binding.transcript_id = h.source_transcript_id
        else:
            # A fresh Claude session: ordinals restart, so lift them above the history.
            transcript_ingest._open_epoch(binding, session)
            binding.transcript_id = ""
        binding.save(update_fields=["transcript_id", "index_offset", "transcript_epochs", "updated_at"])

        if h.to_cli:
            # Held to the new CLI from here: its history starts with this turn.
            h.from_cli = session.cli
            # The model held for the old CLI does not carry: the next claim picks one.
            Session.objects.filter(pk=session.pk).update(cli=h.to_cli, cli_session_id="", cli_model="")
            session.cli, session.cli_model = h.to_cli, ""
        source_name = h.source_runner.name if h.source_runner else "an unknown runner"
        origin_ref = {"thread_key": binding.thread_key or str(session.id),
                      "chat_session_id": str(session.id), "transfer_from": source_name}
        if captured:
            origin_ref["handoff"] = {"id": str(h.id), "resume": resume}

        # A session moved on again before its transfer turn started needs another.
        key = f"transfer:{session.id.hex}:{h.id.hex}"
        moved_on = h.parked_at or Turn.objects.filter(idempotency_key__in=[key, key + ":report"]).exists()
        again = f":{int(timezone.now().timestamp() * 1000)}" if moved_on else ""

        def enqueue(key: str, ref: dict, *, initiator, **asker) -> Turn:
            if resume:
                ref = {**ref, "handoff": {**ref["handoff"], "cold_prompt": build_prompt(
                    h, source_name=source_name, target_name=target.name, resumed=False,
                    initiator=initiator)}}
            return harness_services.enqueue_turn(
                session=session, origin=_origin(session),
                # The handoff's own id: transferring back and forth (the normal shape
                # of a failover) must never dedupe onto an earlier move's turn.
                idempotency_key=f"transfer:{session.id.hex}:{h.id.hex}{key}{again}",
                prompt=build_prompt(h, source_name=source_name, target_name=target.name,
                                    resumed=resume, initiator=initiator),
                origin_ref=ref, pinned_runner=target,
                parent={"session": session}, provenance_extra={"transfer_from": source_name},
                requested_cli=h.to_cli, initiator=initiator, **asker,
            )[0]

        turn, held, goes_on = None, {}, {}
        if h.carries_on_from_id:
            held = repeat.again(h.carries_on_from)[1]
        after_cap = (h.initiator or {}).get("via") == "cap_pause"
        if h.carry_on and after_cap and (session.status == Session.ARCHIVED
                                         or person_wrote.wrote_since(session, h.created_at, by_mail=True)
                                         or person_wrote.typed_since(session, h.created_at)):
            h.carry_on, h.brief = False, carry_on.WITHDRAWN_BRIEF
        if h.carry_on and not after_cap:
            if person_wrote.wrote_since(session, carry_on.cut_at(h), by_mail=True, standing=True):
                h.carry_on, h.brief = False, carry_on.WROTE_BRIEF
                if h.carries_on_from_id:   # their message decides, so an agent task it was for is not over
                    goes_on = {"continues": h.carries_on_from}
                    held |= {k: v for k, v in carry_on.as_run(h.carries_on_from)[0].items() if k == "agent_task"}
            elif person_wrote.typed_since(session, carry_on.cut_at(h)):
                h.carry_on, h.brief = False, carry_on.TYPED_BRIEF
        if h.carry_on and after_cap and h.carries_on_from_id and not carry_on.still_theirs(session, h.carries_on_from):
            h.carry_on, h.brief = False, carry_on.NOT_ALLOWED_BRIEF
        if h.carry_on and h.carries_on_from_id:
            # The work goes on as the run it was cut from: its asker, never the person
            # who is replacing the machine.
            extra, asker = carry_on.as_run(h.carries_on_from)
            if after_cap:
                extra[carry_on.AFTER_CAP] = True   # cut again on the target, it is its person's move
            turn = enqueue("", {**origin_ref, **extra}, **asker)
            if turn.status in Turn.TERMINAL:
                # Whoever it was for may no longer have the agent work for them: the
                # work stops here, and the session still gets its handoff.
                h.carry_on, h.brief = False, carry_on.NOT_ALLOWED_BRIEF
                turn = None
                held.pop("acts_as", None)   # the role that was refused; the report would be too
        if turn is None:
            turn = enqueue("" if h.carry_on or not h.carries_on_from_id else ":report", {**origin_ref, **held},
                           # canopy's words, whatever brief they carry
                           enqueued_by=h.requested_by, **goes_on,
                           initiator=_canopys(_initiator_from(h.initiator, h.requested_by), h))
        h.turn, h.settled_at, h.resume_planned, h.quiet = turn, timezone.now(), resume, False
        if captured:
            h.restore_status = SessionHandoff.PENDING
        h.save(update_fields=["turn", "settled_at", "resume_planned", "quiet", "restore_status",
                              "capture_status", "capture_note", "carry_on", "brief"])
        # A request approved before its turn existed records the turn now.
        TransferRequest.objects.filter(session=session, status=TransferRequest.APPROVED,
                                       turn_id__isnull=True).update(turn_id=turn.id)
        services._merge_metadata(session, {"requested_runner_id": str(target.id)})
    return h


def report_instead(turn: Turn, brief: str = "") -> bool:
    """`turn` waits to carry on in a moved session, and somebody has written since: have it bring the work over and
    report, without carrying on. `brief` is what it is told after a move that no usage limit made. False when it is no such turn, or it has started."""
    with transaction.atomic():
        h = (SessionHandoff.objects.select_for_update(of=("self",)).select_related("source_runner", "target_runner", "session")
             .filter(turn=turn, carry_on=True).first())
        if h is None:
            return False
        after_cap = (h.initiator or {}).get("via") == "cap_pause"
        h.carry_on, h.brief = False, carry_on.WITHDRAWN_BRIEF if after_cap or not brief else brief

        def prompt(resumed: bool) -> str:
            return build_prompt(h, source_name=(turn.origin_ref or {}).get("transfer_from") or "an unknown runner",
                                target_name=h.target_runner.name if h.target_runner else "this machine",
                                resumed=resumed, initiator=who.Initiator(
                                    turn.initiator_kind or who.UNKNOWN, turn.initiator_via or "transfer",
                                    turn.initiator_assurance, user=turn.initiator_user,
                                    contact=turn.initiator_contact, agent_slug=turn.initiator_agent))

        ref = dict(turn.origin_ref or {})
        if h.resume_planned and isinstance(ref.get("handoff"), dict):
            ref["handoff"] = {**ref["handoff"], "cold_prompt": prompt(False)}
        if not Turn.objects.filter(pk=turn.pk, status=Turn.QUEUED).update(
                prompt=prompt(bool(h.resume_planned)), origin_ref=ref):
            return False
        h.save(update_fields=["carry_on", "brief"])
        return True


# ---- a quiet move: parked until someone writes ------------------------------

def _agent_thread(session: Session) -> bool:
    """An agent's own turns drive this session and a later one may continue it: that one
    reaches it by its thread, not as a turn OF the session, so nothing would `wake` it. A
    self-contained turn names no thread (a schedule's fire: `cloud_runner._agent_thread_key`) or
    one of its own (`canopy agent dispatch` sends the turn's idempotency key, which no second
    turn can have), so nothing comes after it but someone writing here, which wakes it."""
    turns = Turn.objects.filter(canopy_session=session, chat_session__isnull=True)
    threads = (((ref or {}).get("thread_key") or (ref or {}).get("thread_id"), key)
               for ref, key in turns.values_list("origin_ref", "idempotency_key"))
    return any(thread and thread != key for thread, key in threads)


def _park(h: SessionHandoff, session: Session, binding: RunnerBinding) -> SessionHandoff:
    """Settle `h` with no turn. The caller holds the locks (`lock_session`)."""
    h.parked_at = h.settled_at = timezone.now()
    h.save(update_fields=["parked_at", "settled_at", "capture_status", "capture_note", "carry_on", "quiet", "brief"])
    # The move is over as far as anyone watching is concerned (`staleness.transferring_q`).
    binding.transferred_at = None
    binding.save(update_fields=["transferred_at", "updated_at"])
    services._merge_metadata(session, {"requested_runner_id": str(h.target_runner_id)})
    # The source may close its task now (`close_due`).
    runner_sync.bump(h.source_runner_id)
    return h


def wake(session_id) -> SessionHandoff | None:
    """Someone writes in this session: its move is not quiet any more. A parked one's
    transfer turn is enqueued now, ahead of their message (`routing.transfer_held_q` holds
    it until that turn starts); one still packing gets its turn when it settles. Called in
    the transaction that writes the message. None when no quiet move is open."""
    quiet = SessionHandoff.objects.filter(session_id=session_id, quiet=True)
    if not quiet.exists():
        return None
    with transaction.atomic():
        lock_session(session_id)
        binding = RunnerBinding.objects.select_for_update().filter(session_id=session_id).first()
        h = quiet.select_for_update().order_by("-created_at").first()
        if h is None:
            return None
        was_parked, h.quiet = h.parked, False
        if not was_parked and h.deadline is not None:
            # Someone waits for it now: the source has as long as for any move they ask for.
            h.deadline = timezone.now() + CAPTURE_WAIT
        h.save(update_fields=["quiet", "deadline"])
        target = h.target_runner
        # Retired for good, or no longer where the session is: the message goes where its
        # routing sends it. (A fleet moves the chat off its retired machine: `fleets.fail_over`.)
        nowhere = (binding is None or target is None or binding.runner_id != target.pk
                   or (target.status == Runner.RETIRED and not target.fleet_id))
        if not was_parked or nowhere:
            return h
        if (h.capture_status == SessionHandoff.CAPTURED
                and not HandoffArchive.objects.filter(handoff=h).exists()):
            h.capture_status = SessionHandoff.FAILED
            h.capture_note = (f"its saved copy was deleted after {ARCHIVE_KEEP.days} days with nobody writing in this "
                              "conversation; no unpushed work was in it")
        binding.transferred_at = timezone.now()
        binding.save(update_fields=["transferred_at", "updated_at"])
        return _launch(h, Session.objects.get(pk=session_id), binding)


def _not_started(session: Session, binding: RunnerBinding, source, *, quiet: bool = False
                 ) -> SessionHandoff | None:
    """The handoff that brought `session` to `source` parked and never put its work in
    there: still parked, or woken with a transfer turn no machine claimed. canopy-web's
    snapshot is then the only copy, and `source` has nothing to pack.

    And, when `source` is itself being emptied (`quiet`), the one that brought a cut-off run
    there, not started yet: its files, and what was to happen with it, go on to where the session
    lands. Not one whose turn a person stopped."""
    if source is None or binding.session_key:
        return None
    h = (SessionHandoff.objects.select_for_update(of=("self",)).filter(session=session)
         .order_by("-created_at").first())
    if h is None or h.target_runner_id != source.pk:
        return None
    if h.parked_at is None:
        return h if quiet and h.carries_on_from_id and (h.turn is None or h.turn.status == Turn.QUEUED) else None
    return h if h.parked or (h.turn is not None and h.turn.claimed_at is None) else None


def _retarget(h: SessionHandoff, *, target, brief: str, user, initiator, to_cli: str,
              quiet: bool) -> SessionHandoff:
    """Point a handoff that never started at `target`, unsettled, so `settle` parks or
    starts it there as it would a new one."""
    if h.turn_id and h.turn.status == Turn.QUEUED:
        turn_close.close_turn(h.turn, Turn.CANCELLED,
                              "cancelled: the session moved on before this machine started it",
                              from_states=[Turn.QUEUED])
    h.target_runner, h.turn, h.settled_at = target, None, None
    h.restore_status, h.resume_planned = "", False
    h.to_cli = to_cli or h.to_cli
    h.want_transcript = h.want_transcript and target.kind == Runner.CLOUD and not h.to_cli
    h.quiet = quiet and target.kind == Runner.CLOUD and not h.carry_on
    if not quiet:
        # Someone's own move: their words, as them.
        h.brief, h.initiator = brief, _initiator_fields(initiator)
        h.requested_by = user if getattr(user, "pk", None) else None
    h.save(update_fields=["target_runner", "turn", "settled_at", "restore_status", "resume_planned",
                          "to_cli", "want_transcript", "quiet", "brief", "initiator", "requested_by"])
    return h


def wake_written() -> int:
    """The clock's net under `wake`: a message that raced its session's parking, or a
    requeued one, is held (`routing.transfer_held_q`) until its transfer starts."""
    waiting = Turn.objects.filter(status=Turn.QUEUED, chat_session__isnull=False)
    n = 0
    for sid in (SessionHandoff.objects.filter(SessionHandoff.parked_q())
                .filter(session_id__in=waiting.values("chat_session_id"))
                .values_list("session_id", flat=True)):
        try:
            n += wake(sid) is not None
        except Exception:  # noqa: BLE001 — one bad row must not stop the rest
            logger.exception("could not wake parked session %s", sid)
    return n


def settle_overdue(now=None) -> int:
    """The off-request clock's job: settle every transfer whose source did not
    answer in time, and drop archives past `ARCHIVE_KEEP`."""
    now = now or timezone.now()
    n = 0
    for h in (SessionHandoff.objects.filter(settled_at__isnull=True, deadline__lte=now)
              .select_related("source_runner")):
        if ((h.quiet or h.carry_on) and h.capture_status == SessionHandoff.PENDING and now - h.created_at < PATIENT_WAIT
                and h.source_runner is not None and h.source_runner.is_reachable):
            continue
        try:
            settle(h)
            n += 1
        except Exception:  # noqa: BLE001 — one bad row must not stop the rest
            logger.exception("could not settle handoff %s", h.pk)
    wake_written()
    settle_superseded()
    fetch_late_clones()
    drop_old_archives(now)
    return n


def undecided_q() -> Q:
    """For SessionHandoff: its snapshot holds work that is on no remote, and nobody has decided about it.
    It is kept until someone does: writing in the session, or restoring it, puts the work back;
    "close it anyway" or deleting the conversation gives it up. Never by time: an idle chat is
    closed after 72 hours, so a limit would delete work its person was never asked about."""
    work = Q(manifest__local_commits__gt=0) | (Q(manifest__files__isnull=False) & ~Q(manifest__files={}))
    for k in ("staged_files", "unstaged_files", "untracked_files", "clones", "held"):
        work |= Q(**{f"manifest__{k}__0__isnull": False})
    return (work & Q(close_forced=False)
            & ~Q(restore_status=SessionHandoff.RESTORED) & ~Q(close_status=SessionHandoff.SUPERSEDED))


def drop_old_archives(now) -> None:
    """Counted from the pack, or from the wake of a parked session (its `settled_at`): a
    restore that has just begun must not lose its snapshot."""
    (HandoffArchive.objects.filter(created_at__lt=now - ARCHIVE_KEEP)
     .exclude(handoff__quiet=False, handoff__settled_at__gte=now - ARCHIVE_KEEP)
     .exclude(handoff__in=SessionHandoff.objects.filter(undecided_q()))
     .delete())
    HandoffArchive.objects.filter(handoff__restore_status=SessionHandoff.RESTORED,
                                  handoff__restored_at__lt=now - RESTORED_KEEP).delete()


# ---- the source's side ----------------------------------------------------

def repack_q(runner) -> Q:
    """`runner`'s tasks KEPT because their work could not be packed, and not yet tried with
    the code it runs now. The packer is that code, so a newer one may manage it; each
    version gets one try, or a pack that cannot work would be asked for on every poll."""
    code_at = dt.datetime.fromtimestamp(runner.code_committed_at or 0, tz=dt.UTC)
    # A pack that failed after the move had gone without it is not FAILED: that move timed out.
    return Q(close_status=SessionHandoff.KEPT) & (
        Q(pack_failed_at__lt=code_at) & ~Q(capture_status__in=(SessionHandoff.CAPTURED, SessionHandoff.NOTHING))
        | Q(capture_status=SessionHandoff.FAILED, pack_failed_at__isnull=True, settled_at__lt=code_at))


def held_here_q() -> Q:
    """KEPT tasks whose work canopy-web holds whole: packed too late to ride the move, still
    stored, nothing named as left behind, not found wanting when it was tried out (`proof`), and no restore
    of it has gone wrong. Their machine may go; the person who decides about the work restores it from
    here (`restore_late`)."""
    whole = ((Q(manifest__skipped__isnull=True) | Q(manifest__skipped=[]))
             & (Q(manifest__clones_left__isnull=True) | Q(manifest__clones_left=[]))
             & (Q(manifest__proof__isnull=True) | Q(manifest__proof__ok=True)))
    return Q(close_status=SessionHandoff.KEPT, capture_status=SessionHandoff.CAPTURED,
             restore_status="", archive__isnull=False) & whole


def sizes(h: SessionHandoff) -> dict:
    """How much its last snapshot holds, for people who may not read the session: counts, no
    names. Null when it was never packed."""
    m = h.manifest
    if not m:
        return {"commits": None, "files": None, "snapshot_bytes": None}
    parts = [m, *(m.get("clones") or [])]
    return {"commits": sum(p.get("local_commits") or 0 for p in parts),
            "files": sum(len(p.get(k) or []) for p in parts
                         for k in ("staged_files", "unstaged_files", "untracked_files")),
            "snapshot_bytes": m.get("bytes")}


def own_work(manifest: dict) -> bool:
    """Does the snapshot hold, or name as left behind, anything that is not on origin?"""
    return any(manifest.get(k) for k in ("local_commits", "staged_files", "unstaged_files",
                                         "untracked_files", "files", "skipped", "clones", "clones_left", "held"))


def due_for(runner) -> list[dict]:
    """What `runner` owes as a SOURCE: snapshots to pack (on time, or late — a box
    that was asleep at the transfer packs when it is back, and one whose pack failed
    tries again on newer code), and tasks to close."""
    #: Still worth packing: never answered, or answered too late to ride the transfer.
    unpacked = (SessionHandoff.PENDING, SessionHandoff.UNREACHABLE, SessionHandoff.TIMED_OUT)
    out = []
    settle_superseded(SessionHandoff.objects.filter(source_runner=runner))
    for h in SessionHandoff.objects.filter(held_here_q(), source_runner=runner):
        if h.manifest and not own_work(h.manifest) and not sensitivity.is_sensitive(h.session):
            # Kept when its pack failed, and packed since: there was nothing of its own in it.
            SessionHandoff.objects.filter(pk=h.pk, close_status=SessionHandoff.KEPT).update(
                close_status=SessionHandoff.PENDING, close_error="")
    rows = (SessionHandoff.objects.filter(source_runner=runner)
            .filter(Q(close_status=SessionHandoff.PENDING) | repack_q(runner))
            .exclude(source_session_key="").order_by("created_at")[:20])
    for h in rows:
        capture = h.capture_status in unpacked or h.close_status == SessionHandoff.KEPT
        if capture or close_due(h):
            out.append({
                "id": str(h.id), "session_id": str(h.session_id),
                "session_key": h.source_session_key, "project": h.source_project,
                "transcript": h.want_transcript, "capture": capture, "close": not capture,
                # Nobody unpacks it before this box may close its copy (`close_due`).
                "prove": capture and (h.quiet or h.settled_at is not None),
                "close_error": h.close_error,
            })
    return out


def close_due(h: SessionHandoff) -> bool:
    """Whether the source may close its task now: the work is somewhere else."""
    if h.close_status != SessionHandoff.PENDING:
        return False
    if task_is_live(h):
        # Some session is bound to this very task now: closing it would close a live
        # conversation, forced or not.
        return False
    if h.close_forced or h.restore_status == SessionHandoff.RESTORED:
        return True
    # A parked session's, or one packed after its transfer went without it: held here, and the source
    # unpacked it to check before it said so (`record_capture` keeps the task when that went wrong).
    return h.capture_status == SessionHandoff.CAPTURED and h.restore_status == ""


def receive_part(h: SessionHandoff, *, part: int, parts: int, data: bytes) -> int:
    """Append one chunk of the archive. Parts arrive in order; part 0 restarts."""
    if not 0 < parts <= MAX_PARTS or not 0 <= part < parts:
        raise ValueError("bad part numbering")
    with transaction.atomic():
        h = SessionHandoff.objects.select_for_update().get(pk=h.pk)
        if h.capture_status == SessionHandoff.CAPTURED:
            raise ValueError("this snapshot was already received")
        if part == 0:
            handoff_store.start(h.pk)
        elif part != h.parts_received:
            raise ValueError(f"expected part {h.parts_received}, got {part}")
        if handoff_store.size(h.pk) + len(data) > MAX_ARCHIVE_BYTES:
            raise ValueError(f"snapshot over the {MAX_ARCHIVE_BYTES // (1024 * 1024)} MB cap")
        handoff_store.append(h.pk, data)
        h.parts_received = part + 1
        h.save(update_fields=["parts_received"])
        return h.parts_received


def record_capture(h: SessionHandoff, *, ok: bool, manifest: dict | None, error: str,
                   nothing: bool = False) -> SessionHandoff:
    """The source's answer. On success the archive must be complete and match the
    manifest's hash; a failure keeps the source's task OPEN (it holds the only
    copy) and says why. `nothing`: the source has no worktree for the session at
    all, so there is no work to lose — the task closes, and the machine is not held
    for it (`runner_leave.owes`)."""
    with transaction.atomic():
        h = SessionHandoff.objects.select_for_update().get(pk=h.pk)
        if h.capture_status == SessionHandoff.CAPTURED:
            return h
        now = timezone.now()
        if ok:
            want = (manifest or {}).get("sha256") or ""
            if not want or handoff_store.sha256(h.pk) != want:
                ok, error = False, "the uploaded snapshot did not match its checksum"
        late = h.settled_at is not None
        if not ok and nothing:
            source = h.source_runner.name if h.source_runner else "the source"
            # Said late too: that move went without its work, and lost none.
            h.capture_status = SessionHandoff.NOTHING
            h.capture_note = (f"{source} had no worktree for this session, so there was no "
                              "unsaved work to carry")[:500]
            if h.close_status == SessionHandoff.PENDING:
                h.close_status, h.close_error, h.closed_at = SessionHandoff.CLOSED, "", now
        elif ok:
            h.capture_status, h.manifest, h.captured_at = SessionHandoff.CAPTURED, manifest, now
            h.capture_note = ("packed after the transfer had already gone without it"
                              if late and not h.parked else "")
            if h.close_status == SessionHandoff.KEPT:
                # Packed at last, after the session moved on without it. Nothing of its own in
                # it: the task may close. Otherwise a person decides.
                if own_work(manifest or {}):
                    h.close_error = ("left open: it holds work that never reached the session. It is packed "
                                     "now: restore it into the session, or close it if it is not needed")
                else:
                    h.close_status, h.close_error = SessionHandoff.PENDING, ""
            elif (late or h.quiet) and h.close_status == SessionHandoff.PENDING and (manifest or {}).get("clones_left"):
                # No restore will say so before the source closes (`close_due`; a quiet move's
                # restore waits for the next message): what was left is only on the source.
                h.close_status, h.close_error = SessionHandoff.KEPT, _left_note(manifest)
            elif ((late or h.quiet) and h.close_status == SessionHandoff.PENDING and own_work(manifest or {})
                  and not ((manifest or {}).get("proof") or {"ok": True}).get("ok")):
                # Nor will a restore say that this snapshot does not unpack. (No `proof`: older runner code.)
                h.close_status = SessionHandoff.KEPT
                h.close_error = ("left open: its saved copy did not give the same work back when it was tried out "
                                 f"({manifest['proof'].get('why')})")[:500]
        else:
            HandoffArchive.objects.filter(handoff=h).delete()
            h.pack_failed_at = now
            if not late:
                h.capture_status = SessionHandoff.FAILED
                h.capture_note = f"{h.source_runner.name if h.source_runner else 'the source'} " \
                                 f"could not pack its work: {error}"[:500]
            # A later try too: newer runner code may fail for another reason, and the first one told nobody that.
            if h.close_status in OPEN_CLOSES:
                h.close_status = SessionHandoff.KEPT
                h.close_error = (f"left open: its work could not be packed ({error}), so this "
                                 "task holds the only copy")[:500]
        h.save()
    if not h.settled_at:
        h = settle(h)
    return h


def _left_note(manifest: dict) -> str:
    left = [f"{str(c.get('why') or 'no reason given')[:160]}: {c.get('path')}" for c in manifest.get("clones_left") or []]
    return f"left open: work in git clones the session made was not carried ({'; '.join(left)})"[:500]


def record_close(h: SessionHandoff, *, ok: bool, error: str) -> SessionHandoff:
    if ok:
        h.close_status, h.close_error, h.closed_at = SessionHandoff.CLOSED, "", timezone.now()
    else:
        # Stays pending: the next tick retries. The reason is what the alert says.
        h.close_error = (error or "the runner could not close it")[:500]
    h.save(update_fields=["close_status", "close_error", "closed_at"])
    return h


# ---- the target's side ----------------------------------------------------

def _missing_said(report: dict) -> str:
    """What a restore says is not exact, as words: people read it in alerts and on the fleet's page.
    `restore_report` keeps every detail."""
    if report.get("error"):
        return str(report["error"])
    rows = report.get("mismatch") or []
    if not isinstance(rows, list):
        return str(rows)
    said = []
    for m in rows:
        why = (m.get("why") or m.get("paths") or m.get("files") or "") if isinstance(m, dict) else ""
        why = ", ".join(str(x) for x in why if isinstance(x, str)) if isinstance(why, list) else str(why)
        said.append(f"{m.get('what')}: {why}" if why else str(m.get("what") if isinstance(m, dict) else m))
    return "; ".join(said) or "it did not say what"


def record_restore(h: SessionHandoff, report: dict) -> SessionHandoff:
    """The target's report. A verified restore lets the source close its task; any
    other outcome keeps it open, because it still holds the work. A verified restore
    that comes after one that failed (`restore_late`) puts a task KEPT for that back to
    pending, so the source closes it and its machine is no longer held."""
    if report.get("ok") and (h.manifest or {}).get("clones") and "clones" not in report:
        # A runner from before clones were carried does not know they are in there.
        report = {**report, "ok": False, "mismatch": [*(report.get("mismatch") or []), {
            "what": "clones", "why": "this machine's runner is too old to restore the session's clones"}]}
    if (report.get("ok") and ((h.manifest or {}).get("scratch") or {}).get("files") and "scratch" not in report):
        report = {**report, "ok": False, "mismatch": [*(report.get("mismatch") or []), {
            "what": "scratch files", "why": "this machine's runner is too old to restore them"}]}
    ok = bool(report.get("ok"))
    if ok:
        status = SessionHandoff.RESTORED
    elif report.get("restored"):
        status = SessionHandoff.MISMATCH
    else:
        status = SessionHandoff.FAILED
    h.restore_status, h.restore_report, h.restored_at = status, report, timezone.now()
    fields = ["restore_status", "restore_report", "restored_at"]
    if not ok and h.close_status == SessionHandoff.PENDING and not h.close_forced:
        h.close_status = SessionHandoff.KEPT
        h.close_error = (f"left open: {h.target_runner.name if h.target_runner else 'the target'} "
                         f"could not restore its work exactly ({_missing_said(report)})")[:500]
        fields += ["close_status", "close_error"]
    elif ok and h.close_status == SessionHandoff.KEPT and not sensitivity.is_sensitive(h.session):
        # The work is in the target now: the source's copy is no longer the only one.
        h.close_status, h.close_error = SessionHandoff.PENDING, ""
        fields += ["close_status", "close_error"]
    with transaction.atomic():
        h.save(update_fields=fields)
        if ok:
            # The source may close its task now (`due_for`).
            runner_sync.bump(h.source_runner_id)
    return h


def late_clones(h: SessionHandoff) -> list[str]:
    """The clones of `h` its target could not put in, by their path on the source, when they are ALL
    that is missing and canopy-web still means to put them in: [] otherwise, a person decides."""
    report, manifest = h.restore_report or {}, h.manifest or {}
    if (h.close_status != SessionHandoff.KEPT or h.capture_status != SessionHandoff.CAPTURED
            or h.restore_status != SessionHandoff.MISMATCH or not report.get("restored") or report.get("error")
            or manifest.get("clones_left") or _late_tries(h) >= LATE_CLONE_TRIES):
        return []
    held = {c.get("path") for c in manifest.get("clones") or []}
    missing = [str(c.get("path")) for c in report.get("clones") or [] if not c.get("ok") and c.get("path") in held]
    said = sorted(str(m.get("what")) for m in report.get("mismatch") or [])
    return missing if missing and said == sorted(f"the clone {p}" for p in missing) else []


def clones_on_their_way(h: SessionHandoff) -> bool:
    """Will `h`'s missing clones go in by themselves at the chat's next turn?"""
    if not late_clones(h) or sensitivity.is_sensitive(h.session) or h.session.content_deleted_at is not None:
        return False
    return (RunnerBinding.objects.filter(session_id=h.session_id, runner__kind=Runner.CLOUD).exists()
            and HandoffArchive.objects.filter(handoff=h).exists())


def late_clones_for(turn) -> list[dict]:
    """What the runner that claimed `turn` puts into its chat's folder before the agent starts. A
    confined turn runs with no repo checkouts, so it carries none. `tries`: how often it may try before
    the agent starts. Every try left in a turn sent for this alone, once in one that somebody waits for."""
    if not turn.chat_session_id or turn.capability:
        return []
    only_this = turn.idempotency_key.startswith(_FETCH_KEY)
    return [{"handoff": h.pk, "paths": late_clones(h), "tries": LATE_CLONE_TRIES - _late_tries(h) if only_this else 1}
            for h in _with_late_clones(turn.chat_session_id)]


def _with_late_clones(session_id) -> list[SessionHandoff]:
    return [h for h in SessionHandoff.objects.filter(
        session_id=session_id, close_status=SessionHandoff.KEPT,
        restore_status=SessionHandoff.MISMATCH).select_related("session") if clones_on_their_way(h)]


def _late_tries(h: SessionHandoff) -> int:
    return int((h.restore_report or {}).get("late_tries") or 0)


_FETCH_KEY = "late-clones:"


def _fetch_key(h: SessionHandoff) -> str:
    return f"{_FETCH_KEY}{h.id.hex}:{_late_tries(h)}"


def fetching_late_clones(h: SessionHandoff, now=None) -> bool:
    """Is `fetch_late_clones` still at work on `h`? No person is asked meanwhile. Not once a turn it
    sent has ended and said nothing, nor past `FETCH_WITHIN` of the machine starting to leave."""
    leave = getattr(h.source_runner, "leave", None) if h.source_runner_id else None
    return (leave is not None and (now or timezone.now()) - leave.started_at < FETCH_WITHIN
            and clones_on_their_way(h)
            and not Turn.objects.filter(idempotency_key=_fetch_key(h))
            .exclude(status__in=list(Turn.NON_TERMINAL)).exists())


def fetch_late_clones() -> int:
    """A machine that is leaving waits for clones that go in at their chat's next turn
    (`clones_on_their_way`), and a finished chat never has one: give it that turn. One for a
    move: the runner makes every try before the agent starts, so the chat is told once whether they
    came. Another only when it reported a try and ended with some left (a runner on older code, or one that
    stopped half way), or the code would not come. One that never reports is not sent again, and the
    alert reaches a person. A chat that was closed is closed again after it."""
    from . import control  # noqa: PLC0415 — cycle: control reaches placement, which imports this module

    _close_again()
    n = 0
    for h in (SessionHandoff.objects.filter(close_status=SessionHandoff.KEPT, restore_status=SessionHandoff.MISMATCH,
                                            source_runner__leave__isnull=False)
              .select_related("session", "requested_by")):
        session = h.session
        if (not clones_on_their_way(h)
                or Turn.objects.filter(chat_session=session, status__in=list(Turn.NON_TERMINAL)).exists()):
            continue
        key = _fetch_key(h)
        if Turn.objects.filter(idempotency_key=key).exists():
            continue
        missing = [p for each in _with_late_clones(session.pk) for p in late_clones(each)]
        try:
            with transaction.atomic():
                opened = control.unarchive_session(session, reason="its code is coming from a leaving machine")
                turn, _ = harness_services.enqueue_turn(
                    session=session, origin=_origin(session), idempotency_key=key,
                    prompt=LATE_CLONES_PROMPT.format(names=_clone_names(missing), missing=_names(missing)),
                    origin_ref={"thread_key": session.runner_binding.thread_key or str(session.id),
                                "chat_session_id": str(session.id)},
                    enqueued_by=h.requested_by,
                    initiator=_canopys(_initiator_from(h.initiator, h.requested_by), h),
                    parent={"session": session})
                if opened:
                    services._merge_metadata(session, {OPENED_FOR_CLONES_KEY: str(turn.pk)})
            n += 1
        except Exception:  # noqa: BLE001 — one bad row must not stop the rest
            logger.exception("could not fetch the late clones of handoff %s", h.pk)
    return n


def _close_again() -> None:
    """Close each chat `fetch_late_clones` opened, once that turn is over, unless someone has written since."""
    from . import control  # noqa: PLC0415 — as in `fetch_late_clones`

    for session in Session.objects.filter(metadata__has_key=OPENED_FOR_CLONES_KEY):
        turn = Turn.objects.filter(pk=session.metadata[OPENED_FOR_CLONES_KEY]).first()
        if turn is not None and turn.status in Turn.NON_TERMINAL:
            continue
        with transaction.atomic():
            session.metadata = {k: v for k, v in session.metadata.items() if k != OPENED_FOR_CLONES_KEY}
            session.save(update_fields=["metadata", "updated_at"])
            if turn is not None and not Turn.objects.filter(chat_session=session, created_at__gt=turn.created_at).exists():
                control.archive_session(session)


def record_late_clones(h: SessionHandoff, report: dict) -> SessionHandoff:
    """How putting them in went (`late_clones_for`). Judged here against what was missing, never by
    the report's own `ok`: only when each one is in does the source get to close its copy."""
    with transaction.atomic():
        h = SessionHandoff.objects.select_for_update(of=("self",)).select_related("session", "target_runner").get(pk=h.pk)
        missing = late_clones(h)
        if not missing:
            return h    # settled meanwhile: closed by a person, or this is a repeat
        old = h.restore_report
        got = {c.get("path"): c for c in report.get("clones") or [] if c.get("path") in missing}
        still = [p for p in missing if (got.get(p) or {}).get("ok") is not True]
        why = {p: (got.get(p) or {}).get("error") or (got.get(p) or {}).get("mismatch")
               or report.get("mismatch") or "nothing was said about it" for p in still}
        merged = {**old, "ok": not still, "late_tries": _late_tries(h) + 1,
                  "clones": [got.get(c.get("path"), c) for c in old["clones"]],
                  "mismatch": [{"what": f"the clone {p}", "why": why[p]} for p in still]}
        if not still:
            return record_restore(h, merged)
        h.restore_report = merged
        h.save(update_fields=["restore_report"])
    return h


def restore_late(h: SessionHandoff, *, user, initiator=None, retried_by=None, reason: str = ""):
    """Put a snapshot that arrived after its transfer settled into the session now:
    a turn on the session's current runner carrying it. Raises ValueError when
    there is nothing to restore, or the session is no longer where it can run."""
    from . import placement  # noqa: PLC0415 — cycle: placement imports this module

    if h.capture_status != SessionHandoff.CAPTURED or not HandoffArchive.objects.filter(
            handoff=h).exists():
        raise ValueError("this handoff holds no snapshot to restore")
    session = h.session
    binding = getattr(session, "runner_binding", None)
    if binding is None or binding.runner_id is None:
        raise ValueError("the session is not on a runner")
    if h.parked and (woken := wake(session.pk)) is not None and woken.turn is not None:
        return woken.turn  # nothing was late: its transfer had only not started
    if Turn.objects.filter(chat_session=session, status__in=list(Turn.NON_TERMINAL)).exists():
        raise RuntimeError("a turn is still queued or running in this session — let it finish")
    source_name = h.source_runner.name if h.source_runner else "the old runner"
    prompt = (f"**{source_name}'s work has arrived.** It was packed after this session "
              f"moved, so the runner now restores it into this session's folder — never over "
              "uncommitted changes or a different file already there. Read its report "
              f"first:\n\n```\n{WAIT_COMMAND}\n```\n\n"
              f"{WAIT_TIMEOUT_NOTE}"
              f"What {source_name} had:\n{describe_work(h.manifest or {})}\n\n"
              "If the report is not `\"ok\": true`, say what it says and wait.\n")
    h.restore_status, h.restore_report = SessionHandoff.PENDING, None
    h.save(update_fields=["restore_status", "restore_report"])
    turn, _ = harness_services.enqueue_turn(
        session=session, origin=_origin(session),
        idempotency_key=f"handoff-restore:{h.id.hex}:{int(timezone.now().timestamp())}",
        prompt=prompt,
        origin_ref={"thread_key": binding.thread_key or str(session.id),
                    "chat_session_id": str(session.id),
                    "handoff": {"id": str(h.id), "resume": False}},
        enqueued_by=user, pinned_runner=binding.runner,
        initiator=_canopys(placement._initiator(initiator, user, "transfer"), h),
        parent={"session": session},
    )
    # Who asked for it: the turn runs as `user`, which for a retry by a box's
    # administrator who may not read the session is the session's own person.
    lifecycle.record(lifecycle.RESTORE_RETRIED, session, by=retried_by or user,
                     handoff=str(h.pk), turn_id=str(turn.pk), reason=reason)
    return turn


def _origin(session) -> str:
    """The product the session's work belongs to (`send.default_origin`) — an ace-web
    session moved to another box is still ace-web work, not canopy chat."""
    from .send import default_origin  # noqa: PLC0415 — cycle: send imports placement, which imports this module

    return default_origin(session)


def summary(h: SessionHandoff) -> dict:
    """The handoff as every reader sees it (API, MCP, the transfer's answer)."""
    m = h.manifest or {}
    return {
        "id": str(h.id), "session_id": str(h.session_id),
        "source_runner": h.source_runner.name if h.source_runner_id else "",
        "target_runner": h.target_runner.name if h.target_runner_id else "",
        "capture_status": h.capture_status, "capture_note": h.capture_note,
        "branch": m.get("branch") or "", "head": m.get("head") or "",
        "local_commits": int(m.get("local_commits") or 0),
        "staged_files": m.get("staged_files") or [], "unstaged_files": m.get("unstaged_files") or [],
        "untracked_files": m.get("untracked_files") or [], "skipped": m.get("skipped") or [],
        "snapshot_bytes": int(m.get("bytes") or 0),
        "transcript_carried": bool(m.get("transcript")), "resume_planned": h.resume_planned,
        "turn_id": str(h.turn_id) if h.turn_id else "",
        "restore_status": h.restore_status, "restore_report": h.restore_report,
        "close_status": h.close_status, "close_error": h.close_error,
        "created_at": h.created_at, "settled_at": h.settled_at,
    }


def content_free_summary(h: SessionHandoff) -> dict:
    """The handoff as someone who may not read its session sees it (a box's administrator
    retrying a restore, `runner_leave.may_retry_restore`): where it stands, never what it
    carried — no file names, branch, notes or restore report."""
    return {
        "id": str(h.id), "session_id": str(h.session_id),
        "source_runner": h.source_runner.name if h.source_runner_id else "",
        "target_runner": h.target_runner.name if h.target_runner_id else "",
        "capture_status": h.capture_status, "restore_status": h.restore_status,
        "close_status": h.close_status, "created_at": h.created_at, "settled_at": h.settled_at,
    }
