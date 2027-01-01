"""A machine AWS says is in service that canopy never heard from (`fleet_replacements.never_joined`):
its first boot failed, AWS waited its hour and counted it as working. It is no help to waiting work,
its boot log is kept, it is removed by itself, and its owner hears when it keeps happening."""
from __future__ import annotations

import datetime as dt
import logging

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness import fleet_replacements, fleets
from apps.harness.alerts import runner_fleet as alert
from apps.harness.models import Runner, RunnerAssignment, RunnerFleetMinute, Turn
from apps.harness.models import RunnerFleetReplacement as Row
from tests.fixtures.runner_fleets import approved_fleet, fake_aws, member, turn
from tests.fixtures.runner_invitations import make_org

pytestmark = pytest.mark.django_db

GOOD, GHOST, GHOST2, CLEAN = (f"i-0{c * 15}0" for c in "abcd")
LATE = fleet_replacements.START_WITHIN + dt.timedelta(minutes=1)

aws = pytest.fixture(fake_aws)


@pytest.fixture
def fleet(aws):
    fleet = approved_fleet(make_org())
    aws.add(GOOD)
    member(fleet, GOOD)
    return fleet


def _tick(later=dt.timedelta()):
    return fleets.tick(timezone.now() + later)


def _row(iid=GHOST):
    return Row.objects.filter(instance_id=iid).latest("created_at")


def _ghost(aws, iid=GHOST, desired=2, **kw):
    aws.add(iid, **kw)
    aws.desired = desired


def test_a_machine_that_never_joined_is_removed_and_the_good_one_is_not(fleet, aws, caplog):
    """The whole of it: the machine failed as a spare, was put to use, and AWS called it in service."""
    _ghost(aws, desired=1, lifecycle="Warmed:Pending:Wait")
    _tick()
    with caplog.at_level(logging.WARNING, logger="apps.harness.fleets"):
        _tick(LATE)
        _tick(LATE)
    assert aws.calls == [("console", GHOST)], "a spare is not the fleet's to remove; its log is read once"
    assert "Unable to fetch some archives" in caplog.text and GHOST in caplog.text

    aws.instances[GHOST]["lifecycle"], aws.desired = "Pending:Wait", 2
    _tick(LATE)
    assert not Row.objects.exists() or _row().status == Row.DRAINING
    aws.instances[GHOST]["lifecycle"] = "InService"
    _tick(LATE)
    assert aws.calls[1:] == [("protect", GHOST, False), ("desired", 1)]
    assert (_row().reason, _row().status) == (Row.UNJOINED, Row.DELETING)
    _tick(LATE)
    assert aws.calls[3:] == [], "AWS has not acted yet: nothing is asked for in its place"
    assert aws.settle() == [GHOST]
    _tick(LATE)
    assert _row().status == Row.DONE
    assert Runner.objects.get(instance_id=GOOD).status != Runner.RETIRED


def test_one_still_starting_and_one_that_joins_late_are_left_alone(fleet, aws):
    _ghost(aws)
    _tick()
    _tick(fleet_replacements.START_WITHIN - dt.timedelta(minutes=2))
    assert aws.calls == [] and not Row.objects.exists()
    member(fleet, GHOST)
    _tick(LATE)
    fleet.refresh_from_db()
    assert fleet.unjoined == {} and not Row.objects.filter(reason=Row.UNJOINED).exists()


def test_a_machine_that_joined_once_is_never_taken_for_one_that_did_not(fleet, aws):
    """It may hold work, though every runner on it is retired."""
    _ghost(aws)
    r = member(fleet, GHOST)
    Runner.objects.filter(pk=r.pk).update(status=Runner.RETIRED)
    _tick()
    _tick(LATE)
    assert not Row.objects.exists() and aws.calls == []


def test_it_does_not_stop_the_fleet_growing(fleet, aws):
    """AWS counts it, so asking for "one more than the good ones" asked for nothing."""
    _ghost(aws, lifecycle="Pending:Wait")
    _tick()
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=fleet.workspace, owner=fleet.owner)
    good = Runner.objects.get(instance_id=GOOD)
    RunnerAssignment.objects.create(agent=agent, runner=good, rank=0)
    Runner.objects.filter(pk=good.pk).update(paused=True)
    Turn.objects.filter(pk=turn(agent, "waits").pk).update(created_at=timezone.now() - dt.timedelta(minutes=10))
    _tick(LATE)
    assert ("desired", 3) in aws.calls


def test_the_only_machine_is_replaced_before_it_is_removed(aws):
    fleet = approved_fleet(make_org())
    _ghost(aws, desired=1)
    _tick()
    _tick(LATE)
    assert ("desired", 2) in aws.calls and ("desired", 1) not in aws.calls
    aws.add(CLEAN)
    member(fleet, CLEAN)
    _tick(LATE)
    _tick(LATE)
    assert aws.calls[-2:] == [("protect", GHOST, False), ("desired", 1)]
    assert aws.settle() == [GHOST]


def test_a_replacement_that_never_joins_is_itself_replaced(fleet, aws):
    fleet_replacements.ask(fleet, GOOD, fleet.owner)
    _tick()
    assert _row(GOOD).status == Row.STARTING and aws.desired == 2
    aws.add(GHOST)
    _tick()
    _tick(LATE)
    assert _row(GOOD).status == Row.WAITING and "never finished starting" in _row(GOOD).note
    _tick(LATE)
    assert aws.settle() == [GHOST]
    _tick(LATE)
    _tick(LATE)
    assert _row(GOOD).status == Row.STARTING and aws.desired == 2


def test_a_log_that_cannot_be_read_changes_nothing_else(fleet, aws, caplog):
    aws.no_console = True
    _ghost(aws)
    _tick()
    with caplog.at_level(logging.WARNING, logger="apps.harness.fleets"):
        _tick(LATE)
    assert "could not be read" in caplog.text and _row().status == Row.DELETING


def test_the_owner_hears_only_when_it_keeps_happening(fleet, aws):
    _ghost(aws)
    _tick()
    _tick(LATE)
    aws.settle()
    at = timezone.now() + LATE
    assert alert.reconcile(at) == []
    aws.add(GHOST2, lifecycle="Warmed:Pending:Wait")
    _tick(LATE)
    _tick(LATE * 2)
    raised = alert.reconcile(timezone.now() + LATE * 2)
    assert [(alert.default_person(r), r.subject_key) for r in raised] == [(fleet.owner, f"{alert.STARTS}:{fleet.pk}")]
    assert GHOST in raised[0].details and GHOST2 in raised[0].details
    acts = alert.actions(type("A", (), {"subject_key": raised[0].subject_key}), fleet.owner)
    assert [a.id for a in acts] == list(alert.CLOSING_ACTION_IDS)
    assert alert.actions(type("A", (), {"subject_key": raised[0].subject_key}), User()) == []
    assert alert.reconcile(timezone.now() + dt.timedelta(hours=26)) == [], "a day without one more settles it"


def test_the_fleets_record_says_why_there_is_one_fewer(fleet, aws):
    _ghost(aws)
    _tick()
    _tick(LATE)
    last = RunnerFleetMinute.objects.latest("at")
    assert last.decision == RunnerFleetMinute.SHRINK and f"{GHOST} never finished starting" in last.did
