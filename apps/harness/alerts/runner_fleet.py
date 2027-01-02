"""Alert source `runner_fleet`: a fleet cannot replace a machine without a person.

`fleet_replacements` says what is wrong in each open replacement's `problem` (its clean
machine never got ready, a session cannot move, AWS refused) and keeps the old machine
until it is settled. One that has stood `STUCK_AFTER` is raised; it resolves itself when the
problem goes. Most are a fault in canopy and the old machine works on meanwhile, so the workspace's
steward agent has it first and hands the fleet's owner only what needs them. With no steward the
owner is told at once.

`problem` is one sentence with counts (it is also the fleet page's line). The alert's
body adds what a person needs to act from the email alone: each session behind a
count — its name, why, a link — and what settles it. Only the fleet owner's own
runners are described; another owner's sessions stay a count (as in `_standing`).
"""
from __future__ import annotations

import datetime as dt
import uuid
from datetime import timedelta

from django.db.models import Q

from apps.attention.alerts import DISMISS, Action, Raise
from apps.workspaces.links import base_url, scoped_path

from ..fleet_replacements import REMEMBER_LATE
from ..machine_names import machine_label, runner_label
from ..models import Runner, RunnerFleet, RunnerFleetReplacement, RunnerLeave

KIND = "runner_fleet"
SEVERITY = "action"
HANDLER = "agent"
PERSON_WITHOUT_STEWARD = True   # a machine nobody is told about is kept, and paid for, for good
CONFIRM_WITHIN = timedelta(hours=2)
CLOSING_ACTION_IDS = ("open", "dismiss")

#: Most problems go by themselves: a machine answers again, a session is closed.
STUCK_AFTER = timedelta(minutes=10)
#: This many machines that never finished starting, within `REMEMBER_LATE`, are raised.
FAILED_STARTS = 2
STARTS = "runner_fleet_starts"
#: Sessions named one by one in the body; any more are counted.
LISTED = 10

KEPT_HOW = ("Open each one and save anything you still need. Then press \"Close it anyway\" on its own alert, "
            "\"An old copy of ... is still open\". The computer is replaced by itself once none is left.")
REFUSED_HOW = ("Fix what each one names, or close the conversation. Then press Replace on this computer's page "
               "to try again.")


def _path(fleet: RunnerFleet) -> str:
    return scoped_path(fleet.workspace_id, f"/settings/topology/fleets/{fleet.pk}")


def _link(session) -> str:
    return f"{base_url()}{scoped_path(session.workspace_id, f'/sessions/{session.pk}')}"


def _listed(lines: list[str]) -> list[str]:
    more = len(lines) - LISTED
    return lines[:LISTED] + ([f"- and {more} more"] if more > 0 else [])


def _details(r: RunnerFleetReplacement) -> str:
    """The fault, and the runner's own words for each old copy it is about: the body has neither."""
    from apps.canopy_sessions.models import SessionHandoff  # noqa: PLC0415 — canopy_sessions imports harness

    if r.status != RunnerFleetReplacement.DRAINING:
        return r.problem
    kept = (SessionHandoff.objects.filter(source_runner__fleet=r.fleet, source_runner__instance_id=r.instance_id,
                                          source_runner__owner_id=r.fleet.owner_id, close_status=SessionHandoff.KEPT)
            .exclude(close_error="").exclude(source_runner__status=Runner.RETIRED).order_by("created_at"))
    return "\n".join([r.problem, *_listed([f"- {h.session_id}: {h.close_error}" for h in kept])])


def _sessions(r: RunnerFleetReplacement) -> str:
    """Each session keeping the machine, on the fleet owner's own runners, and what
    settles it; "" when the problem is not about sessions."""
    from apps.canopy_sessions import alerts_handoff, handoff, runner_leave  # noqa: PLC0415 — canopy_sessions imports harness
    from apps.canopy_sessions.models import Session, SessionHandoff  # noqa: PLC0415 — same cycle
    from apps.canopy_sessions.session_names import session_label  # noqa: PLC0415 — same cycle

    if r.status != RunnerFleetReplacement.DRAINING:
        return ""
    mine = list(Runner.objects.filter(fleet=r.fleet, instance_id=r.instance_id, owner_id=r.fleet.owner_id)
                .exclude(status=Runner.RETIRED).select_related("fleet"))
    if not mine:
        return ""
    parts = []
    kept = [f"- {session_label(h.session)} ({runner_label(h.source_runner)}): "
            f"{alerts_handoff.why_kept(h)}\n  {_link(h.session)}"
            for h in (SessionHandoff.objects.filter(source_runner__in=mine, close_status=SessionHandoff.KEPT)
                      .exclude(handoff.bound_task_q(same_session=True))
                      .select_related("session__agent", "session__created_by", "source_runner__fleet",
                                      "source_runner__fleet_tree")
                      .order_by("created_at")) if not handoff.fetching_late_clones(h)]
    if kept:
        here = machine_label(r.fleet.name, r.instance_id)
        parts.append("\n".join([f"These conversations have work saved only on {here}:", *_listed(kept), "",
                                 KEPT_HOW]))
    refused = []
    for leave in RunnerLeave.objects.filter(runner__in=mine).select_related(
            "runner__fleet", "runner__fleet_tree", "to_runner", "started_by"):
        whys = {s["session_id"]: s["why"] for s in runner_leave.report(leave)["sessions"]
                if s["state"] == RunnerLeave.REFUSED}
        for s in (Session.objects.filter(pk__in=list(whys)).select_related("agent", "created_by")
                  .order_by("created_at")):
            refused.append(f"- {session_label(s)} ({runner_label(leave.runner)}): "
                           f"{whys.get(str(s.pk)) or 'it cannot move'}\n  {_link(s)}")
    if refused:
        parts.append("\n".join(["These conversations cannot move to another computer:", *_listed(refused), "", REFUSED_HOW]))
    return "\n\n".join(parts)


def _body(r: RunnerFleetReplacement) -> str:
    """What it means and what settles it; the fleet's own words for the fault are `details`."""
    lead = "It keeps working until it is replaced, so nothing is broken yet."
    detail = _sessions(r)
    return f"{lead}\n\n{detail}" if detail else f"{lead} Ask your agent to find out what is in the way."


def _failing_starts(now) -> list[Raise]:
    """One machine that never finished starting is removed and replaced by itself. Several in
    a day are one cause that will not go away by itself."""
    out = []
    for fleet in RunnerFleet.objects.filter(status=RunnerFleet.ACTIVE).exclude(unjoined={}):
        late = {i: e["late"] for i, e in fleet.unjoined.items()
                if e.get("late") and now - dt.datetime.fromisoformat(e["late"]) < REMEMBER_LATE}
        if len(late) < FAILED_STARTS:
            continue
        out.append(Raise(
            subject_key=f"{STARTS}:{fleet.pk}", workspace=fleet.workspace_id,
            title=f"New shared computers keep failing to start: {fleet.name}", url=_path(fleet),
            scopes=(f"workspace:{fleet.workspace_id}",),
            body=(f"{len(late)} new computers did not finish starting in the last day. Canopy removes each one and "
                  "starts another, and the computers already running keep working. But they may get busy, because "
                  "no new one can help. Ask your agent to find out why."),
            details=("never joined: " + ", ".join(sorted(late)) + ". Each one's boot log is in canopy-web's own log: "
                     'search it for "never finished starting"'),
            fingerprint="failing",
            ask=f"New computers for {fleet.name} keep failing to start."))
    return out


def reconcile(now) -> list[Raise]:
    rows = (RunnerFleetReplacement.objects
            .filter(Q(status__in=RunnerFleetReplacement.OPEN) & ~Q(problem=""),
                    problem_since__lte=now - STUCK_AFTER, fleet__status=RunnerFleet.ACTIVE)
            .select_related("fleet"))
    return [Raise(
        subject_key=f"{KIND}:{r.pk}", workspace=r.fleet.workspace_id,
        title=f"A shared computer cannot be replaced: {machine_label(r.fleet.name, r.instance_id)}",
        url=_path(r.fleet), scopes=(f"workspace:{r.fleet.workspace_id}",), body=_body(r), details=_details(r),
        # The wording may carry a count that moves: what started it is the fact.
        fingerprint=f"{r.status}:{r.problem_since.isoformat()}",
        ask=f"{r.fleet.name} cannot replace one of its computers without you.") for r in rows] + _failing_starts(now)


def _fleet_of(alert) -> RunnerFleet | None:
    prefix, _, pk = alert.subject_key.partition(":")
    try:
        pk = uuid.UUID(pk)
    except ValueError:
        return None
    if prefix == STARTS:
        return RunnerFleet.objects.filter(pk=pk).first()
    row = RunnerFleetReplacement.objects.select_related("fleet").filter(pk=pk).first() if prefix == KIND else None
    return row.fleet if row else None


def default_person(alert):
    """The fleet's owner, who alone can act on the fleet."""
    fleet = _fleet_of(alert)
    return fleet.owner if fleet is not None else None


def actions(alert, user) -> list[Action]:
    fleet = _fleet_of(alert)
    if fleet is None or getattr(user, "pk", None) != fleet.owner_id:
        return []
    return [Action("open", "See these computers", True, href=_path(fleet)), DISMISS]


def perform(alert, user, action_id) -> None:
    """`open` is a link and `dismiss` is the framework's; nothing runs here."""
    raise ValueError(f"{KIND} has no handler for {action_id!r}")
