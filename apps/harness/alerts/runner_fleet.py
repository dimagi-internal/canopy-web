"""Alert source `runner_fleet`: a fleet cannot replace a machine without a person.

`fleet_replacements` says what is wrong in each open replacement's `problem` (its clean
machine never got ready, a session cannot move, AWS refused) and keeps the old machine
until it is settled. One that has stood `STUCK_AFTER` is raised to the fleet's owner, who
alone can act on the fleet; it resolves itself when the problem goes.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

from django.db.models import Q

from apps.attention.alerts import DISMISS, Action, Raise
from apps.workspaces.links import scoped_path

from ..models import RunnerFleet, RunnerFleetReplacement

KIND = "runner_fleet"
SEVERITY = "action"
CONFIRM_WITHIN = timedelta(hours=2)
CLOSING_ACTION_IDS = ("open", "dismiss")

#: Most problems go by themselves: a machine answers again, a session is closed.
STUCK_AFTER = timedelta(minutes=10)


def _path(fleet: RunnerFleet) -> str:
    return scoped_path(fleet.workspace_id, f"/settings/topology/fleets/{fleet.pk}")


def reconcile(now) -> list[Raise]:
    rows = (RunnerFleetReplacement.objects
            .filter(Q(status__in=RunnerFleetReplacement.OPEN) & ~Q(problem=""),
                    problem_since__lte=now - STUCK_AFTER, fleet__status=RunnerFleet.ACTIVE)
            .select_related("fleet"))
    return [Raise(
        subject_key=f"{KIND}:{r.pk}", workspace=r.fleet.workspace_id,
        title=f"Fleet {r.fleet.name} cannot replace {r.instance_id}",
        url=_path(r.fleet), scopes=(f"workspace:{r.fleet.workspace_id}",), body=r.problem,
        # The wording may carry a count that moves: what started it is the fact.
        fingerprint=f"{r.status}:{r.problem_since.isoformat()}",
        handler_user=r.fleet.owner_id,
        ask=f"Fleet {r.fleet.name} cannot replace one of its machines without you.") for r in rows]


def _row_of(alert):
    prefix, _, pk = alert.subject_key.partition(":")
    try:
        pk = uuid.UUID(pk)
    except ValueError:
        return None
    return (RunnerFleetReplacement.objects.select_related("fleet").filter(pk=pk).first()
            if prefix == KIND else None)


def actions(alert, user) -> list[Action]:
    row = _row_of(alert)
    if row is None or getattr(user, "pk", None) != row.fleet.owner_id:
        return []
    return [Action("open", "Open fleet", True, href=_path(row.fleet)), DISMISS]


def perform(alert, user, action_id) -> None:
    """`open` is a link and `dismiss` is the framework's; nothing runs here."""
    raise ValueError(f"{KIND} has no handler for {action_id!r}")
