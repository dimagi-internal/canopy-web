"""A used machine of a fleet is emptied and deleted, never stopped and kept, so nothing a
turn left on its disk outlives it (`RunnerFleetReplacement`, one row per machine going).

Why a machine goes: it has been in service `RunnerFleet.rotate_after_hours` (AGE), a person
asked (ASKED), the fleet no longer needs it (IDLE, above `min_members`: nothing to do for
`RUNNER_IDLE_STOP_S`, or for that long another machine could have run its work too, `spare`), or
it never finished starting (UNJOINED, `never_joined`). AWS calls a machine "in service" an hour
after it started whether or not canopy ever heard from it, so AWS's word is never proof that one
works. Such a machine has nothing on it, goes first, and is counted as no help to waiting work.

`step` advances ONE machine of a fleet at a time, from the scaler's tick (`fleets.tick_fleet`):

* **waiting**: due or asked for, and its turn has not come. It starts when the fleet has room
  for one machine more, and not while another is coming or going, or the fleet is held.
* **starting**: the group was asked for one machine more (AWS takes the spare from the warm
  pool: one already set up that has never done work). It counts only when ready for EVERY tree
  the old one serves (`not_ready`). Until then the old one works on, untouched: one that never
  gets ready is a `problem` after `READY_WITHIN`, and nothing else is replaced meanwhile.
  Ready includes CURRENT: a spare wakes on whatever code it had when it was stopped, so a
  runner behind the deployed runner code or the canopy release (`behind`) is "updating to
  current code" (asked to, `_ask_to_update`), and a `problem` after `UPDATE_WITHIN`.
  An IDLE machine skips this: its sessions go to a machine already in service.
* **draining**: every runner on the old machine is leaving for the new machine's runner of the
  same tree and owner (`canopy_sessions.runner_leave`, with the fleet's `drain_minutes`), as
  the owner of those runners. It ends only when every leave is `done`. A session that cannot
  move keeps the machine, as a `problem`; asking again retries it. When all that is left is work a
  person must decide about, or runs that canopy does not stop (`_only_long_runs`), the machine is
  **set aside** after `GIVE_UP_AFTER`: kept as it is, while the next one is replaced. What still
  runs on it moves when it ends, to whichever machine has taken over by then (`_follow`). It still
  counts among `max_members`, so enough of them stop it all.
* **deleting**: `_take_out`. Then AWS terminates it with its disk, and the row is **done** once
  the instance has left the group.

**AWS can only remove the machine that was emptied.** Every machine is protected from
scale-in; `_take_out` lifts the one's protection and lowers the desired capacity by one, only
while the group is settled (as many in service as desired, none coming) and every other
machine is seen protected. canopy-web needs no more than the two permissions it has
(`SetDesiredCapacity`, `SetInstanceProtection`), and cannot terminate an instance itself.

A group that puts used machines back in its warm pool (`ReuseOnScaleIn`) would keep the disk
this exists to delete, so nothing is replaced or removed until `fleet.sh up` has updated it
(`RunnerFleet.group_problem`).
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass, field

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.events import activity

from . import canopy_release, capacity, fleet_minutes, low_disk
from .models import FleetHold, Runner, RunnerDeviceKey, RunnerFleet, RunnerFleetReplacement, RunnerLeave, Turn
from .routing import EXECUTING
from .runner_vault_diagnosis import proving_key

logger = logging.getLogger(__name__)

Row = RunnerFleetReplacement

#: A machine that is not ready this long after it was asked for is a problem. A spare takes
#: minutes; one built from nothing up to about 40.
READY_WITHIN = dt.timedelta(minutes=90)
#: A machine no runner has joined from this long after the scaler first saw it never will: its
#: first boot failed. Inside the hour AWS holds it for, so its console still has that boot's log.
START_WITHIN = dt.timedelta(minutes=50)
#: How long one that never joined is remembered after it is gone (the alert counts them).
REMEMBER_LATE = dt.timedelta(hours=24)
#: A machine in service whose runners are still behind the deployed code this long after it
#: was asked for is a problem: a spare's updater runs within minutes of being asked (and its
#: boot holds it out of service until it has, `cloud_runner.fleet_ready_main`).
UPDATE_WITHIN = dt.timedelta(minutes=15)
#: The words `not_ready` uses for a runner that is up but behind (`behind`).
UPDATING = "updating to current code"
#: Work that outlives the time limit by this much is a problem (a stop takes up to ten
#: minutes to be given up on; what is never stopped may run for hours).
DRAIN_GRACE = dt.timedelta(minutes=20)
#: An instance AWS has not deleted this long after it was asked to is a problem.
DELETE_WITHIN = dt.timedelta(minutes=30)

REUSES = ("its Auto Scaling group still keeps used machines in the warm pool: run fleet.sh up "
          "once to update it. Until then no machine is replaced or removed")


class ReplacementRefused(ValueError):
    """What was asked cannot be done; the message says why."""


@dataclass
class View:
    """One tick's view of a fleet, made by `fleets.tick_fleet`."""

    fleet: RunnerFleet
    aws: object
    group: dict
    #: Every joined machine in the group, with its live runners.
    machines: dict[str, list[Runner]]
    #: {runner pk: `fleets.Facts`}
    facts: dict
    #: Work waits that the machines in service have not taken.
    starving: bool
    now: dt.datetime
    #: {instance id: `capacity.Room`}
    rooms: dict = field(default_factory=dict)

    @property
    def in_service(self) -> dict[str, list[Runner]]:
        return {i: self.machines.get(i, []) for i in service_ids(self.group)}

    def settled(self) -> bool:
        """The group has exactly what it was asked for: nothing coming, nothing to remove."""
        rows = [i["lifecycle"] for i in self.group["instances"] if not i["lifecycle"].startswith("Warmed:")]
        return (all(x == "InService" or x.startswith("Terminat") for x in rows)
                and rows.count("InService") == self.group["desired"])


def service_ids(group: dict) -> list[str]:
    return [i["id"] for i in group["instances"] if i["lifecycle"] == "InService"]


# ── asking ──────────────────────────────────────────────────────────────────

def ask(fleet: RunnerFleet, instance_id: str, user) -> Row:
    """Replace this machine as soon as its turn comes. Asking again for one that is being
    emptied tries again what could not move."""
    if fleet.status != RunnerFleet.ACTIVE:
        raise ReplacementRefused(f"fleet {fleet.name} is {fleet.status}")
    members = fleet.members.exclude(status=Runner.RETIRED).filter(instance_id=instance_id)
    if not members.exists():
        raise ReplacementRefused(f"{instance_id} is not a machine of fleet {fleet.name}")
    if not members.exclude(power__in=[Runner.POWER_STOPPED, Runner.POWER_WAKING]).exists():
        raise ReplacementRefused(f"{instance_id} is a spare that has never done work, or is coming or going: "
                                 "there is nothing to replace")
    try:
        with transaction.atomic():
            row, made = Row.objects.get_or_create(
                fleet=fleet, instance_id=instance_id, status__in=Row.OPEN,
                defaults={"status": Row.WAITING, "reason": Row.ASKED, "asked_by": user})
    except IntegrityError:  # two people at once
        return Row.objects.get(fleet=fleet, instance_id=instance_id, status__in=Row.OPEN)
    if not made and row.status == Row.DRAINING:
        with transaction.atomic():
            row = Row.objects.select_for_update().get(pk=row.pk)
            if row.status == Row.DRAINING:
                _start_leaves(row, again=True)
                _say(row, timezone.now(), note="trying again what could not move", problem="")
                row.save()
    return row


def cancel(row: Row) -> Row:
    """Stop: the machine stays and takes work again. What already moved stays moved, and a
    clean machine that was started stays until the fleet no longer needs it."""
    with transaction.atomic():
        row = Row.objects.select_for_update().get(pk=row.pk)
        if row.status not in Row.OPEN:
            return row
        if row.status == Row.DELETING:
            raise ReplacementRefused(f"{row.instance_id} is empty and already being deleted")
        _cancel_leaves(row)
        _end(row, Row.CANCELLED, timezone.now())
    return row


def _cancel_leaves(row: Row) -> None:
    from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — canopy_sessions imports harness

    for leave in RunnerLeave.objects.filter(runner_id__in=row.leaves).select_related("runner"):
        _tally(row, leave, runner_leave.report(leave))
        runner_leave.cancel(leave.runner)
    row.leaves = []


def _end(row: Row, status: str, now: dt.datetime) -> None:
    row.status, row.ended_at, row.note, row.problem, row.problem_since = status, now, "", "", None
    row.save()


def _say(row: Row, now: dt.datetime, *, note: str = "", problem: str = "") -> None:
    """Where it stands. A problem is kept in the row's history when it changes."""
    row.note, problem = note[:500], problem[:500]
    if problem and problem != row.problem:
        row.problems = [*row.problems, {"at": now.isoformat(), "problem": problem}][-50:]
        logger.warning("fleet %s: replacing %s: %s", row.fleet.name, row.instance_id, problem)
    row.problem_since = (row.problem_since or now) if problem else None
    row.problem = problem


# ── the tick ────────────────────────────────────────────────────────────────

def emptying(fleet: RunnerFleet) -> set[str]:
    """The machine being emptied, if one is: it takes nothing new."""
    return set(fleet.replacements.filter(status__in=[Row.DRAINING, Row.DELETING]).values_list("instance_id", flat=True))


def going(fleet: RunnerFleet) -> set[str]:
    """The emptied machines AWS was told to delete: the tick leaves their protection off and
    gives them no work while they are still in the group."""
    return set(fleet.replacements.filter(status=Row.DELETING).values_list("instance_id", flat=True))


def floor(fleet: RunnerFleet, lost: int = 0) -> int:
    """The fewest machines the group must be asked for: while one is being replaced, one more
    than `min_members`, or AWS would refuse to go down to it when the old one is empty. The
    `lost` ones that never joined are not among the machines the fleet has."""
    extra = (fleet.replacements.filter(status__in=[Row.STARTING, Row.DRAINING])
             .exclude(reason__in=[Row.IDLE, Row.UNJOINED]).count())     # more than one only when some are set aside
    return min(fleet.max_members, fleet.min_members + extra + lost)


def never_joined(fleet: RunnerFleet, group: dict) -> list[str]:
    """The machines AWS counts as the fleet's own (in service, or on their way there) that
    started too long ago for canopy still to hear from them."""
    gone = going(fleet)
    return [i["id"] for i in group["instances"]
            if (fleet.unjoined.get(i["id"]) or {}).get("late") and i["id"] not in gone
            and not i["lifecycle"].startswith(("Warmed:", "Terminat"))]


def note_unjoined(fleet: RunnerFleet, group: dict, now: dt.datetime) -> list[str]:
    """Keep `RunnerFleet.unjoined`. Returns the machines that became late on this tick."""
    was = fleet.unjoined or {}
    here = {i["id"] for i in group["instances"] if not i["lifecycle"].removeprefix("Warmed:").startswith("Terminat")}
    # Any runner, retired ones too: a machine that did join may hold work, and is not this case.
    joined = set(fleet.members.filter(instance_id__in=here | set(was)).values_list("instance_id", flat=True))
    late, out_ = [], {}
    for iid in sorted(here - joined):
        entry = dict(was.get(iid) or {"since": now.isoformat()})
        if "late" not in entry and now - dt.datetime.fromisoformat(entry["since"]) >= START_WITHIN:
            entry["late"] = now.isoformat()
            late.append(iid)
        out_[iid] = entry
    for iid, entry in was.items():
        if iid not in here and iid not in joined and entry.get("late") \
                and now - dt.datetime.fromisoformat(entry["late"]) < REMEMBER_LATE:
            out_[iid] = entry
    if out_ != was:
        fleet.unjoined = out_
        RunnerFleet.objects.filter(pk=fleet.pk).update(unjoined=out_)
    return late


def track(fleet: RunnerFleet, group: dict, members: list[Runner], now: dt.datetime) -> None:
    """Keep `in_service_since` and `group_problem`. Machines already in service when the
    fleet is first tracked have been since they joined, as near as anyone knows."""
    joined = {}
    for m in members:
        joined[m.instance_id] = min(joined.get(m.instance_id, m.paired_at), m.paired_at)
    was = fleet.in_service_since or {}
    since = {i: was.get(i) or (now if was else joined.get(i, now)).isoformat() for i in service_ids(group)}
    problem = REUSES if group.get("reuses") else ""
    if since != was or problem != fleet.group_problem:
        fleet.in_service_since, fleet.group_problem = since, problem
        RunnerFleet.objects.filter(pk=fleet.pk).update(in_service_since=since, group_problem=problem)


def step(view: View) -> tuple[list[str], bool]:
    """Advance the fleet's one replacement, or start the next. (what it did, whether it
    changed the group's size, so the tick must not size it again)."""
    fleet, now = view.fleet, view.now
    with transaction.atomic():
        # One tick at a time, if two web tasks overlap. `no_key`: a drain that writes a member's row
        # twice has PostgreSQL check that its fleet exists as it commits, which a full row lock
        # stops, while this tick may be waiting for that drain's leave (`_cancel_leaves`): a deadlock.
        if not RunnerFleet.objects.select_for_update(skip_locked=True, of=("self",), no_key=True).filter(
                pk=fleet.pk).exists():
            return [], True
        here = {i["id"] for i in view.group["instances"]}
        active = fleet.replacements.select_for_update(of=("self",)).filter(status__in=Row.ACTIVE)
        row = active.filter(set_aside=False).first()
        if row is not None:
            row.fleet = fleet
            return _ACTIVE[row.status](view, row, here)
        for row in active.order_by("created_at"):
            # Settled since? Only between two others: deleting it changes the group's size.
            row.fleet, row.set_aside = fleet, False
            did = _draining(view, row, here)
            if not row.set_aside:
                return did
        if (lost := [i for i in never_joined(fleet, view.group) if i in view.in_service]) and not fleet.group_problem:
            row = (fleet.replacements.filter(instance_id=lost[0], status=Row.WAITING).first()
                   or Row(fleet=fleet, instance_id=lost[0]))
            row.fleet, row.reason, row.status, row.started_at = fleet, Row.UNJOINED, Row.DRAINING, now
            return _remove_unjoined(view, row)
        _note_due(view)
        waiting = list(fleet.replacements.filter(status=Row.WAITING).order_by("created_at"))
        # One the others can stand in for goes first: that frees a place for the next one's
        # replacement, and needs no machine of its own.
        for row in sorted(waiting, key=lambda r: not _stand_in(view, r.instance_id)):
            row.fleet = fleet
            if row.instance_id not in here:
                _end(row, Row.GONE, now)
                continue
            if row.instance_id not in view.in_service:
                continue
            done = _start(view, row)
            if done is not None:
                return done
            break  # the next one waits behind it
        return _remove_idle(view)


def _note_due(view: View) -> None:
    """Queue each machine that has reached the fleet's age, oldest first. One a person
    paused is theirs to deal with, and one whose replacement they cancelled is left for
    that long again. The scaler's own change of mind about an IDLE one says nothing about
    its age: it is due all the same, but one that could not be emptied is left for
    `TRY_AGAIN_AFTER`."""
    fleet, now = view.fleet, view.now
    if not fleet.rotate_after_hours or fleet.group_problem:
        return
    cutoff = now - dt.timedelta(hours=fleet.rotate_after_hours)
    taken = _gave_up(view) | set(
        fleet.replacements.filter(Q(status__in=Row.OPEN)
                                  | Q(status=Row.CANCELLED, ended_at__gt=cutoff) & ~Q(reason=Row.IDLE))
        .values_list("instance_id", flat=True))
    since = {i: dt.datetime.fromisoformat(at) for i, at in fleet.in_service_since.items()}
    for iid in sorted(since, key=since.get):
        if since[iid] <= cutoff and iid not in taken and not any(r.paused for r in view.machines.get(iid, [])):
            Row.objects.create(fleet=fleet, instance_id=iid, reason=Row.AGE)


def _start(view: View, row: Row) -> tuple[list[str], bool] | None:
    """Start on a waiting machine, or say why not yet (None)."""
    fleet, desired, now = view.fleet, view.group["desired"], view.now
    why, problem = "", ""
    if fleet.group_problem:
        why = problem = fleet.group_problem
    elif FleetHold.is_held():
        why = "the runner fleet is held: nothing could carry on with what moved"
    elif not view.settled():
        why = "another machine is coming or going"
    elif held := _held_work(view.in_service[row.instance_id]):
        why = held
    elif to := _stand_in(view, row.instance_id):
        # The fleet does not need it: emptied onto one already here, and no machine is started.
        return _drain_to(view, row, to)
    elif desired >= fleet.max_members:
        why = (f"all {fleet.max_members} machines the fleet may run are in service: it starts when one is "
               "no longer needed, or at once if you raise the most it may run")
    if why:
        _say(row, now, note=why, problem=problem)
        row.save()
        return None
    from .fleets import AwsError  # noqa: PLC0415 — fleets imports this module

    try:
        view.aws.set_desired(fleet.group_name, desired + 1)
    except AwsError as exc:
        _say(row, now, note="AWS refused one more machine", problem=f"AWS refused one more machine: {exc}")
        row.save()
        return None
    row.status, row.started_at, row.in_service_before = Row.STARTING, now, list(view.in_service)
    _say(row, now, note="a clean machine is starting")
    row.save()
    _scaled(fleet, desired, desired + 1, replacing=row.instance_id)
    return [f"desired {desired} → {desired + 1} to replace {row.instance_id}"], True


def _starting(view: View, row: Row, here: set) -> tuple[list[str], bool]:
    now, old = view.now, view.machines.get(row.instance_id, [])
    if row.instance_id not in here:
        _end(row, Row.GONE, now)
        return [f"{row.instance_id} left the group while its replacement was starting"], False
    new = [i for i in view.in_service if i != row.instance_id and i not in row.in_service_before]
    why = {i: not_ready(old, view.machines.get(i, [])) for i in new}
    ready = next((i for i in new if not why[i]), None)
    if ready is None and (lost := next((i for i in never_joined(view.fleet, view.group) if i in new), None)):
        # It never will be ready: it is removed (`_remove_unjoined`), then another is started.
        row.status, row.started_at, row.in_service_before = Row.WAITING, None, []
        _say(row, now, note=f"{lost}, its replacement, never finished starting: another is started")
        row.save()
        return [f"{lost}, started to replace {row.instance_id}, never joined"], False
    if ready is None:
        note = (f"{new[0]} is in service but not ready: {why[new[0]]}" if new else
                "a clean machine is starting: AWS has not put it in service yet")
        updating = [i for i in new if UPDATING in why[i]]
        for i in updating:
            _ask_to_update(view.machines.get(i, []))
        late = now - row.started_at >= (UPDATE_WITHIN if updating else READY_WITHIN)
        minutes = int((now - row.started_at).total_seconds() // 60)
        _say(row, now, note=note, problem=(
            f"its replacement is not ready after {minutes // 60} h {minutes % 60} min ({note}). "
            f"{row.instance_id} works on" if late and not row.problem else row.problem if late else ""))
        row.save()
        return [], False
    row.ready_at = row.ready_at or now
    return _drain_to(view, row, ready)


def _drain_to(view: View, row: Row, to: str) -> tuple[list[str], bool]:
    """Empty `row`'s machine onto `to`."""
    row.status, row.replacement_instance_id, row.started_at = Row.DRAINING, to, row.started_at or view.now
    _follow(view, row.instance_id, to)
    _start_leaves(row)
    _say(row, view.now, note="moving its sessions")
    row.save()
    return [f"emptying {row.instance_id} onto {to}"], False


def _follow(view: View, leaving: str, to: str) -> None:
    """Point what a machine set aside still has to move at `to`, when the machine it was moving to is
    itself `leaving`. Before that one's leaves start, and holding these: a session whose run ended in
    between would be refused, once and for good, because its target is leaving too."""
    there = view.machines.get(to, [])
    for row in view.fleet.replacements.filter(status=Row.DRAINING, set_aside=True, replacement_instance_id=leaving):
        for leave in (RunnerLeave.objects.select_for_update(of=("self",)).select_related("runner")
                      .filter(runner__in=view.machines.get(row.instance_id, []))):
            target = _counterpart(leave.runner, there)
            if target is not None:
                leave.to_runner = target
                leave.save(update_fields=["to_runner"])
        row.replacement_instance_id = to
        row.save(update_fields=["replacement_instance_id"])


def _start_leaves(row: Row, *, again: bool = False) -> None:
    """Mark each runner on the machine leaving for the same tree's runner on the new one.
    One a person is already emptying keeps the target and the limit they gave it, unless
    they asked to try `again`."""
    from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — canopy_sessions imports harness

    fleet = row.fleet
    live = list(fleet.members.exclude(status=Runner.RETIRED).select_related("owner", "fleet", "fleet_tree"))
    to = [r for r in live if r.instance_id == row.replacement_instance_id]
    leaving = set(RunnerLeave.objects.filter(runner__in=live).values_list("runner_id", flat=True))
    for r in live:
        if r.instance_id != row.instance_id or r.power == Runner.POWER_HELD or (r.pk in leaving and not again):
            continue
        target = _counterpart(r, to)
        if target is None:
            continue  # `_draining` sees the new machine is not ready and picks another
        # Nobody's work is stopped to save a machine: it is given up when its turns end.
        limit = {} if r.pk in leaving else {
            "time_limit_minutes": None if row.reason == Row.IDLE else fleet.drain_minutes or None}
        runner_leave.start(runner=r, to_runner=target, user=r.owner,
                           note=f"fleet {fleet.name}: {row.instance_id} is being replaced", **limit)
        if str(r.pk) not in row.leaves:
            row.leaves = [*row.leaves, str(r.pk)]


def _remove_unjoined(view: View, row: Row) -> tuple[list[str], bool]:
    """Delete a machine that never finished starting: nothing ever ran on it."""
    if view.machines.get(row.instance_id):
        _end(row, Row.CANCELLED, view.now)
        return [f"kept {row.instance_id}: it joined after all"], False
    if not view.settled():
        _say(row, view.now, note="it never finished starting: waiting for the group to settle before deleting it")
        row.save()
        return [], False
    if view.group["desired"] <= view.fleet.min_members and view.group["desired"] >= view.fleet.max_members:
        _say(row, view.now, note="it never finished starting", problem=(
            "it never finished starting, and the fleet may run no other machine: raise the most it may run, "
            "or terminate that instance by hand"))
        row.save()
        return [], False
    return _take_out(view, row)


def _draining(view: View, row: Row, here: set) -> tuple[list[str], bool]:
    from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — canopy_sessions imports harness

    fleet, now, old = view.fleet, view.now, view.machines.get(row.instance_id, [])
    if row.instance_id not in here:
        _end(row, Row.GONE, now)
        return [f"{row.instance_id} left the group while it was being emptied"], False
    if row.reason == Row.UNJOINED:
        return _remove_unjoined(view, row)
    if row.reason == Row.IDLE and (view.starving or view.group["desired"] <= fleet.min_members):
        _cancel_leaves(row)
        _end(row, Row.CANCELLED, now)
        return [f"kept {row.instance_id}: the fleet needs it after all"], True
    leaves = {x.runner_id: x for x in RunnerLeave.objects.filter(runner__in=old)
              .select_related("runner", "to_runner", "started_by")}
    if any(str(r.pk) in row.leaves and r.pk not in leaves for r in old):
        # Someone stopped one runner's leave by hand: the machine is wanted.
        _cancel_leaves(row)
        _end(row, Row.CANCELLED, now)
        return [f"kept {row.instance_id}: its leave was cancelled"], False
    reports = [(r, runner_leave.report(leaves[r.pk])) for r in old if r.pk in leaves]
    for r, rep in reports:
        _tally(row, leaves[r.pk], rep)
    # Each runner's leave is done, and one of a held tree (which cannot move anything) is empty.
    done = all(rep["done"] for _r, rep in reports) and not _held_work(old) and all(
        r.pk in leaves or r.power == Runner.POWER_HELD for r in old)
    moved = not done and _only_kept_work(old, reports) and all(r.pk in leaves for r in old)
    # With nothing left to move it needs no machine to move to: that one may be replaced in its turn.
    if not done and not moved and (lost := _target_lost(view, row, old)):
        return _look_for_another(view, row, lost)
    if not done:
        _say(row, now, **_standing(fleet, row, old, reports, now))
        if row.reason == Row.IDLE and row.problem and now - row.problem_since >= GIVE_UP_AFTER:
            # Something on it cannot move. It works again rather than stand half empty, and
            # holding up every other removal, until a person settles that (`_gave_up`).
            _cancel_leaves(row)
            _end(row, Row.CANCELLED, now)
            return [f"kept {row.instance_id}: something on it could not be moved"], False
        row.set_aside = bool((moved or _only_long_runs(old, reports, now)) and row.reason != Row.IDLE and row.problem
                             and now - row.problem_since >= GIVE_UP_AFTER)
        row.save()
        return [], False
    if not view.settled():
        _say(row, now, note="it is empty: waiting for the group to settle before deleting it")
        row.save()
        return [], False
    return _take_out(view, row)


def _only_kept_work(old: list[Runner], reports: list) -> bool:
    """Everything on the machine has moved or ended but work that a person must decide about."""
    return not _held_work(old) and not any(
        rep[k] for _r, rep in reports
        for k in ("remaining", "refused", "executing", "handoffs_owed", "pinned_turns", "closed_to_check"))


def _only_long_runs(old: list[Runner], reports: list, now: dt.datetime) -> bool:
    """All that is still to move is being run, well past the time limit: canopy does not stop it
    (`runner_leave._cut_off`), so it may go on for hours, and moves by itself when it ends."""
    reps = [rep for _r, rep in reports]
    running, left = (sum(rep[k] for rep in reps) for k in ("executing", "remaining"))
    return (running > 0 and left <= running and not _held_work(old)
            and not any(rep["refused"] or rep["handoffs_owed"] for rep in reps)
            and all(rep["deadline"] and now >= rep["deadline"] + DRAIN_GRACE for rep in reps))


def _target_lost(view: View, row: Row, old: list[Runner]) -> str:
    """Why the machine taking over can no longer take anything, "" while it can or may again."""
    if row.replacement_instance_id not in view.in_service:
        return "left the fleet"
    to = view.machines.get(row.replacement_instance_id, [])
    gone = [r.workspace_id for r in old if r.power != Runner.POWER_HELD and _counterpart(r, to) is None]
    return f"has no runner for {', '.join(gone)} any more" if gone else ""


def _look_for_another(view: View, row: Row, why: str) -> tuple[list[str], bool]:
    """The machine taking over is gone: the old one takes work again until another is ready
    (the group, still asked for one more, starts it)."""
    lost, now = row.replacement_instance_id, view.now
    _cancel_leaves(row)
    if row.reason == Row.IDLE:
        _end(row, Row.CANCELLED, now)
    else:
        # One that went to a machine already there never asked the group for another.
        row.status = Row.STARTING if row.in_service_before else Row.WAITING
        row.replacement_instance_id, row.started_at, row.ready_at = "", now, None
        _say(row, now, note="looking for another machine",
             problem=f"{lost}, which was taking over, {why}: {row.instance_id} works on until another is ready")
        row.save()
    return [f"{lost}, taking over from {row.instance_id}, {why}"], False


def _n(n: int, what: str) -> str:
    return f"{n} {what}" if n == 1 else f"{n} {what}s"


def _tally(row: Row, leave: RunnerLeave, report: dict) -> None:
    """Add a leave's sessions to the row's, and what its closed ones held: the record outlives the leaves."""
    from apps.canopy_sessions import closed_work  # noqa: PLC0415 — canopy_sessions imports harness

    row.closed_work = {**(row.closed_work or {}), **closed_work.outcomes(leave)}
    sessions = dict(row.sessions or {})
    for s in report["sessions"]:
        was = sessions.get(s["session_id"]) or {}
        sessions[s["session_id"]] = {
            "state": s["state"], "ended": s.get("ended") or "",
            "refused": bool(was.get("refused")) or s["state"] == RunnerLeave.REFUSED,
            "reassigned": bool(s.get("reassigned")),
            # Why it went as it did (or could not go): the record the replacement row shows.
            "why": s.get("why") or was.get("why") or ""}
    row.sessions = sessions


def _standing(fleet: RunnerFleet, row: Row, old: list[Runner], reports: list, now: dt.datetime) -> dict:
    """The sentence for a machine still being emptied, and what is wrong if a person must
    look. Another owner's runners are counted, never described."""
    from apps.canopy_sessions import closed_work  # noqa: PLC0415 — canopy_sessions imports harness

    left = sum(rep["remaining"] for _r, rep in reports)
    refused = sum(rep["refused"] for _r, rep in reports)
    # What canopy is fetching by itself keeps the machine too, but asks nothing of a person yet.
    stuck = [(rep, w) for _r, rep in reports for w in rep["work_left"] if not w["fetching"]]
    kept = len(stuck)
    running = sum(rep["executing"] for _r, rep in reports)
    note = f"moving its sessions: {row.count(state='moved')} moved, {row.count(state='closed')} closed, {left} to go"
    if unseen := sum(rep["closed_to_check"] for _r, rep in reports):
        note += f"; checking {_n(unseen, 'closed session')} for work that was never pushed"
    problems = []
    if held := _held_work(old):
        problems.append(held)
    mine = [rep for r, rep in reports if r.owner_id == fleet.owner_id]
    if refused:
        whys = {s["why"] for rep in mine for s in rep["sessions"] if s["state"] == RunnerLeave.REFUSED and s["why"]}
        problems.append(f"{_n(refused, 'session')} cannot move" + _which(
            [s["session_id"] for rep in mine for s in rep["sessions"] if s["state"] == RunnerLeave.REFUSED])
            + (f": {'; '.join(sorted(whys))}" if whys else ""))
    if kept:
        problems.append(f"{_n(kept, 'moved session')} left work here that exists nowhere else"
                        + _which([w["session_id"] for rep, w in stuck if rep in mine]))
    if held := sum(len(rep["held_left"]) for _r, rep in reports):
        names = sorted(x for rep in mine for x in rep["held_left"])
        problems.append(f"{_n(held, 'item')} in agents' held folders that no session here put there"
                        + (f" ({', '.join(names[:5])}{' …' if len(names) > 5 else ''})" if names else "")
                        + f": the machine goes {closed_work.HOLD_FOR // dt.timedelta(hours=1)} hours after it started emptying, "
                        "and they go with it")
    ends = [rep["deadline"] for _r, rep in reports if rep.get("deadline")]
    if not problems and ends and now >= max(ends) + DRAIN_GRACE:
        problems.append(f"still not empty well past its time limit ({_n(running, 'run')} still going, {_n(left, 'session')} "
                        "to move): a sensitive conversation or a job is never stopped")
    if not problems:
        return {"note": note}
    return {"note": note, "problem": "; ".join(problems) + ". The machine is kept until that is settled"}


def _which(session_ids: list[str]) -> str:
    """ " (Ada session started by Jonathan Jackson; …)": which sessions, by agent and
    person, for the fleet owner's own runners only (another owner's stay a count)."""
    from apps.canopy_sessions.models import Session  # noqa: PLC0415 — canopy_sessions imports harness
    from apps.canopy_sessions.session_names import listed, session_label  # noqa: PLC0415 — same cycle

    if not session_ids:
        return ""
    found = (Session.objects.filter(pk__in=list(dict.fromkeys(session_ids)))
             .select_related("agent", "created_by").order_by("created_at"))
    return f" ({listed([session_label(s, title=False) for s in found])})" if found else ""


def _take_out(view: View, row: Row) -> tuple[list[str], bool]:
    """Have AWS delete the emptied machine: the only one it may."""
    from .fleets import AwsError, _set_power  # noqa: PLC0415 — fleets imports this module

    fleet, desired, now = view.fleet, view.group["desired"], view.now
    if desired - 1 < fleet.min_members:  # `min_members` was raised meanwhile: `floor` asks for one more
        _say(row, now, note="it is empty: waiting for one more machine, the fewest the fleet may run")
        row.save()
        return [], False
    if open_ := [i["id"] for i in view.group["instances"] if i["lifecycle"] == "InService"
                 and not i["protected"] and i["id"] != row.instance_id]:
        # One from the warm pool, or one that has not joined: protected first, and seen
        # protected on the next tick, or AWS could remove it instead.
        for iid in open_:
            view.aws.protect(fleet.group_name, iid, True)
        _say(row, now, note="it is empty: deleting it")
        row.save()
        return [], False
    try:
        view.aws.protect(fleet.group_name, row.instance_id, False)
        view.aws.set_desired(fleet.group_name, desired - 1)
    except AwsError as exc:
        _say(row, now, note="it is empty: AWS refused to delete it", problem=f"AWS refused to delete it: {exc}")
        row.save()
        return [], True
    for r in view.machines.get(row.instance_id, []):
        _set_power(r, Runner.POWER_STOPPED, now, note="emptied, and being deleted with its disk")
    row.status, row.drained_at = Row.DELETING, now
    _say(row, now, note="it is empty: AWS is deleting it")
    row.save()
    _scaled(fleet, desired, desired - 1, instance=row.instance_id)
    return [f"desired {desired} → {desired - 1}: {row.instance_id} is empty and is deleted"], True


def _deleting(view: View, row: Row, here: set) -> tuple[list[str], bool]:
    now = view.now
    if row.instance_id not in here:
        # A retired runner's leave has nothing left to say; the row keeps the record.
        RunnerLeave.objects.filter(runner__in=view.fleet.members.filter(
            instance_id=row.instance_id, status=Runner.RETIRED)).delete()
        _end(row, Row.DONE, now)
        activity.emit(activity.RUNNER_FLEET_REPLACED, workspace=view.fleet.workspace_id, surface="runner",
                      ref=str(view.fleet.pk), meta={
                          "fleet": view.fleet.name, "instance": row.instance_id, "reason": row.reason,
                          "replacement": row.replacement_instance_id, **counts(row)})
        return [f"{row.instance_id} is deleted"], False
    warmed = any(i["id"] == row.instance_id and i["lifecycle"].startswith("Warmed:") for i in view.group["instances"])
    late = now - row.drained_at >= DELETE_WITHIN
    _say(row, now, note="it is empty: AWS is deleting it", problem=(
        "AWS put it in the warm pool instead of deleting it: terminate that instance by hand" if warmed else
        "AWS has not deleted it yet, though nothing protects it" if late else ""))
    row.save()
    return [], False


_ACTIVE = {Row.STARTING: _starting, Row.DRAINING: _draining, Row.DELETING: _deleting}


def _scaled(fleet: RunnerFleet, was: int, to: int, **meta) -> None:
    # The machine, never another tree's runner name.
    activity.emit(activity.RUNNER_FLEET_SCALED, workspace=fleet.workspace_id, surface="runner",
                  ref=str(fleet.pk), meta={"fleet": fleet.name, "from": was, "to": to, **meta})


# ── one the fleet no longer needs ───────────────────────────────────────────

#: How long something that cannot move keeps an unneeded machine being emptied, and the next one waiting.
GIVE_UP_AFTER = dt.timedelta(minutes=10)
#: A machine given up on is not tried again for this long.
TRY_AGAIN_AFTER = dt.timedelta(hours=2)


def _gave_up(view: View) -> set[str]:
    """Machines whose removal lately ended with something that could not move."""
    rows = view.fleet.replacements.filter(reason=Row.IDLE, status=Row.CANCELLED,
                                          ended_at__gt=view.now - TRY_AGAIN_AFTER)
    return {r.instance_id for r in rows if r.problems}


def _spare_target(view: View, iid: str) -> str:
    """The machine that could take everything `iid` runs and still have room for a heavy turn
    (`capacity.Room.could_absorb`), "" when there is none. So the fleet that remains never
    needs the machine back at once: growing asks the same question the other way round."""
    rs, mine = view.machines.get(iid, []), view.rooms.get(iid)
    if (mine is None or not mine.known or not rs or view.group["desired"] <= view.fleet.min_members
            or not any(r.power == Runner.POWER_ON for r in rs) or _held_work(rs)):
        return ""
    able = [i for i in view.in_service if i != iid and i in view.rooms and view.rooms[i].could_absorb(mine)]
    for i in sorted(able, key=lambda i: (-view.rooms[i].turns, i)):  # least likely to go next
        if not not_ready(rs, view.machines.get(i, []), lag=False):
            return i
    return ""


def _stand_in(view: View, iid: str) -> str:
    """A machine already in service that can take over from `iid` now, "" when there is none."""
    return _idle_target(view, iid) or _spare_target(view, iid) if view.in_service.get(iid) else ""


def spare(view: View) -> str:
    """The machine the fleet could do without now, "" when it needs them all: one already due
    for replacement first, then the one running least, then the one with the fewest open chats."""
    due = set(view.fleet.replacements.filter(status=Row.WAITING).values_list("instance_id", flat=True))
    skip = _gave_up(view) | emptying(view.fleet)
    ok = [i for i in view.in_service if i not in skip and _spare_target(view, i) and not _owes(view.machines[i])]
    return min(ok, key=lambda i: (i not in due, view.rooms[i].turns, sum(_open(r) for r in view.machines[i]), i),
               default="")


def kept_by(view: View) -> str:
    """Why a machine the fleet does not need stays, when the only reason is that no other machine is ready for every
    organisation it serves (`not_ready`, which names the organisation); "" when nothing is kept for that alone."""
    if (view.starving or view.fleet.group_problem or not view.settled() or FleetHold.is_held()
            or view.group["desired"] <= view.fleet.min_members):
        return ""
    skip, said = _gave_up(view) | emptying(view.fleet), []
    for iid in sorted(view.in_service):
        rs = view.machines.get(iid, [])
        if (iid in skip or not any(r.power == Runner.POWER_ON for r in rs) or _owes(rs) or _held_work(rs)):
            continue
        others = [i for i in sorted(view.in_service) if i != iid and i not in skip]
        if not all(_idle(view, r) for r in rs):
            mine = view.rooms.get(iid)
            others = [i for i in others if mine is not None and mine.known and i in view.rooms
                      and view.rooms[i].could_absorb(mine)]
        why = [not_ready(rs, view.machines.get(i, []), lag=False) for i in others]
        if why and all(why):
            said.append(why[0])
        elif why:
            return ""  # one can go
    return min(said, default="")


def why_none_spare(view: View) -> str:
    """Why `spare` finds none, of the machine that came nearest to being one."""
    skip, seen = _gave_up(view), set()
    for iid in view.in_service:
        rs, mine = view.machines.get(iid, []), view.rooms.get(iid)
        if iid in skip or _owes(rs) or _held_work(rs):
            seen.add("work on one cannot be moved")
        elif mine is None or not mine.known:
            seen.add("one has not said how it is")
        else:
            seen |= {view.rooms[i].short_of(mine) for i in view.in_service if i != iid and i in view.rooms}
    said = {capacity.PROCESSOR: "without one, the processors would be too busy",
            capacity.MEMORY: "without one, there would be no memory for a heavy turn",
            "": "another could take its work, but is not ready for it"}
    first = next((x for x in ("", capacity.PROCESSOR, capacity.MEMORY) if x in seen), None)
    return said[first] if first is not None else min(seen, default="none is in service")


def _remove_idle(view: View) -> tuple[list[str], bool]:
    """Start emptying one machine the fleet has not needed for a while, above `min_members`:
    one with nothing to do, the fewest open chats first, then the one idle longest; else one
    another machine has had room to stand in for all that time (`spare`, over the fleet's
    recorded minutes). Not age: the oldest goes first only by `rotate_after_hours` (`_note_due`).

    Not one that still owes a transfer or holds work a move left behind (`_owes`): its drain
    could not finish. Such a machine stops no OTHER from going: it cannot be the next to be
    emptied, so chats moved onto it do not move back."""
    from .fleets import idle_stop_after  # noqa: PLC0415 — fleets imports this module

    fleet = view.fleet
    if (view.starving or fleet.group_problem or not view.settled() or FleetHold.is_held()
            or view.group["desired"] <= fleet.min_members):
        return [], False
    skip = _gave_up(view) | emptying(fleet)
    idle = [i for i in view.in_service if i not in skip and not _owes(view.machines.get(i, []))
            and _idle_target(view, i)]
    if not idle:
        if not fleet_minutes.spare_throughout(fleet, view.now, idle_stop_after()) or not (iid := spare(view)):
            return [], False
        row = (fleet.replacements.filter(instance_id=iid, status=Row.WAITING).first()
               or Row(fleet=fleet, instance_id=iid, reason=Row.IDLE))
        row.fleet = fleet
        return _drain_to(view, row, _spare_target(view, iid))

    def key(iid):
        seen = [view.facts[r.pk].idle_since for r in view.machines[iid] if view.facts[r.pk].idle_since is not None]
        return (sum(_open(r) for r in view.machines[iid]),
                max(seen) if seen else view.now - idle_stop_after() * 100)

    iid = min(idle, key=key)
    row = (fleet.replacements.filter(instance_id=iid, status=Row.WAITING).first()
           or Row(fleet=fleet, instance_id=iid, reason=Row.IDLE))
    row.fleet = fleet
    return _drain_to(view, row, _idle_target(view, iid))


def _idle_target(view: View, iid: str) -> str:
    """Where an idle machine's open chats would go: a machine in service, ready for every
    tree it serves. "" when it is not idle, or there is none.

    The one least likely to be emptied next: a machine with work (the least loaded of
    those), else the one that worked last. Never simply the quietest, which is the next to
    go idle: its chats would all move again within `idle_stop_after`."""
    rs = view.machines.get(iid, [])
    if not rs or not any(r.power == Runner.POWER_ON for r in rs) or not all(_idle(view, r) for r in rs):
        return ""
    if view.group["desired"] <= view.fleet.min_members or _held_work(rs):
        return ""
    others = [i for i in view.in_service if i != iid and not not_ready(rs, view.machines.get(i, []), lag=False)]

    def key(i):
        fx = [view.facts[r.pk] for r in view.machines[i]]
        load = sum(f.executing for f in fx)
        worked = max((f.idle_since.timestamp() for f in fx if f.idle_since is not None), default=0)
        return (load == 0, load, -worked, i)

    return min(others, key=key) if others else ""


def _idle(view: View, r: Runner) -> bool:
    from .fleets import idle_stop_after  # noqa: PLC0415 — fleets imports this module

    fx = view.facts[r.pk]
    if r.power == Runner.POWER_HELD:
        return not fx.executing  # it takes nothing: it keeps a machine up only for what it still runs
    return (r.power == Runner.POWER_ON and r.live_status == Runner.ONLINE and not fx.executing and not fx.queued
            and (fx.idle_since is None or view.now - fx.idle_since >= idle_stop_after()))


# ── what a machine can take, and what it holds ──────────────────────────────

def _counterpart(r: Runner, on: list[Runner]) -> Runner | None:
    """The runner of `r`'s tree and owner on another machine: the only one its sessions may
    move to without asking anyone, and never another organisation's."""
    return next((n for n in on if n.fleet_tree_id == r.fleet_tree_id and n.owner_id == r.owner_id), None)


def not_ready(old: list[Runner], new: list[Runner], *, lag: bool = True) -> str:
    """Why machine `new` cannot take over from `old`, "" when it can: for every tree `old`
    serves it has a runner that is up, set up, signed in and holds the tree's vault keys. A
    held tree's runner takes nothing on either machine, so it is not asked about. `lag` False:
    one behind the current code is ready too. It is in service already and updates itself, and
    canopy releases many times a day: no reason to keep a machine nobody needs."""
    from apps.agents.models import Vault, VaultKeyWrap  # noqa: PLC0415 — agents imports harness

    from .fleets import holder_of  # noqa: PLC0415 — fleets imports this module

    leaving = set(RunnerLeave.objects.filter(runner__in=new).values_list("runner_id", flat=True))
    for r in old:
        if r.power == Runner.POWER_HELD:
            continue
        n, who = _counterpart(r, new), f"its runner for {r.workspace_id}"
        if n is None:
            return f"{who} has not joined"
        if n.pk in leaving:
            return f"{who} is leaving too"
        if n.power != Runner.POWER_ON or n.live_status != Runner.ONLINE:
            return f"{who} is {n.live_status if n.power == Runner.POWER_ON else n.power}"
        if n.signed_out or not n.ready:
            return f"{who} is not ready" + (f": {n.ready_note}" if n.ready_note else "")
        if n.setting_up:
            return f"{who} is still setting up ({n.setting_up})"
        holder = holder_of(n)
        # The copy must be on the key the box signs in with once it has signed in: the box is
        # handed only that key's copy (`runner_vault_resolve`), so one on another key of it
        # opens nothing (`runner_vault_diagnosis`).
        proving = proving_key(list(RunnerDeviceKey.objects.filter(runner=n)))
        for vault in Vault.objects.filter(pk__in=list(holder.vault_wraps or {})):
            held = VaultKeyWrap.objects.filter(vault=vault, kv=vault.kv, kind=VaultKeyWrap.DEVICE, device_key__runner=n,
                                               device_key__status=RunnerDeviceKey.ACTIVE)
            if proving is not None:
                held = held.filter(device_key=proving)
            if vault.kv == holder.vault_wraps[str(vault.pk)].get("kv") and not held.exists():
                return f"{who} has no copy of its vault key" + (" on the key it signs in with" if proving else "")
        if lag and (late := behind(n)):
            return f"{who} is {UPDATING} ({late})"
    return ""


def behind(r: Runner) -> str:
    """How runner `r` is behind what it should run, "" when it is not: the runner code the
    deployed server expects for its kind (`alerts.runner_code.fault`: a box AHEAD of the deploy,
    or one either side cannot name, is not behind) or the canopy release
    (`canopy_release.behind`, same rule). A spare reports the code it was stopped with."""
    from .alerts.runner_code import fault  # noqa: PLC0415 — the alert loads attention; keep it off import

    lag = []
    if fault(r) == "outdated":
        lag.append(f"runner code {r.code_sha[:9]}, expected {r.expected_code_sha()[:9]}")
    have, want = canopy_release.reported(r.health), r.expected_canopy_version()
    if canopy_release.behind(have, want):
        lag.append(f"canopy {have}, expected {want}")
    return "; ".join(lag)


def _ask_to_update(runners: list[Runner]) -> None:
    """Ask each behind runner of a machine taking over to update now rather than on its own
    clock: the code updater's doorbell (as a stale heartbeat rings it), and a Refresh (as
    POST /runners/{id}/refresh, by canopy) for a canopy CLI behind the release, which only a
    re-bootstrap installs. A Refresh already pending is left as it is."""
    from apps.realtime import groups  # noqa: PLC0415 — realtime imports harness

    from .alerts.runner_code import fault  # noqa: PLC0415 — the alert loads attention; keep it off import
    from .runners import request_refresh  # noqa: PLC0415 — runners loads the workspaces stack

    for r in runners:
        if fault(r) == "outdated":
            groups.publish(groups.runner_group(r.pk),
                           {"type": "runner.update_available", "expected_sha": r.expected_code_sha()})
        if canopy_release.behind(canopy_release.reported(r.health), r.expected_canopy_version()) \
                and not r.refresh_pending():
            request_refresh(r)


def _held_work(runners: list[Runner]) -> str:
    """Work on a held tree's runner, which can neither run nor move: "" when there is none.
    The tree gets its right back or is retired within a day (`fleets.check_trees`)."""
    from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — canopy_sessions imports harness

    for r in runners:
        if r.power == Runner.POWER_HELD and (_open(r) or any(runner_leave.owes(r)) or Turn.objects.filter(
                claimed_by=r, status__in=list(EXECUTING)).exists()):
            return f"{r.workspace_id} is on hold, and its sessions here cannot move until it is settled"
    return ""


def _owes(runners: list[Runner]) -> bool:
    """One of these runners still has a transfer to pack or close, or work kept."""
    from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — canopy_sessions imports harness

    return any(owed or left for owed, left in map(runner_leave.owes, runners))


def _open(r: Runner) -> int:
    from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — canopy_sessions imports harness

    return runner_leave.open_sessions(r).count()


# ── reading ─────────────────────────────────────────────────────────────────

def counts(row: Row) -> dict:
    """How its sessions went, over every leave it started."""
    return {"moved": row.count(state="moved"), "closed": row.count(state="closed"),
            "stopped": row.count(ended="stopped"), "asking": row.count(ended="asking"),
            "refused": row.count(refused=True),
            "reassigned": row.count(state="moved", reassigned=True)}


#: What became of one session of a replaced machine (`session_records`).
MOVED, CLOSED, KEPT, REFUSED, RESTORE_FAILED, WAITING = (
    "moved", "closed", "kept", "refused", "restore_failed", "waiting")


def _found(row: Row) -> dict:
    """What was found in the conversations that were closed already when the machine went, by count."""
    said = list((row.closed_work or {}).values())
    return {k: said.count(k) for k in ("nothing", "saved", "only_there")}


def session_records(rows: list[Row], now: dt.datetime | None = None) -> dict:
    """{row pk: [{session_id, outcome, why, ended}]} — each session a replacement moved
    or tried to, from what the row kept (`Row.sessions`, which outlives the leaves) and
    each moved session's transfer off that machine (`SessionHandoff`): a move whose work
    did not restore is `restore_failed`, one whose old task was left open holding the
    only copy is `kept`. Two queries, whatever the number of rows."""
    from apps.canopy_sessions import handoff_report  # noqa: PLC0415 — canopy_sessions imports harness
    from apps.canopy_sessions.models import SessionHandoff  # noqa: PLC0415 — same cycle

    now = now or timezone.now()
    ids = {sid for r in rows for sid in (r.sessions or {})}
    machines = {(r.fleet_id, r.instance_id) for r in rows}
    latest: dict = {}
    if ids:
        for h in (SessionHandoff.objects.filter(session_id__in=list(ids), source_runner__fleet_id__in=
                                                {f for f, _i in machines})
                  .select_related("source_runner").order_by("created_at")):
            latest[(str(h.session_id), h.source_runner.fleet_id, h.source_runner.instance_id)] = h
    out_: dict = {}
    for r in rows:
        recs = []
        for sid, e in (r.sessions or {}).items():
            state, why = e.get("state") or "", e.get("why") or ""
            h = latest.get((sid, r.fleet_id, r.instance_id))
            found = handoff_report.problems_of(h, now) if h is not None else []
            if state == MOVED and {"restore_mismatch", "restore_failed"} & set(found):
                outcome, why = RESTORE_FAILED, handoff_report.reason_text(h, found) or why
            elif state == MOVED and "kept_open" in found:
                outcome = KEPT
                why = h.close_error or "its old task was left open: it holds the only copy of its work"
            elif state in (MOVED, CLOSED, REFUSED):
                outcome = state
            else:
                outcome = WAITING
            recs.append({"session_id": sid, "outcome": outcome, "why": why, "ended": e.get("ended") or ""})
        out_[r.pk] = recs
    return out_


def out(row: Row, sessions: list[dict] | None = None, *, viewer) -> dict:
    """`RunnerFleetReplacementOut` as `viewer` sees it; `sessions` from `session_records`
    when the caller read many rows at once."""
    from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — canopy_sessions imports harness

    runners = []
    if row.status == Row.DRAINING:
        for leave in (RunnerLeave.objects.filter(runner__fleet_id=row.fleet_id, runner__instance_id=row.instance_id)
                      .select_related("runner", "to_runner", "started_by").order_by("runner__name")):
            rep = runner_leave.report(leave)
            owners = leave.runner.owner_id == row.fleet.owner_id
            runners.append({
                "runner_id": leave.runner_id, "name": leave.runner.name, "workspace": leave.runner.workspace_id,
                "deadline": rep["deadline"], "done": rep["done"],
                "mine": leave.runner.owner_id == viewer.pk,
                "work_left": rep["work_left"] if owners else [],
                **{k: rep[k] for k in ("remaining", "moved", "closed", "refused", "executing")}})
    return {
        "id": row.pk, "instance_id": row.instance_id, "replacement_instance_id": row.replacement_instance_id,
        "reason": row.reason, "asked_by_email": getattr(row.asked_by, "email", "") or "",
        "status": row.status, "note": row.note, "problem": row.problem, "problem_since": row.problem_since,
        "problems": row.problems, "created_at": row.created_at, "started_at": row.started_at,
        "ready_at": row.ready_at, "drained_at": row.drained_at, "ended_at": row.ended_at,
        "ready_after_s": (int((row.ready_at - row.started_at).total_seconds())
                          if row.ready_at and row.started_at else None),
        **counts(row), "runners": runners, "closed_looked_at": _found(row),
        "sessions": sessions if sessions is not None else session_records([row])[row.pk],
    }


_PCT = re.compile(r"(\d+)% used")


def disk_pct(runner: Runner) -> int | None:
    """How full the machine's disk is, as its heartbeat's `disk` check says it."""
    for check in (runner.health or {}).get("checks") or []:
        if check.get("name") == "disk" and (m := _PCT.search(check.get("detail") or "")):
            return int(m.group(1))
    return None


def _machine_state(rs: list[Runner], row: Row | None) -> str:
    """Where one machine stands (`RunnerFleetMachineOut.state`), from all of its runners and
    its open replacement."""
    powers = {r.power for r in rs}
    if row is not None and row.status in (Row.DRAINING, Row.DELETING):
        return row.status
    if powers & {Runner.POWER_ON, Runner.POWER_HELD}:
        return "running" if any(r.is_reachable for r in rs) else "silent"
    return "starting" if Runner.POWER_WAKING in powers else "spare"


def machine_states(runners) -> dict:
    """{runner id: its machine's state} for each fleet member among `runners`, as the fleet's
    machines list says it: read from every runner of the machine, a tree the reader does not
    see included, so a spare reads as a spare to everyone. Two queries however many rows."""
    members = [r for r in runners if r.fleet_id and r.instance_id]
    if not members:
        return {}
    keys = {(r.fleet_id, r.instance_id) for r in members}
    by_machine: dict[tuple, list[Runner]] = {}
    for r in (Runner.objects.exclude(status=Runner.RETIRED)
              .filter(fleet_id__in={f for f, _ in keys}, instance_id__in={i for _, i in keys})):
        by_machine.setdefault((r.fleet_id, r.instance_id), []).append(r)
    rows = {(x.fleet_id, x.instance_id): x
            for x in Row.objects.filter(fleet_id__in={f for f, _ in keys}, status__in=Row.OPEN)}
    states = {k: _machine_state(by_machine.get(k, []), rows.get(k)) for k in keys}
    return {r.pk: states[(r.fleet_id, r.instance_id)] for r in members}


def machines_out(fleet: RunnerFleet) -> list[dict]:
    """`RunnerFleetMachineOut` for each machine that has joined, oldest in service first."""
    live = list(fleet.members.exclude(status=Runner.RETIRED).select_related("owner").order_by("paired_at"))
    rows = {r.instance_id: r for r in fleet.replacements.filter(status__in=Row.OPEN)}
    by_machine: dict[str, list[Runner]] = {}
    for r in live:
        by_machine.setdefault(r.instance_id, []).append(r)
    out_ = []
    for iid, rs in by_machine.items():
        since, row = (fleet.in_service_since or {}).get(iid), rows.get(iid)
        at = dt.datetime.fromisoformat(since) if since else None
        out_.append({
            "instance_id": iid, "state": _machine_state(rs, row), "in_service_since": at,
            "due_at": (at + dt.timedelta(hours=fleet.rotate_after_hours) if at and fleet.rotate_after_hours else None),
            "disk_pct": next((p for p in map(disk_pct, rs) if p is not None), None),
            "low_disk": any(map(low_disk.low, rs)),
            "replacement_id": row.pk if row is not None else None,
            "taking_over_from": next((x.instance_id for x in rows.values() if x.replacement_instance_id == iid), ""),
            "runners": [{"runner_id": r.pk, "name": r.name, "workspace": r.workspace_id,
                         "live_status": r.live_status, "open_sessions": _open(r)} for r in rs],
        })
    return sorted(out_, key=lambda m: (m["in_service_since"] is None, str(m["in_service_since"] or "")))
