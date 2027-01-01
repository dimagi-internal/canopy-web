"""Alert source `transfer_left_open`: a transferred session's task is still open
on the box it left (`handoff.py`).

Two ways that happens, both worth a person's eye:

* the close FAILED — the runner tried and emdash refused ("still in the sidebar
  after the delete"); it keeps retrying, and this says why it has not worked;
* the task was KEPT on purpose — the work could not be packed, or the target
  could not restore it exactly, or the conversation is sensitive — so that task
  holds the only copy of the work and canopy will not delete it unasked.

One kept only for git clones that did not come across is not raised at first: they go in at the
chat's next turn and the task closes itself (`handoff.clones_on_their_way`). It is raised when that
keeps failing, when nobody has written in the chat for `LATE_QUIET`, or when its machine is leaving
and canopy could not fetch them itself (`handoff.fetching_late_clones`).

A closed session's work that could not be saved when its machine was being replaced
(`closed_work.py`) is raised here too, to the person whose work it is, with the time that machine
goes whatever is on it.

A failed close otherwise sits in `close_error`, which nothing reads, and the
person archives the ghosts by hand. "Close it anyway"
forces the close; Dismiss is for a task someone already dealt with.
"""
from __future__ import annotations

import datetime as dt
import uuid

from django.db.models import Q
from django.utils import timezone

from apps.attention.alerts import DISMISS, Action, Raise
from apps.harness.machine_names import runner_label
from apps.harness.models import Runner
from apps.harness.runners import can_administer_runner
from apps.workspaces.links import scoped_path

from . import access, closed_work, handoff
from .models import SessionHandoff
from .session_names import session_label

KIND = "transfer_left_open"
SEVERITY = "action"
HANDLER = "agent"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("close", "dismiss")
#: Older than this, a left-open task is history, not a to-do.
WINDOW = dt.timedelta(days=14)
#: How long clones may wait for the chat's next turn before its person is told. Inside `WINDOW`.
LATE_QUIET = dt.timedelta(days=10)


def _left_open(now):
    # Past `WINDOW` a left-open task is history — unless its box is leaving: `runner_leave.owes`
    # counts a kept task however old, so it holds that machine, and this alert's "Close it
    # anyway" is the only way to let it go (the fleet's alert sends the person here).
    return (SessionHandoff.objects
            .filter(Q(created_at__gte=now - WINDOW)
                    | Q(close_status=SessionHandoff.KEPT, source_runner__leave__isnull=False))
            .filter(Q(close_status=SessionHandoff.KEPT)
                    | (Q(close_status=SessionHandoff.PENDING) & ~Q(close_error="")))
            .select_related("session__agent", "session__created_by", "work_of", "source_runner__fleet", "source_runner__leave",
                            "target_runner"))


def _body(h, source: str) -> str:
    """What happened, whether anything is wrong, and what leaving it does: the person cannot
    open a shared computer's folder, so they are never told to go and look in it. What stayed
    behind is said by kind, not by name: an administrator who may not read the chat sees this."""
    if h.closed_session and h.close_status == SessionHandoff.KEPT:
        return _closed_body(h, source)
    moved = "This chat moved to another computer and carries on there."
    if h.close_status == SessionHandoff.PENDING:
        return (f"{moved} Canopy tried to close the old copy on {source} and could not. It keeps trying, "
                "so you can leave this.")
    if handoff.clones_on_their_way(h):
        return (f"{moved} Some code it had been working on is still to come across. The next message you send in "
                f"that chat brings it, and the old copy on {source} then closes by itself. If you no longer need "
                "that code, close the old copy.")
    code_only = _only_code(h)
    what = ("Some code it had been working on did not copy across" if code_only else
            "Some of its files may not have copied across" if h.capture_status == SessionHandoff.CAPTURED else
            "Its files were not copied across")
    # What the box's disk sweep does (`runner/ec2/cloud_runner.py::_unsaved_git_work`): an idle
    # chat's folder goes in time, unless it holds git work that is nowhere else.
    leave = ("If you are not sure, leave it: canopy keeps code that is saved nowhere else." if code_only else
             "Leaving it breaks nothing: canopy keeps code that is saved nowhere else, but a shared computer "
             "clears other files in time.")
    return (f"{moved} {what}, so the old copy on {source} was kept.{_at_stake(h) if code_only else ''} If you know that chat's earlier work "
            f"is finished or saved elsewhere, close the old copy. {leave}")


def _closed_body(h, source: str) -> str:
    """A closed session's work that is only on a machine being replaced: until when, and what to do."""
    until = closed_work.keeps_until(h)
    if timezone.now() >= until or h.source_runner is None or h.source_runner.status == Runner.RETIRED:
        return (f"This session was closed, and its files on {source} could not be saved when that computer was "
                "replaced. canopy no longer keeps the computer for them, so work that was only there is lost. If "
                "something is missing, ask for it again in the session.")
    return (f"This session is closed, but its folder on {source} holds, or may hold, work that was never pushed, and "
            f"canopy could not save a copy. That computer is being replaced. canopy keeps it until "
            f"{until:%-d %B, %H:%M} UTC, and then it goes with whatever is on it. To keep the work, write in the "
            "session before then and ask for it to be pushed. If nothing there is needed, close the old copy and the "
            "computer goes sooner.")


def _at_stake(h) -> str:
    """How much the clones that did not come across held, in numbers: no names (`_body`)."""
    missing = {c.get("path") for c in (h.restore_report or {}).get("clones") or [] if not c.get("ok")}
    rows = [c for c in (h.manifest or {}).get("clones") or [] if c.get("path") in missing]
    saves = sum(int(c.get("local_commits") or 0) for c in rows)
    files = sum(len(c.get(k) or []) for c in rows for k in ("staged_files", "unstaged_files", "untracked_files"))
    parts = [f"{n} {one if n == 1 else many}" for n, one, many in (
        (saves, "saved change", "saved changes"), (files, "file still being edited", "files still being edited")) if n]
    return f" When the chat moved, that code had {' and '.join(parts)} not yet on GitHub." if parts else ""


def _only_code(h) -> bool:
    """Is a git clone the session made the only thing that did not come across?"""
    whats = [str(m.get("what") or "") for m in (h.restore_report or {}).get("mismatch") or []]
    return bool(whats) and all(w.startswith(("the clone ", "clones ")) for w in whats)


def why_kept(h) -> str:
    """Why this old copy is kept, for another alert's list. The runner's own words, with paths and
    commit ids, are this alert's `details`."""
    if _only_code(h):
        return f"some code it had been working on did not copy across.{_at_stake(h)}"
    # `handoff` says what happened, then the runner's words in brackets.
    return h.close_error.partition(" (")[0] or "left open: it holds the only copy of its work"


def reconcile(now) -> list[Raise]:
    # A task the session came back into is its live one: settle it, never offer to close it.
    handoff.settle_superseded()
    out = []
    for h in _left_open(now):
        leaving = h.source_runner_id and hasattr(h.source_runner, "leave")
        if not leaving and now - (h.restored_at or h.created_at) < LATE_QUIET and handoff.clones_on_their_way(h):
            continue
        if handoff.fetching_late_clones(h, now):
            continue
        # Named for the person who acts: the session's agent and who started it, and a fleet
        # machine as "fleet · machine 045459" (the task key and the runner's full name are
        # exact but say nothing; the key stays in the body).
        source = runner_label(h.source_runner) if h.source_runner_id else "the old computer"
        what = session_label(h.session)
        what = f"a {what[2:]}" if what.startswith("A ") else what   # mid-sentence
        failed = h.close_status == SessionHandoff.PENDING
        out.append(Raise(
            subject_key=f"handoff:{h.pk}",
            workspace=h.session.workspace_id,
            title=(f"Unsaved work of {what} is on a computer being replaced" if h.closed_session and not failed
                   else f"An old copy of {what} will not close" if failed
                   else f"An old copy of {what} is still open"),
            url=scoped_path(h.session.workspace_id, f"/sessions/{h.session_id}"),
            scopes=(f"workspace:{h.session.workspace_id}",
                    *([f"runner:{h.source_runner_id}"] if h.source_runner_id else []),
                    *([f"agent:{h.session.agent.slug}"] if h.session.agent_id else [])),
            body=_body(h, source),
            details="\n".join(x for x in (h.close_error,
                                           f"Its task there: {h.source_session_key}" if h.source_session_key else "")
                            if x),
            # Raised anew when the machine is let go: what it says is then another thing.
            fingerprint=(f"{h.close_status}:{h.close_error}"
                         + (":gone" if h.closed_session and now >= closed_work.keeps_until(h) else "")),
        ))
    return out


def _handoff_of(alert):
    kind, _, pk = alert.subject_key.partition(":")
    if kind != "handoff":
        return None
    try:
        pk = uuid.UUID(pk)
    except ValueError:
        return None
    return SessionHandoff.objects.filter(pk=pk).select_related("session", "source_runner").first()


def _may_act(user, h) -> bool:
    if h.source_runner_id and can_administer_runner(user, h.source_runner):
        return True
    return access.can_write(user, h.session)


def default_person(alert):
    """Whoever started the session: they know what was in it."""
    h = _handoff_of(alert)
    return (h.work_of or h.session.created_by) if h is not None else None


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    h = _handoff_of(alert)
    if h is None or not _may_act(user, h):
        return []
    label = "Try closing it again" if h.close_status == SessionHandoff.PENDING else "Close it anyway"
    return [Action("close", label, True), DISMISS]


def perform(alert, user, action_id) -> None:
    """`close` asks the source to close the task now, whatever it holds — the
    person has looked. The alert resolves once the runner reports it closed."""
    if action_id != "close":
        raise ValueError(f"{KIND} has no handler for {action_id!r}")
    h = _handoff_of(alert)
    if h is None or h.close_status not in (SessionHandoff.PENDING, SessionHandoff.KEPT):
        raise ValueError("That task is no longer open; nothing was changed.")
    if handoff.task_is_live(h):
        # The session (or another) is bound to this very task now: "close it" would
        # close the live conversation. Settle the row instead of closing anything.
        handoff.settle_superseded(SessionHandoff.objects.filter(pk=h.pk))
        raise ValueError("That task is a live session's task now, so it was not closed; "
                         "nothing was changed.")
    h.close_status, h.close_forced, h.close_error = SessionHandoff.PENDING, True, ""
    h.save(update_fields=["close_status", "close_forced", "close_error"])
