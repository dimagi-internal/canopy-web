"""Two open runs of one schedule hear of each other (`harness.other_runs`).

A machine move stopped a scheduled run; the next run of the schedule took over its pull requests; then the stopped
one was told to go on, and pushed to the same branches. Each is now told in the context its turn already gets.
"""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent, AgentGrant
from apps.canopy_sessions import carry_on
from apps.canopy_sessions.models import PullRequestWatch, RunnerBinding, Session, SessionHandoff
from apps.canopy_sessions.participants import ensure_participant
from apps.harness import caller_context, other_runs, same_work
from apps.harness import initiator as who
from apps.harness.models import AgentSchedule, CallerToken, Runner, Turn
from apps.harness.schedule_turns import fire_schedule, run_schedule_now
from apps.mcp.tools.caller import _envelope_for_caller_token
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
NOW = timezone.now().replace(microsecond=0)


@built_once
def w():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    other = User.objects.create_user("al", "al@dimagi.com", "pw")
    login = User.objects.create_user("hal", "hal@dimagi-ai.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="D", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(user=other, workspace=ws, role=WorkspaceMembership.EDITOR)
    WorkspaceMembership.objects.create(user=login, workspace=ws, role=WorkspaceMembership.EDITOR)
    agent = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=owner, user=login)
    AgentGrant.objects.create(agent=agent, kind=AgentGrant.PERSON, user=other, role="read_write")
    return {"owner": owner, "other": other, "login": login, "ws": ws, "hal": agent}


def _schedule(w, name="fixes", **kw):
    return AgentSchedule.objects.create(agent=w["hal"], name=name, prompt="/hal:fixes", cron="0 */2 * * *",
                                        timezone="UTC", created_by=w["owner"], **kw)


def _starts(w, schedule, hours_ago, status=Turn.RUNNING, *, linked=True, turn=None):
    """A run of `schedule` its clock fired `hours_ago`, claimed, in the session its runner made for it."""
    at = NOW - dt.timedelta(hours=hours_ago)
    turn = turn or fire_schedule(schedule, at)[0]
    session = (Session.objects.create(workspace=w["ws"], agent=w["hal"], origin="runner", title="run")
               if linked else None)
    Turn.objects.filter(pk=turn.pk).update(status=status, created_at=at, claimed_at=at, canopy_session=session)
    turn.refresh_from_db()
    return turn


def _wrote(session, user, status=Turn.RUNNING, **kw):
    """A message of `user` starts a turn in `session`."""
    return Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="Go on",
                               idempotency_key=uuid.uuid4().hex, status=status, enqueued_by=user,
                               **{"claimed_at": timezone.now(), **who.for_user(user, via="chat", assurance=who.SESSION).fields(), **kw})


def _told(turn, reader=None):
    """What `turn`'s caller envelope says of other runs, which the canopy plugin prints beside its prompt."""
    turn = Turn.objects.get(pk=turn.pk)
    lines = [t["use_when"] for t in caller_context.build(turn, reader_user=reader)["situational_tools"]["tools"]
             if t["name"] == "canopy_sessions_get_session"]
    assert all(len(line) <= 240 for line in lines), "the plugin cuts it there"
    return " | ".join(lines)


def _archive(turn):
    Session.objects.filter(pk=turn.canopy_session_id).update(status=Session.ARCHIVED)


# ---- what happened ----------------------------------------------------------------

def test_a_stopped_run_and_the_one_after_it_hear_of_each_other(w):
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.CANCELLED)
    late = _starts(w, s, 2, linked=False)                     # at its claim it has no session yet
    told = _told(late)
    assert f"/w/dimagi/sessions/{early.canopy_session_id}" in told and "earlier run" in told
    assert "stopped part way" in told and "unfinished" in told

    session = Session.objects.create(workspace=w["ws"], agent=w["hal"], origin="runner", title="run")
    Turn.objects.filter(pk=late.pk).update(canopy_session=session)
    # A third chat of the agent tells the stopped one to go on.
    told = _told(_wrote(early.canopy_session, w["login"]))
    assert f"/w/dimagi/sessions/{session.pk}" in told and "later run" in told and "is running now" in told
    assert str(early.canopy_session_id) not in told


def test_a_stopped_run_canopy_starts_again_hears_of_the_later_one(w):
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.CANCELLED)
    late = _starts(w, s, 2)
    again = carry_on.after_cut_off(early.canopy_session, early, ref={})
    assert "schedule_id" not in again.origin_ref
    assert str(late.canopy_session_id) in _told(again)


def test_a_later_run_that_ended_and_closed_is_still_told_and_said_not_to_run(w):
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.CANCELLED)
    late = _starts(w, s, 2, Turn.DONE)
    _archive(late)
    told = _told(_wrote(early.canopy_session, w["owner"]))
    assert str(late.canopy_session_id) in told and "is not running now" in told


def test_a_later_run_with_no_session_yet_is_named_by_its_turn(w):
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.CANCELLED)
    late = _starts(w, s, 2, linked=False)
    assert f"turn {late.pk}" in _told(_wrote(early.canopy_session, w["owner"]))


def test_a_later_slot_nothing_took_is_no_run(w):
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.CANCELLED)
    queued, _ = fire_schedule(s, NOW)
    assert _told(_wrote(early.canopy_session, w["owner"])) == ""
    Turn.objects.filter(pk=queued.pk).update(status=Turn.MISSED)
    assert _told(_wrote(early.canopy_session, w["owner"], status=Turn.DONE)) == ""


# ---- its neighbours ---------------------------------------------------------------

def test_an_earlier_run_that_is_closed_is_not_told(w):
    s = _schedule(w)
    _archive(_starts(w, s, 4, Turn.DONE))
    assert _told(_starts(w, s, 2)) == ""


def test_an_earlier_run_that_ended_well_is_not_told_though_it_is_open(w):
    s = _schedule(w)
    _starts(w, s, 4, Turn.DONE)
    assert _told(_starts(w, s, 2)) == ""


@pytest.mark.parametrize("state, said", [(Turn.CANCELLED, "stopped part way"), (Turn.FAILED, "stopped part way"),
                                         (Turn.LOST, "stopped part way"), (Turn.RUNNING, "is running now"),
                                         (Turn.QUEUED, "is running now")])
def test_an_unfinished_run_is_named_and_one_that_ended_well_is_not(w, state, said):
    """The last turn in its session decides, whatever the run's own turn did."""
    s = _schedule(w)
    well, early = _starts(w, s, 6, Turn.DONE), _starts(w, s, 4, Turn.DONE)
    _wrote(early.canopy_session, w["owner"], status=state)
    told = _told(_starts(w, s, 2))
    assert str(early.canopy_session_id) in told and said in told
    assert str(well.canopy_session_id) not in told and "more" not in told


def test_a_running_run_is_named_before_a_newer_stopped_one(w):
    s = _schedule(w)
    at_work, _ = _starts(w, s, 6, Turn.DONE), _starts(w, s, 4, Turn.CANCELLED)
    _wrote(at_work.canopy_session, w["owner"])
    told = _told(_starts(w, s, 2))
    assert str(at_work.canopy_session_id) in told and "is running now" in told and "and 1 more" in told


@pytest.mark.parametrize("closed", [False, True])
def test_a_stopped_run_is_named_until_a_later_one_that_was_told_ended_well(w, closed):
    s = _schedule(w)
    early = _starts(w, s, 8, Turn.CANCELLED)
    told_of_it = _starts(w, s, 6, Turn.FAILED)
    _archive(told_of_it)                                      # it heard of the stopped one, but did not finish either
    after = _starts(w, s, 4)
    assert str(early.canopy_session_id) in _told(after)
    Turn.objects.filter(pk=after.pk).update(status=Turn.DONE)
    if closed:
        _archive(after)
    assert _told(_starts(w, s, 2)) == ""


def test_a_run_stopped_again_since_the_last_one_ended_well_is_named_again(w):
    s = _schedule(w)
    early, _ = _starts(w, s, 6, Turn.CANCELLED), _starts(w, s, 4, Turn.DONE)
    _wrote(early.canopy_session, w["owner"], status=Turn.CANCELLED)
    assert str(early.canopy_session_id) in _told(_starts(w, s, 0))


@pytest.mark.parametrize("engine, told", [("working", True), ("completed", False), ("", False)])
def test_a_laptop_run_cut_off_at_work_is_told_apart_by_its_engines_last_word(w, engine, told):
    """A laptop's turn is done once its session exists; its box then went quiet."""
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.DONE)
    long_ago = NOW - dt.timedelta(hours=3)
    laptop = Runner.objects.create(name="mac", kind=Runner.EMDASH, owner=w["owner"], last_heartbeat_at=long_ago)
    RunnerBinding.objects.create(session=early.canopy_session, runner=laptop, session_key="fixes", agent_status=engine,
                                 live_seen_at=long_ago)
    assert ("stopped part way" in _told(_starts(w, s, 2))) is told


@pytest.mark.parametrize("born, told", [({"relation": "fork"}, True), ({"ownership": "managed"}, True),
                                        ({"relation": "branch"}, False), ({"ownership": "handoff"}, False)])
def test_a_fork_or_managed_child_of_a_stopped_run_is_told_of_the_later_one(w, born, told):
    s = _schedule(w)
    early, late = _starts(w, s, 4, Turn.CANCELLED), _starts(w, s, 2)
    child = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["owner"],
                                   parent_session=early.canopy_session, **born)
    turn = Turn.objects.get(pk=_wrote(child, w["owner"]).pk)
    said = _told(turn)
    assert (str(late.canopy_session_id) in said) is told and str(early.canopy_session_id) not in said


def test_a_managed_child_that_is_another_agent_is_not_told(w):
    """The person may read the later run; the other agent, which would be handed its name, need not."""
    s = _schedule(w)
    early, _ = _starts(w, s, 4, Turn.CANCELLED), _starts(w, s, 2)
    eva = Agent.objects.create(slug="eva", name="Eva", workspace=w["ws"], owner=w["owner"])
    child = Session.objects.create(workspace=w["ws"], agent=eva, created_by=w["owner"],
                                   parent_session=early.canopy_session, ownership="managed")
    assert _told(_wrote(child, w["owner"])) == ""


def test_a_managed_child_is_told_as_it_starts_before_it_has_a_session(w):
    s = _schedule(w)
    early, late = _starts(w, s, 4, Turn.CANCELLED), _starts(w, s, 2)
    first = Turn.objects.create(agent=w["hal"], origin=Turn.ORIGIN_API, prompt="Finish it", idempotency_key="child",
                                status=Turn.CLAIMED, claimed_at=NOW, ownership="managed",
                                parent_session=early.canopy_session, **who.for_user(
                                    w["login"], via="api", assurance=who.SESSION).fields())
    assert str(late.canopy_session_id) in _told(first)


def test_of_several_earlier_runs_the_newest_open_one_is_named_and_the_rest_counted(w):
    s = _schedule(w)
    runs = [_starts(w, s, h, Turn.CANCELLED) for h in (10, 8, 6, 4)]
    _archive(runs[0])
    told = _told(_starts(w, s, 2))
    assert str(runs[-1].canopy_session_id) in told and "and 2 more" in told


def test_a_later_run_that_is_running_is_named_before_a_newer_one_that_is_not(w):
    s = _schedule(w)
    early = _starts(w, s, 8, Turn.CANCELLED)
    at_work = _starts(w, s, 6, Turn.DONE)
    _starts(w, s, 4, Turn.DONE)
    _wrote(at_work.canopy_session, w["owner"])
    told = _told(_wrote(early.canopy_session, w["owner"]))
    assert str(at_work.canopy_session_id) in told and "is running now" in told and "and 1 more" in told


def test_another_schedule_of_the_agent_is_not_told(w):
    early = _starts(w, _schedule(w), 4, Turn.CANCELLED)
    other = _starts(w, _schedule(w, "digest"), 2)
    assert _told(other) == "" and _told(_wrote(early.canopy_session, w["owner"])) == ""


def test_a_one_off_has_no_other_run(w):
    at = NOW - dt.timedelta(hours=1)
    s = _schedule(w, run_once_at=at)
    run = _starts(w, s, 1)
    assert _told(run) == "" and _told(_wrote(run.canopy_session, w["owner"], status=Turn.DONE)) == ""


def test_an_earlier_run_a_person_took_over_is_told_both_ways(w):
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.DONE)
    ensure_participant(early.canopy_session, w["owner"], "owner")
    _wrote(early.canopy_session, w["owner"])
    late = _starts(w, s, 2)
    assert str(early.canopy_session_id) in _told(late) and "is running now" in _told(late)
    Turn.objects.filter(chat_session=early.canopy_session).update(status=Turn.DONE)
    assert str(late.canopy_session_id) in _told(_wrote(early.canopy_session, w["owner"]))


def test_the_later_run_hears_of_the_earlier_one_again_only_while_that_is_working(w):
    s = _schedule(w)
    early, late = _starts(w, s, 4, Turn.CANCELLED), _starts(w, s, 2, Turn.DONE)
    woken = _wrote(late.canopy_session, w["login"])
    assert _told(woken) == ""                                 # it was told as it started
    _wrote(early.canopy_session, w["login"])
    assert str(early.canopy_session_id) in _told(woken)


def test_a_run_started_by_hand_is_a_run_of_its_schedule(w):
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.CANCELLED)
    by_hand = _starts(w, s, 0, turn=run_schedule_now(s, clicked_by=w["owner"]))
    assert str(early.canopy_session_id) in _told(by_hand)
    assert str(by_hand.canopy_session_id) in _told(_wrote(early.canopy_session, w["owner"]))


def test_runs_of_a_deleted_schedule_still_hear_of_each_other(w):
    s = _schedule(w)
    early, late = _starts(w, s, 4, Turn.CANCELLED), _starts(w, s, 2)
    s.delete()
    assert str(late.canopy_session_id) in _told(_wrote(early.canopy_session, w["owner"]))


def test_a_run_in_a_workspace_the_agent_left_is_not_told(w):
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.CANCELLED)
    elsewhere = Workspace.objects.create(slug="elsewhere", display_name="E",
                                         created_by=User.objects.create_user("zo", "zo@dimagi.com", "pw"))
    Session.objects.filter(pk=early.canopy_session_id).update(workspace=elsewhere)
    assert _told(_starts(w, s, 2)) == ""


def test_a_run_in_a_workspace_the_agents_login_is_not_in_is_not_told(w):
    """Its person is in both; the agent, which is handed the link, is not. Nor in a fork, or a child of its own."""
    s = _schedule(w)
    early, late = _starts(w, s, 4, Turn.CANCELLED), _starts(w, s, 2)
    elsewhere = Workspace.objects.create(slug="elsewhere", display_name="E", created_by=w["owner"])
    WorkspaceMembership.objects.create(user=w["owner"], workspace=elsewhere, role=WorkspaceMembership.OWNER)
    born = ({"relation": "fork"}, {"ownership": "managed"})
    asked = [_wrote(early.canopy_session, w["owner"], status=Turn.DONE)] + [
        _wrote(Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["owner"],
                                      parent_session=early.canopy_session, **b), w["owner"]) for b in born]
    assert all(str(late.canopy_session_id) in _told(t) for t in asked)
    by_hand = _starts(w, s, 0, turn=run_schedule_now(s, clicked_by=w["owner"]))
    assert str(late.canopy_session_id) in _told(by_hand)
    Session.objects.filter(pk__in=[late.canopy_session_id, by_hand.canopy_session_id]).update(workspace=elsewhere)
    assert [_told(t) for t in asked] == ["", "", ""]
    Session.objects.filter(pk=early.canopy_session_id).update(workspace=elsewhere)
    assert _told(by_hand) == ""


def test_an_agent_with_no_login_is_told_nothing(w):
    s = _schedule(w)
    early, _ = _starts(w, s, 4, Turn.CANCELLED), _starts(w, s, 2)
    Agent.objects.filter(pk=w["hal"].pk).update(user=None)
    assert _told(_wrote(early.canopy_session, w["owner"])) == ""


@pytest.mark.parametrize("state", [Turn.CANCELLED, Turn.MISSED])
@pytest.mark.parametrize("ended, told", [(Turn.DONE, False), (Turn.CANCELLED, True)])
def test_a_message_no_machine_took_does_not_say_how_a_run_ended(w, state, ended, told):
    s = _schedule(w)
    early = _starts(w, s, 4, ended)
    _wrote(early.canopy_session, w["owner"], status=state, claimed_at=None)
    assert ("stopped part way" in _told(_starts(w, s, 2))) is told


def test_a_message_put_into_a_running_turn_does_not_say_how_that_ended(w):
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.CANCELLED)
    _wrote(early.canopy_session, w["owner"], status=Turn.DONE, rides_turn=early)
    assert "stopped part way" in _told(_starts(w, s, 2))


@pytest.mark.parametrize("later, told", [(Turn.DONE, ""), (Turn.RUNNING, "is running now"),
                                         (Turn.CANCELLED, "is not running now")])
@pytest.mark.parametrize("fork", [False, True])
def test_a_run_that_ended_well_is_told_only_of_a_later_one_at_work_or_stopped(w, later, told, fork):
    s = _schedule(w)
    early, late = _starts(w, s, 4, Turn.DONE), _starts(w, s, 2, later)
    chat = (Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["owner"], relation="fork",
                                   parent_session=early.canopy_session) if fork else early.canopy_session)
    said = _told(_wrote(chat, w["owner"]))
    assert (str(late.canopy_session_id) in said and told in said) if told else said == ""


def test_a_stopped_run_is_told_of_a_finished_later_one_until_it_has_ended_well_itself(w):
    s = _schedule(w)
    early, late = _starts(w, s, 4, Turn.CANCELLED), _starts(w, s, 2, Turn.DONE)
    again = _wrote(early.canopy_session, w["owner"])
    assert str(late.canopy_session_id) in _told(again)
    Turn.objects.filter(pk=again.pk).update(status=Turn.DONE)
    assert _told(_wrote(early.canopy_session, w["owner"])) == ""


@pytest.mark.parametrize("stopped_hours_ago, told", [(1, True), (5, False)])
def test_a_run_cut_off_after_a_later_one_began_is_told_to_the_next(w, stopped_hours_ago, told):
    """What counts is when it stopped, not when its last turn was made."""
    s = _schedule(w)
    early = _starts(w, s, 6, Turn.LOST)
    Turn.objects.filter(pk=early.pk).update(finished_at=NOW - dt.timedelta(hours=stopped_hours_ago))
    _starts(w, s, 4, Turn.DONE)
    assert (str(early.canopy_session_id) in _told(_starts(w, s, 0))) is told


def test_a_laptop_run_cut_off_after_a_later_one_began_is_told_to_the_next(w):
    """Its turn was done as its session was made; its engine was last seen at work after that."""
    s = _schedule(w)
    early = _starts(w, s, 6, Turn.DONE)
    seen = NOW - dt.timedelta(hours=3)
    laptop = Runner.objects.create(name="mac", kind=Runner.EMDASH, owner=w["owner"], last_heartbeat_at=seen)
    RunnerBinding.objects.create(session=early.canopy_session, runner=laptop, session_key="fixes",
                                 agent_status="working", live_seen_at=seen)
    _starts(w, s, 4, Turn.DONE)
    assert str(early.canopy_session_id) in _told(_starts(w, s, 0))


def test_only_a_run_the_person_asking_may_read_is_told(w):
    s = _schedule(w)
    early, late = _starts(w, s, 4, Turn.CANCELLED), _starts(w, s, 2)
    ensure_participant(early.canopy_session, w["other"], "editor")
    assert _told(_wrote(early.canopy_session, w["other"], status=Turn.DONE)) == ""
    asked = _wrote(early.canopy_session, w["owner"])
    assert str(late.canopy_session_id) in _told(asked)
    assert _told(asked, reader=w["other"]) == ""              # nor to somebody else reading the envelope
    Turn.objects.filter(pk=asked.pk).update(capability="read")
    assert _told(asked) == ""


@pytest.mark.parametrize("managed", [False, True])
def test_a_turn_in_no_schedules_session_pays_one_lookup(w, managed):
    chat = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["owner"])
    if managed:
        chat = Session.objects.create(workspace=w["ws"], agent=w["hal"], parent_session=chat, ownership="managed")
    turn = Turn.objects.get(pk=_wrote(chat, w["owner"]).pk)
    other_runs.lines_for(turn)                                # loads what the envelope has loaded by then
    with CaptureQueriesContext(connection) as q:
        assert other_runs.lines_for(turn) == []
    assert len(q) == 1


def test_many_other_runs_cost_no_more_lookups_than_one(w):
    s = _schedule(w)
    first = _starts(w, s, 20, Turn.CANCELLED)
    asked = Turn.objects.get(pk=_wrote(first.canopy_session, w["owner"]).pk)
    costs = []
    for hours in ([18], [16, 14, 12, 10, 8]):
        for h in hours:
            _starts(w, s, h, Turn.DONE)
        other_runs.lines_for(asked)
        with CaptureQueriesContext(connection) as q:
            other_runs.lines_for(asked)
        costs.append(len(q))
    assert costs[0] == costs[1], costs


# ---- who is behind the turn that reads it ---------------------------------------------

def _names_work(w, **kw):
    """Is a turn in a stopped run's session told of the later run, and of other work on the pull request it names?"""
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.CANCELLED)
    _starts(w, s, 2)
    other = Session.objects.create(workspace=w["ws"], agent=w["hal"], origin="runner", title="other")
    Turn.objects.create(agent=w["hal"], origin=Turn.ORIGIN_API, idempotency_key="other", prompt="Land shop#41",
                        status=Turn.RUNNING, canopy_session=other, initiator_user=w["owner"], initiator_kind="user")
    turn = _wrote(early.canopy_session, w["login"], **kw)
    Turn.objects.filter(pk=turn.pk).update(prompt="Go on with shop#41")
    turn.refresh_from_db()
    return bool(other_runs.lines_for(turn)), bool(same_work.line_for(turn))


def test_the_agents_own_message_is_told(w):
    assert _names_work(w) == (True, True)


@pytest.mark.parametrize("whose, told", [("owner", True), ("other", False)])
def test_an_agents_message_for_a_person_is_told_what_that_person_may_read(w, whose, told):
    assert _names_work(w, origin_ref={"on_behalf_of": {"user_id": w[whose].pk}}) == (told, told)


def test_a_turn_scoped_to_one_persons_sessions_is_told_nothing(w):
    assert _names_work(w, origin_ref={"reads_for": {"user_id": w["owner"].pk}}) == (False, False)


def test_a_turn_whose_asker_is_gone_is_told_nothing(w):
    assert _names_work(w, initiator_user=None, initiator_kind="user") == (False, False)


@pytest.mark.parametrize("whose, told", [("owner", True), ("other", False)])
def test_a_session_reading_a_turn_somebody_else_asked_for_is_not_told(w, whose, told):
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.CANCELLED)
    late = _starts(w, s, 2)
    asked = _wrote(early.canopy_session, w["owner"])
    mine = _wrote(early.canopy_session, w[whose], status=Turn.DONE)
    token = CallerToken.objects.create(token_hash=uuid.uuid4().hex, chat_session=early.canopy_session, turn=asked,
                                       expires_at=NOW + dt.timedelta(hours=1))      # made on it, serving `mine` now
    env = _envelope_for_caller_token(str(asked.pk), {"token_id": token.pk, "turn_id": str(mine.pk), "all_tools": True})
    assert (str(late.canopy_session_id) in str(env["situational_tools"])) is told


# ---- only a run canopy itself started -----------------------------------------------

@pytest.mark.parametrize("forged", [None, "1", True, [1], "real"])
def test_a_schedule_id_a_client_sent_makes_no_run(w, forged):
    s = _schedule(w)
    early = _starts(w, s, 4, Turn.CANCELLED)
    for n in range(2):
        session = Session.objects.create(workspace=w["ws"], agent=w["hal"], origin="runner", title="x")
        fake = Turn.objects.create(
            agent=w["hal"], origin=Turn.ORIGIN_CANOPY_SCHEDULER, idempotency_key=f"x{n}", prompt="x",
            status=Turn.RUNNING, claimed_at=NOW, canopy_session=session, initiator_user=w["owner"],
            initiator_kind="user", origin_ref={"schedule_id": s.pk if forged == "real" else forged})
    assert _told(fake) == ""
    assert _told(_wrote(early.canopy_session, w["owner"])) == ""


# ---- a schedule that lets its run finish ------------------------------------------

def _next_slot(schedule):
    """Whether the next slot of `schedule` starts a run, and the run it answers with."""
    turn, created = fire_schedule(schedule, NOW)
    schedule.refresh_from_db()
    assert schedule.last_slot == NOW
    return created, turn.pk


def test_a_run_carried_on_after_a_cut_is_let_finish(w):
    s = _schedule(w, finish_first=True, grace_minutes=360)
    early = _starts(w, s, 2, Turn.CANCELLED)
    carried = carry_on.after_cut_off(early.canopy_session, early, ref={})
    assert _next_slot(s) == (False, early.pk)
    Turn.objects.filter(pk=carried.pk).update(status=Turn.DONE)
    assert fire_schedule(s, NOW + dt.timedelta(hours=2))[1]


@pytest.mark.parametrize("quiet, starts", [(False, False), (True, True)])
def test_a_run_being_moved_is_let_finish_and_a_parked_one_is_not_waited_for(w, quiet, starts):
    s = _schedule(w, finish_first=True, grace_minutes=360)
    early = _starts(w, s, 2, Turn.CANCELLED)
    SessionHandoff.objects.create(session=early.canopy_session, quiet=quiet)
    assert _next_slot(s)[0] is starts


def test_a_run_that_waits_to_be_woken_is_let_finish(w):
    s = _schedule(w, finish_first=True, grace_minutes=360)
    early = _starts(w, s, 2, Turn.DONE)
    watch = PullRequestWatch.objects.create(session=early.canopy_session, turn=early, repo="o/r", number=1,
                                            expires_at=NOW + dt.timedelta(hours=6))
    assert _next_slot(s) == (False, early.pk)
    PullRequestWatch.objects.filter(pk=watch.pk).update(ended_at=NOW)
    assert fire_schedule(s, NOW + dt.timedelta(hours=2))[1]


@pytest.mark.parametrize("case", ["not finish_first", "past its time", "closed", "a person's chat", "another schedule's"])
def test_the_next_slot_starts_all_the_same(w, case):
    s = _schedule(w, finish_first=case != "not finish_first", grace_minutes=60 if case == "past its time" else 360)
    early = _starts(w, _schedule(w, "other") if case == "another schedule's" else s, 2, Turn.CANCELLED)
    if case == "a person's chat":
        _wrote(early.canopy_session, w["owner"])
    else:
        carry_on.after_cut_off(early.canopy_session, early, ref={})
    if case == "closed":
        _archive(early)
    assert _next_slot(s)[0]
